import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.config import settings
from app.services.algorithm_dispatcher import resolve_runtime_decision
from app.services.model_registry import list_model_catalog


class TestQwen25FixedStrategy(unittest.IsolatedAsyncioTestCase):
    name = "Qwen2.5-7B-Instruct"

    async def test_uses_fixed_layout_and_never_falls_back_to_policy(self):
        model = next(model for model in list_model_catalog() if model["model_type"] == self.name)
        self.assertEqual(model["strategy_kind"], "fixed_layer_wise")
        self.assertEqual(model["architecture"], "qwen2")
        self.assertEqual(model["deployment_mode"], "encrypted")
        policy = AsyncMock()
        with patch("app.services.algorithm_dispatcher.request_algorithm_decision", policy):
            with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", "{}"):
                with self.assertRaisesRegex(ValueError, "缺少固定切分配置"):
                    await resolve_runtime_decision("task", self.name, self.name.lower(), {})
            with TemporaryDirectory() as directory:
                path = Path(directory) / "qwen.json"
                path.write_text(json.dumps({"model_type": self.name, "layer_partitions": [
                    {"layer_id": index, "head_assignments": [0] * 14 + [1] * 14, "ffn_assignment": 1}
                    for index in range(28)
                ]}))
                overrides = json.dumps({self.name: str(path)})
                with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", overrides):
                    decision = await resolve_runtime_decision("task", self.name, self.name.lower(), {})
                    invalid = json.loads(path.read_text())
                    invalid["layer_partitions"][0]["head_assignments"][0] = 1
                    path.write_text(json.dumps(invalid))
                    with self.assertRaisesRegex(ValueError, "完整 GQA 组"):
                        await resolve_runtime_decision("task", self.name, self.name.lower(), {})
                    invalid["layer_partitions"][0]["head_assignments"][0] = 0
                    invalid["layer_partitions"][0]["ffn_assignment"] = 2
                    path.write_text(json.dumps(invalid))
                    with self.assertRaisesRegex(ValueError, "FFN 分配到云端"):
                        await resolve_runtime_decision("task", self.name, self.name.lower(), {})
                self.assertEqual(len(decision["layer_partitions"]), 28)
                self.assertEqual(decision["layer_partitions"][0]["edge_head_count"], 14)
                self.assertEqual(decision["layer_partitions"][0]["cloud_head_count"], 14)
                self.assertTrue(all(layer["ffn_assignment"] == 1 for layer in decision["layer_partitions"]))
        policy.assert_not_awaited()
