from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.deps import get_current_edge_session, get_current_openwebui_user_id, get_db
from app.api.v1.schedule import router
from app.core.config import settings
from app.services.model_registry import canonicalize_model_type


class DisabledModelsTests(unittest.IsolatedAsyncioTestCase):
    async def test_retired_models_are_hidden_and_rejected_before_scheduling(self):
        app = FastAPI()
        app.include_router(router, prefix="/api/v1/schedule")
        app.dependency_overrides[get_current_openwebui_user_id] = lambda: "test-user"
        app.dependency_overrides[get_current_edge_session] = lambda: SimpleNamespace(cloud_device_id="cloud")
        app.dependency_overrides[get_db] = lambda: None
        disabled = frozenset({"meta-llama-3.1-8b-instruct", "deepseek-r1-distill-llama-8b", "llama-3.2-3b",
                              "bert-base-uncased"})
        accepted = AsyncMock()
        with (
            patch.object(settings, "DISABLED_MODEL_TYPES", disabled),
            patch.object(settings, "ERLANGSHEN_ENCODER_ENABLED", True),
            patch("app.api.v1.schedule.accept_schedule_task", accepted),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                directory = await client.get("/api/v1/schedule/models")
                self.assertEqual(directory.status_code, 200)
                self.assertEqual({entry["model_type"] for entry in directory.json()}, {
                    "Llama-3.2-1B-Instruct", "Llama-3.2-3B-Instruct", "Qwen2.5-7B-Instruct",
                    "Erlangshen-MegatronBert-3.9B-Chinese",
                })
                for name in ("Meta-Llama-3.1-8B-Instruct", "DeepSeek-R1-Distill-Llama-8B", "  LLama-3.2-3B "):
                    with self.subTest(model=name):
                        reply = await client.post("/api/v1/schedule/trigger", json={"model_type": name})
                        self.assertEqual(reply.status_code, 422)
                        self.assertIn("已从当前部署移除", reply.json()["detail"])
            self.assertEqual(canonicalize_model_type("  LLama-3.2-3B "), "Llama-3.2-3b")
        accepted.assert_not_awaited()

    def test_erlangshen_requires_deployment_artifacts_to_be_enabled(self):
        from app.services.model_registry import list_model_catalog

        with patch.object(settings, "ERLANGSHEN_ENCODER_ENABLED", False):
            names = {entry["model_type"] for entry in list_model_catalog()}
            self.assertNotIn("Erlangshen-MegatronBert-3.9B-Chinese", names)
