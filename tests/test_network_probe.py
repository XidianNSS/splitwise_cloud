import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.config import settings
from app.services import algorithm_dispatcher, network_probe


class BandwidthTestCase(unittest.IsolatedAsyncioTestCase):
    async def inspect_bandwidth(self, *, enabled, measurements):
        with (
            patch.object(settings, "NETWORK_ENABLE_IPERF3", enabled),
            patch.object(settings, "NETWORK_DEFAULT_BANDWIDTH_MBPS", 1000.0),
            patch.object(network_probe.shutil, "which", return_value="/usr/bin/iperf3"),
            patch.object(network_probe, "ping_host", new=AsyncMock(return_value=(1.0, 0.0))),
            patch.object(network_probe, "_run_iperf_bandwidth", new=AsyncMock(side_effect=measurements)) as iperf,
        ):
            metrics = await network_probe.compute_network_metrics("edge", "cloud")
        return metrics["estimated_bandwidth_mbps"], iperf.await_count

    async def test_uses_lower_measured_bandwidth(self):
        self.assertEqual(await self.inspect_bandwidth(enabled=True, measurements=[820.12, 907.24]), (820.12, 2))

    async def test_missing_direction_leaves_bandwidth_unavailable(self):
        self.assertEqual(await self.inspect_bandwidth(enabled=True, measurements=[820.12, 0.0]), (None, 2))

    async def test_disabled_iperf3_retains_configured_bandwidth(self):
        self.assertEqual(await self.inspect_bandwidth(enabled=False, measurements=[]), (1000.0, 0))

    async def test_missing_bandwidth_blocks_dynamic_post_and_allows_fixed_encoder(self):
        request = {"env": {"network": {"estimated_bandwidth_mbps": None}}}
        with (
            patch.object(settings, "NETWORK_ENABLE_IPERF3", True),
            patch.object(settings, "FIXED_GENERATION_STRATEGY_FILES", "{}"),
            patch.object(algorithm_dispatcher, "request_algorithm_decision", new_callable=AsyncMock) as post,
        ):
            with self.assertRaisesRegex(ValueError, "带宽实测不可用"):
                await algorithm_dispatcher.resolve_runtime_decision("task", "Llama-3.2-3B", "llama-3.2-3b", request)
            model = "Erlangshen-MegatronBert-3.9B-Chinese"
            decision = await algorithm_dispatcher.resolve_runtime_decision("task", model, model.lower(), request)
        self.assertEqual(decision["strategy_kind"], "fixed_bert_encoder")
        post.assert_not_awaited()
