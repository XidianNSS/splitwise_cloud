import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import schedule_orchestrator as orchestrator
from app.services.prometheus_metrics import RuntimeMemoryRelease


def gpu_metrics(free_mb, *, sampled_at=0.0, memory_percent=10.0):
    return {
        "gpu_mem_total_mb": 32000,
        "gpu_mem_used_mb": 32000 - free_mb,
        "gpu_memory_sample_at": sampled_at,
        "memory_percent": memory_percent,
    }


class ReleaseMemoryAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.db = Mock()
        self.task = SimpleNamespace(task_id="qwen-reload")
        self.metrics = {"edge": gpu_metrics(24000), "cloud": gpu_metrics(16454)}
        self.ips = {"edge": "10.144.144.104", "cloud": "10.144.144.103"}
        self.release = RuntimeMemoryRelease(released_at=100.0, deadline=45.0)
        patches.enter_context(patch.object(orchestrator.settings, "MODEL_STARTUP_RESOURCE_CHECK_ENABLED", True))
        self.recent = patches.enter_context(patch.object(
            orchestrator, "get_recent_runtime_memory_release",
            side_effect=lambda ip: self.release if ip == self.ips["cloud"] else None,
        ))
        self.clock = patches.enter_context(patch.object(orchestrator, "monotonic", return_value=0.0))
        self.lease = patches.enter_context(patch.object(
            orchestrator, "resolve_current_schedule_task",
            return_value=(SimpleNamespace(task=self.task), ""),
        ))
        self.update = patches.enter_context(patch.object(orchestrator, "update_task"))
        self.fetch = patches.enter_context(patch.object(orchestrator, "get_prometheus_metrics", new_callable=AsyncMock))
        patches.enter_context(patch.object(orchestrator, "GPU_RELEASE_POLL_SECONDS", 0))

    async def check(self):
        return await orchestrator._check_startup_after_memory_release(
            self.db, self.task, model_type_key="qwen2.5-7b-instruct", device_ips=self.ips, metrics=self.metrics,
        )

    async def test_same_task_waits_for_both_the_scrape_and_exporter_to_catch_up(self):
        cloud_samples = iter([
            gpu_metrics(31000, sampled_at=99.0),
            gpu_metrics(16454, sampled_at=101.0),
            gpu_metrics(31460, sampled_at=102.0),
        ])
        self.fetch.side_effect = lambda ip, **kw: (
            next(cloud_samples) if ip == self.ips["cloud"] else gpu_metrics(24000, sampled_at=102.0)
        )
        self.assertEqual(await self.check(), [])
        self.assertEqual(self.metrics["cloud"]["gpu_mem_used_mb"], 540)
        self.update.assert_called_once()
        self.assertEqual([call.args[0] for call in self.fetch.await_args_list], list(self.ips.values()) * 3)
        for call in self.fetch.await_args_list:
            cutoff = self.release.released_at if call.args[0] == self.ips["cloud"] else 0.0
            self.assertEqual(call.kwargs, {"force_refresh": True, "gpu_sample_after": cutoff})

    async def test_real_shortage_is_reported_when_the_retry_window_expires(self):
        self.fetch.return_value = gpu_metrics(12000, sampled_at=101.0)
        self.clock.side_effect = (0.0, 45.0)
        failures = await self.check()
        self.assertIn("free_gpu_mem_mb=12000.00", failures[0])
        self.assertIn("required=24576.00", failures[0])

    async def test_qwen_fp32_workspace_boundary(self):
        self.recent.side_effect = None
        self.recent.return_value = None
        self.metrics["cloud"] = gpu_metrics(24575)
        self.assertTrue(await self.check())
        self.metrics["cloud"] = gpu_metrics(24576)
        self.assertEqual(await self.check(), [])

    async def test_missing_post_release_sample_does_not_allow_dispatch(self):
        self.fetch.return_value = gpu_metrics(31000, sampled_at=99.0)
        self.clock.side_effect = (0.0, 45.0)
        self.assertEqual(await self.check(), ["10.144.144.103 未取得释放后的显存监控样本"])

    async def test_recovers_cloud_only_if_fresh_edge_check_also_passes(self):
        self.fetch.side_effect = [
            gpu_metrics(6000, sampled_at=101.0),
            gpu_metrics(31460, sampled_at=101.0),
        ]
        failures = await self.check()
        self.assertEqual(len(failures), 1)
        self.assertIn("边端设备 剩余显存不足", failures[0])

    async def test_other_admission_failures_are_not_delayed(self):
        self.metrics["cloud"] = gpu_metrics(16454, memory_percent=100)
        failures = await self.check()
        self.assertIn("内存使用率过高", failures[0])
        self.fetch.assert_not_awaited()

    async def test_no_recent_release_uses_existing_admission(self):
        self.recent.side_effect = None
        self.recent.return_value = None
        failures = await self.check()
        self.assertIn("free_gpu_mem_mb=16454.00", failures[0])
        self.fetch.assert_not_awaited()

    async def test_healthy_capacity_does_not_wait_after_release(self):
        self.metrics["cloud"] = gpu_metrics(31460)
        self.assertEqual(await self.check(), [])
        self.fetch.assert_not_awaited()

    async def test_replaced_task_does_not_continue_admission(self):
        self.fetch.return_value = gpu_metrics(31460, sampled_at=101.0)
        self.lease.return_value = (None, "superseded")
        self.assertIsNone(await self.check())
        self.assertEqual(self.fetch.await_count, 2)
