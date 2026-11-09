import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.deps import get_current_openwebui_user_id, get_db
from app.api.v1.schedule import router
from app.core.config import settings
from app.db.database import Base
from app.models.models import ScheduleTask
from app.services.algorithm_dispatcher import resolve_runtime_decision
from app.services.model_registry import (
    fixed_generation_strategy_files,
    list_model_catalog,
    uses_fixed_runtime_strategy,
)


class FixedGenerationStrategiesTest(unittest.TestCase):
    names = ("DeepSeek-R1-Distill-Llama-8B", "Meta-Llama-3.1-8B-Instruct")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.files = {}
        for name in self.names:
            path = self.directory / (name + ".json")
            path.write_text(json.dumps({
                "model_type": name,
                "layer_partitions": [{
                    "layer_id": i, "head_assignments": [0, 1] * 16,
                    "ffn_assignment": i % 2,
                } for i in range(32)],
            }))
            self.files[name] = str(path)
        context = patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", json.dumps(self.files))
        context.start()
        self.addCleanup(context.stop)

    def test_selected_models_and_bert_bypass_algorithm_http(self):
        mock = AsyncMock(side_effect=AssertionError("Policy HTTP must not be called"))
        with patch("app.services.algorithm_dispatcher.request_algorithm_decision", mock):
            for name in (*self.names, "BERT-Base-Uncased"):
                with self.subTest(model=name):
                    result = asyncio.run(resolve_runtime_decision("fixed-task", name, name.lower(), {}))
                    self.assertTrue(uses_fixed_runtime_strategy(name.lower()))
                    if name == "BERT-Base-Uncased":
                        self.assertEqual(result["strategy_kind"], "fixed_bert_encoder")
                        self.assertEqual(len(result["layer_partitions"]), 12)
                        self.assertTrue(all(layer["head_assignments"] == [1] * 12 and layer["ffn_assignment"] == 1
                                            for layer in result["layer_partitions"]))
                    else:
                        self.assertEqual(result["strategy_kind"], "fixed_layer_wise")
                        self.assertEqual(len(result["layer_partitions"]), 32)
                        self.assertEqual(sum(layer["edge_head_count"] for layer in result["layer_partitions"]), 512)
                        self.assertEqual(sum(layer["cloud_head_count"] for layer in result["layer_partitions"]), 512)
                        self.assertEqual(sum(layer["ffn_assignment"] == 0 for layer in result["layer_partitions"]), 16)
        mock.assert_not_awaited()

    def test_fixed_file_values_are_used_without_mutating_the_file(self):
        path = Path(self.files[self.names[0]])
        payload = json.loads(path.read_text())
        payload["layer_partitions"][0]["head_assignments"] = [0] * 32
        path.write_text(json.dumps(payload))
        before = path.read_bytes()
        result = asyncio.run(resolve_runtime_decision("task", self.names[0], self.names[0].lower(), {}))
        self.assertEqual(result["layer_partitions"][0]["edge_head_count"], 32)
        self.assertEqual(path.read_bytes(), before)

    def test_other_llama_models_still_call_algorithm(self):
        for name in ("Llama-3.2-3B", "Llama-3.2-3B-Instruct"):
            with self.subTest(model=name):
                mock = AsyncMock(return_value={"model_type": name})
                with patch("app.services.algorithm_dispatcher.request_algorithm_decision", mock):
                    result = asyncio.run(resolve_runtime_decision("task", name, name.lower(), {"input": "metrics"}))
                mock.assert_awaited_once_with("task", name, {"input": "metrics"})
                self.assertFalse(uses_fixed_runtime_strategy(name.lower()))
                self.assertEqual(result["model_type"], name)

    def test_disabling_override_restores_dynamic_policy(self):
        with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", "{}"):
            for name in self.names:
                mock = AsyncMock(return_value={"model_type": name})
                with patch("app.services.algorithm_dispatcher.request_algorithm_decision", mock):
                    asyncio.run(resolve_runtime_decision("task", name, name.lower(), {}))
                mock.assert_awaited_once()
                self.assertFalse(uses_fixed_runtime_strategy(name.lower()))

    def test_model_selection_api_exposes_fixed_models_as_selectable(self):
        app = FastAPI()
        app.include_router(router, prefix="/api/v1/schedule")
        async def current_user():
            return "fixed-test-user"

        app.dependency_overrides[get_current_openwebui_user_id] = current_user

        async def fetch():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/v1/schedule/models")
            self.assertEqual(response.status_code, 200, response.text)
            return {entry["model_type"]: entry for entry in response.json()}

        catalog = asyncio.run(fetch())
        for name in self.names:
            self.assertEqual(catalog[name]["strategy_kind"], "fixed_layer_wise")
            self.assertEqual(catalog[name]["capabilities"], ["generation"])
        self.assertEqual(catalog["BERT-Base-Uncased"]["strategy_kind"], "fixed_bert_encoder")
        self.assertEqual(catalog["Llama-3.2-3B-Instruct"]["strategy_kind"], "algorithm")

    def test_invalid_mapping_is_rejected(self):
        bad = ["{", "[]", json.dumps({"unknown": "/tmp/layout.json"}),
               json.dumps({"BERT-Base-Uncased": "/tmp/layout.json"}),
               json.dumps({self.names[0]: "relative.json"}),
               json.dumps({self.names[0]: ""}), json.dumps({self.names[0]: False}),
               json.dumps({self.names[0]: self.files[self.names[0]], self.names[0].lower(): self.files[self.names[0]]})]
        for raw in bad:
            with self.subTest(raw=raw), patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", raw):
                with self.assertRaises((ValueError, TypeError)):
                    fixed_generation_strategy_files()

    def test_fixed_decision_survives_task_storage_and_strategy_api(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        app = FastAPI()
        app.include_router(router, prefix="/api/v1/schedule")

        async def current_user():
            return "fixed-test-user"

        async def database():
            with sessions() as session:
                yield session

        app.dependency_overrides[get_current_openwebui_user_id] = current_user
        app.dependency_overrides[get_db] = database
        for index, name in enumerate(self.names):
            decision = asyncio.run(resolve_runtime_decision("task", name, name.lower(), {}))
            with sessions() as session:
                session.add(ScheduleTask(task_id=str(index), openwebui_user_id="fixed-test-user",
                                         model_type=name, strategy_payload=json.dumps(decision)))
                session.commit()

        async def fetch():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                for index in range(len(self.names)):
                    response = await client.get(f"/api/v1/schedule/tasks/{index}/strategy")
                    self.assertEqual(response.status_code, 200, response.text)
                    decision = response.json()["decision"]
                    self.assertEqual(decision["strategy_kind"], "fixed_layer_wise")
                    self.assertEqual(decision["edge_head_count_total"], 512)
                    self.assertEqual(decision["cloud_head_count_total"], 512)
                    self.assertEqual(decision["runtime_adjustments"], [])

        asyncio.run(fetch())

    def test_missing_or_malformed_file_never_falls_back_to_policy(self):
        path = Path(self.files[self.names[0]])
        for content in (None, "{", "[]", "{}"):
            with self.subTest(content=content):
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(content)
                mock = AsyncMock(side_effect=AssertionError("No HTTP fallback"))
                with patch("app.services.algorithm_dispatcher.request_algorithm_decision", mock):
                    with self.assertRaises((OSError, ValueError)):
                        asyncio.run(resolve_runtime_decision("task", self.names[0], self.names[0].lower(), {}))
                mock.assert_not_awaited()

    def test_wrong_model_and_invalid_partition_are_rejected(self):
        path = Path(self.files[self.names[0]])
        original = json.loads(path.read_text())
        bad = []
        wrong_model = json.loads(json.dumps(original))
        wrong_model["model_type"] = self.names[1]
        bad.append(wrong_model)
        short = json.loads(json.dumps(original))
        short["layer_partitions"].pop()
        bad.append(short)
        invalid_type = json.loads(json.dumps(original))
        invalid_type["layer_partitions"][0]["head_assignments"][0] = True
        bad.append(invalid_type)
        for value in bad:
            path.write_text(json.dumps(value))
            mock = AsyncMock(side_effect=AssertionError("No HTTP fallback"))
            with patch("app.services.algorithm_dispatcher.request_algorithm_decision", mock):
                with self.assertRaises(ValueError):
                    asyncio.run(resolve_runtime_decision("task", self.names[0], self.names[0].lower(), {}))
            mock.assert_not_awaited()

    def test_catalog_without_overrides_retains_existing_defaults(self):
        with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", "{}"):
            catalog = {row["model_type"]: row for row in list_model_catalog()}
        for name in self.names:
            self.assertEqual(catalog[name]["strategy_kind"], "algorithm")
