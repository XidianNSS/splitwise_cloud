import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services import algorithm_dispatcher as dispatcher
from app.services.model_registry import runtime_strategy_kind

KEY = "qwen2.5-7b-instruct"
NAME = "Qwen2.5-7B-Instruct"


class DynamicRouteTest(unittest.TestCase):
    def payload(self):
        return dispatcher.build_algorithm_request_payload(
            model_type=NAME, model_type_key=KEY, task_id="t", edge_metrics={}, cloud_metrics={},
            network_metrics={"estimated_bandwidth_mbps": 1024}, edge_storage_limit_gb=12, prompt_len=222)

    def decision(self):
        return {"status": "ok", "task_id": "t", "model_type": "Qwen/" + NAME,
                "decision": {"candidate_id": "heads_7_edge_ffn_prefix_2", "acceptance_only": True},
                "layer_partitions": [
                    {"layer_id": i, "head_assignments": [0]*7 + [1]*21, "ffn_assignment": int(i >= 2)}
                    for i in range(28)]}

    def test_dynamic_overrides_fixed_and_preserves_whole_ffn(self):
        payload = self.payload()
        self.assertEqual(payload["prompt_len"], 222)
        self.assertEqual(payload["env"]["edge"]["model_spec"]["num_key_value_heads"], 4)
        with patch.object(dispatcher.settings, "SPLIT_STRATEGY_MODES", json.dumps({NAME: "dynamic"})), \
             patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as post:
            self.assertEqual(runtime_strategy_kind(KEY), "algorithm")
            body = self.decision()
            post.return_value = httpx.Response(200, json=body, request=httpx.Request("POST", "http://localhost"))
            result = asyncio.run(dispatcher.resolve_runtime_decision("t", NAME, KEY, payload))
            self.assertEqual(result["layer_partitions"][0]["ffn_assignment"], 0)
            self.assertEqual(result["candidate_id"], body["decision"]["candidate_id"])
            with self.assertRaises(ValueError):
                asyncio.run(dispatcher.resolve_runtime_decision("wrong", NAME, KEY, payload))
            body["decision"]["partition_sha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "digest"):
                dispatcher.normalize_algorithm_decision(NAME, body, dynamic=True)
            body["layer_partitions"][0]["head_assignments"][0] = 1
            with self.assertRaisesRegex(ValueError, "GQA"):
                dispatcher.normalize_algorithm_decision(NAME, body, dynamic=True)

    def test_fallback_is_explicit_and_resource_rejection_is_terminal(self):
        with patch.object(dispatcher, "request_algorithm_decision", new_callable=AsyncMock) as call, \
             patch.object(dispatcher, "fixed_decision", return_value={}) as fixed:
            call.side_effect = httpx.ConnectError("offline")
            for mode in ("dynamic", "dynamic_with_fallback"):
                with patch.object(dispatcher.settings, "SPLIT_STRATEGY_MODES", json.dumps({KEY: mode})):
                    if mode == "dynamic":
                        with self.assertRaises(httpx.ConnectError):
                            asyncio.run(dispatcher.resolve_runtime_decision("t", NAME, KEY, self.payload()))
                        fixed.assert_not_called()
                    else:
                        result = asyncio.run(dispatcher.resolve_runtime_decision("t", NAME, KEY, self.payload()))
                        self.assertEqual(result["strategy_source"], "fixed_fallback")
                        call.side_effect = httpx.HTTPStatusError(
                            "oom", request=httpx.Request("POST", "http://localhost"), response=httpx.Response(409))
                        with self.assertRaises(httpx.HTTPStatusError):
                            asyncio.run(dispatcher.resolve_runtime_decision("t", NAME, KEY, self.payload()))
                        fixed.assert_called_once()
