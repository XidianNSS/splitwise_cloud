import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

TMPDIR = tempfile.mkdtemp(prefix="splitwise-cloud-prom-test-")
os.environ["SQLITE_DB_PATH"] = os.path.join(TMPDIR, "test_cloud_edge.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.services import prometheus_metrics


class PrometheusMetricsBestChipTest(unittest.IsolatedAsyncioTestCase):
    async def test_multi_chip_metrics_use_chip_with_largest_free_memory(self) -> None:
        async def fake_query_prom(_client, query):
            for name, expected_query in prometheus_metrics.PROMETHEUS_QUERY_TEMPLATES["ascend"].items():
                if expected_query.format(ip_regex="^10.144.144.102:.*") == query:
                    return {
                        "cpu": 11.0,
                        "mem": 22.0,
                        "gpu_util": 55.0,
                        "gpu_used": 900.0,
                        "gpu_free": 1100.0,
                    }[name]
            raise AssertionError(f"unexpected aggregate query: {query}")

        async def fake_query_prom_series(_client, query):
            formatted = {
                name: template.format(ip_regex="^10.144.144.102:.*")
                for name, template in prometheus_metrics.PER_CHIP_QUERY_TEMPLATES["ascend"].items()
            }
            if query == formatted["util"]:
                return [
                    {"labels": {"npu_id": "0"}, "value": 10.0},
                    {"labels": {"npu_id": "1"}, "value": 80.0},
                ]
            if query == formatted["used_mb"]:
                return [
                    {"labels": {"npu_id": "0"}, "value": 800.0},
                    {"labels": {"npu_id": "1"}, "value": 100.0},
                ]
            if query == formatted["total_mb"]:
                return [
                    {"labels": {"npu_id": "0"}, "value": 1000.0},
                    {"labels": {"npu_id": "1"}, "value": 1000.0},
                ]
            raise AssertionError(f"unexpected chip query: {query}")

        with (
            patch.object(prometheus_metrics, "resolve_accelerator_type", return_value="ascend"),
            patch.object(prometheus_metrics, "query_prom", new=AsyncMock(side_effect=fake_query_prom)),
            patch.object(prometheus_metrics, "query_prom_series", new=AsyncMock(side_effect=fake_query_prom_series)),
        ):
            metrics = await prometheus_metrics.fetch_metrics_from_prometheus("10.144.144.102")

        self.assertEqual(metrics["gpu_mem_used_mb"], 100.0)
        self.assertEqual(metrics["gpu_mem_total_mb"], 1000.0)
        self.assertEqual(metrics["gpu_util_percent"], 80.0)
        self.assertEqual(metrics["chips"][1]["chip_id"], "1")
        self.assertEqual(metrics["chips"][1]["used_mb"], 100.0)

    async def test_aggregate_metrics_are_kept_when_chip_metrics_are_unavailable(self) -> None:
        async def fake_query_prom(_client, query):
            for name, expected_query in prometheus_metrics.PROMETHEUS_QUERY_TEMPLATES["nvidia"].items():
                if expected_query.format(ip_regex="^10.144.144.103:.*") == query:
                    return {
                        "cpu": 11.0,
                        "mem": 22.0,
                        "gpu_util": 33.0,
                        "gpu_used": 444.0,
                        "gpu_free": 555.0,
                    }[name]
            raise AssertionError(f"unexpected aggregate query: {query}")

        with (
            patch.object(prometheus_metrics, "resolve_accelerator_type", return_value="nvidia"),
            patch.object(prometheus_metrics, "query_prom", new=AsyncMock(side_effect=fake_query_prom)),
            patch.object(prometheus_metrics, "query_prom_series", new=AsyncMock(return_value=[])),
        ):
            metrics = await prometheus_metrics.fetch_metrics_from_prometheus("10.144.144.103")

        self.assertEqual(metrics["gpu_mem_used_mb"], 444.0)
        self.assertEqual(metrics["gpu_mem_total_mb"], 999.0)
        self.assertEqual(metrics["gpu_util_percent"], 33.0)
        self.assertEqual(metrics["chips"], [])

    async def test_forced_refresh_bypasses_cache_and_uses_original_sample_time(self):
        ip = "10.144.144.103"
        labels = {"instance": f"{ip}:9400", "gpu": "0"}
        queries = []
        create_client = httpx.AsyncClient

        def prom_reply(request):
            queries.append(request.url.params["query"])
            return httpx.Response(200, json={"data": {"result": [
                {"metric": {**labels, "__name__": "DCGM_FI_DEV_FB_USED"}, "values": [[101, "15000"], [103, "1024"]]},
                {"metric": {**labels, "__name__": "DCGM_FI_DEV_FB_FREE"}, "values": [[101, "17000"], [103, "30976"]]},
                {"metric": {**labels, "gpu": "1", "__name__": "DCGM_FI_DEV_FB_USED"}, "values": [[101, "0"]]},
                {"metric": {**labels, "gpu": "1", "__name__": "DCGM_FI_DEV_FB_FREE"}, "values": [[101, "32000"]]},
                {"metric": {}, "values": [[101, "malformed"]]},
            ]}})

        def mock_client(**kwargs):
            return create_client(transport=httpx.MockTransport(prom_reply), **kwargs)

        with (
            patch.object(prometheus_metrics, "prometheus_metrics_cache", prometheus_metrics.PrometheusMetricsCache()),
            patch.object(prometheus_metrics, "fetch_metrics_from_prometheus", return_value={"chips": []}),
            patch.object(prometheus_metrics.httpx, "AsyncClient", side_effect=mock_client),
        ):
            prometheus_metrics.prometheus_metrics_cache.set("nvidia:" + ip, {"cached": True})
            self.assertEqual(await prometheus_metrics.get_prometheus_metrics(ip), {"cached": True})
            result = await prometheus_metrics.get_prometheus_metrics(ip, force_refresh=True, gpu_sample_after=101)
            self.assertEqual(result["gpu_memory_sample_at"], 103.0)
            self.assertEqual(result["gpu_mem_used_mb"], 1024.0)
            self.assertEqual(result["gpu_mem_total_mb"], 32000.0)
            self.assertEqual(len(queries), 1)
            self.assertIn("DCGM_FI_DEV_FB_USED|DCGM_FI_DEV_FB_FREE", queries[0])

    async def test_partial_or_unmatched_card_samples_cannot_confirm_capacity(self):
        ip = "10.144.144.103"
        labels = {"instance": f"{ip}:9400", "gpu": "0"}
        used = {"metric": {**labels, "__name__": "DCGM_FI_DEV_FB_USED"}, "values": [[100, "14000"]]}
        free = {"metric": {**labels, "__name__": "DCGM_FI_DEV_FB_FREE"}, "values": [[101, "18000"]]}
        different_chip = {**free, "metric": {**free["metric"], "UUID": "another-card"}, "values": [[100, "31000"]]}
        create_client = httpx.AsyncClient

        def mock_client(**kwargs):
            def reply(_):
                return httpx.Response(200, json={"data": {"result": [used, free, different_chip]}})
            return create_client(transport=httpx.MockTransport(reply), **kwargs)

        with patch.object(prometheus_metrics.httpx, "AsyncClient", side_effect=mock_client):
            self.assertEqual(await prometheus_metrics.fetch_admission_memory_samples(ip), [])

    async def test_release_drops_affected_snapshots_and_blocks_late_cache_write(self):
        ip = "10.144.144.103"
        other_ip = "10.144.144.104"
        cache = prometheus_metrics.PrometheusMetricsCache()
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def fetch(_):
            entered.set()
            await finish.wait()
            return {"old": True}

        with (
            patch.object(prometheus_metrics, "_memory_releases", {}),
            patch.object(prometheus_metrics, "prometheus_metrics_cache", cache),
            patch.object(prometheus_metrics, "fetch_metrics_from_prometheus", side_effect=fetch),
        ):
            cache.set("nvidia:" + other_ip, {"other": True})
            pending = asyncio.create_task(prometheus_metrics.get_prometheus_metrics(ip))
            await entered.wait()
            cache.set("nvidia:" + ip, {"also_old": True})
            prometheus_metrics.record_runtime_memory_release([ip])
            self.assertIsNotNone(prometheus_metrics.get_recent_runtime_memory_release(ip))
            finish.set()
            self.assertEqual(await pending, {"old": True})
            self.assertIsNone(cache.get("nvidia:" + ip))
            self.assertEqual(cache.get("nvidia:" + other_ip), {"other": True})


if __name__ == "__main__":
    unittest.main()
