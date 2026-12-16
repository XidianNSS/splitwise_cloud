import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.config import settings
from app.services.algorithm_dispatcher import resolve_runtime_decision
from app.services.model_registry import list_model_catalog
from app.services.prometheus_metrics import get_prometheus_metrics


class CoderTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_fixed_file(self):
        name = "DeepSeek-Coder-33B-base"
        with TemporaryDirectory() as root, patch(
            "app.services.algorithm_dispatcher.request_algorithm_decision", new_callable=AsyncMock
        ) as policy:
            path = Path(root) / "coder.json"
            with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", "{}"):
                self.assertNotIn(name, [m["model_type"] for m in list_model_catalog()])
            with patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", json.dumps({name:str(path)})):
                model = next(m for m in list_model_catalog() if m["model_type"] == name)
                self.assertEqual(model["runtime_model_type"], name.lower())
                self.assertEqual(model["deployment_mode"], "encrypted")
                layers = [dict(layer_id=i, head_assignments=[0]*7+[1]*49, ffn_assignment=1) for i in range(62)]
                path.write_text(json.dumps(dict(layer_partitions=layers)))
                decision = await resolve_runtime_decision("task", name, name.lower(), {})
                self.assertEqual(len(decision["layer_partitions"]), 62)
                layers[0]["head_assignments"] = [0]*14+[1]*42
                path.write_text(json.dumps(dict(layer_partitions=layers)))
                with self.assertRaisesRegex(ValueError, "7/49"):
                    await resolve_runtime_decision("task", name, name.lower(), {})
            policy.assert_not_awaited()

    async def test_cloud_device_does_not_change_edge(self):
        chips = [dict(chip_id=str(i), gpu_memory_sample_at=100, used=1, free=100+i) for i in range(2)]
        with patch.object(settings, "CLOUD_RUNTIME_REAL_HOST", "cloud"), patch.object(
            settings, "ADMISSION_GPU_ID", "0"
        ), patch.object(settings, "ADMISSION_CLOUD_GPU_ID", "1"), patch(
            "app.services.prometheus_metrics.fetch_metrics_from_prometheus", side_effect=lambda ip: {"chips":[]}
        ), patch("app.services.prometheus_metrics.fetch_admission_memory_samples",
                 side_effect=lambda ip: [dict(c) for c in chips]):
            for ip, expected in [("edge","0"), ("cloud","1")]:
                result = await get_prometheus_metrics(ip, force_refresh=True)
                self.assertEqual([c["chip_id"] for c in result["chips"]], [expected])
