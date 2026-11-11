import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services.algorithm_dispatcher import normalize_algorithm_decision, build_algorithm_request_payload


class PolicyModelAliasesTest(unittest.TestCase):
    def test_outbound_policy_identifier_preserves_base_instruct_distinction(self):
        for name in ["Llama-3.2-3B", "Llama-3.2-3B-Instruct"]:
            payload = build_algorithm_request_payload(model_type=name, model_type_key=name.lower(),
                edge_metrics={}, cloud_metrics={}, network_metrics={}, edge_storage_limit_gb=16)
            self.assertEqual(payload['model_type'], 'meta-llama/' + name)
            decision = normalize_algorithm_decision(name, self.payload(payload['model_type']))
            self.assertEqual(decision['model_type'], name)

    def payload(self, name):
        return {"status": "ok", "model_type": name, "layer_partitions": [
            {"layer_id": i, "head_assignments": [0, 1] * 12, "ffn_assignment": 1}
            for i in range(28)]}

    def test_official_identifiers_preserve_requested_identity(self):
        for name in ["Llama-3.2-3B", "Llama-3.2-3B-Instruct"]:
            result = normalize_algorithm_decision(name, self.payload("meta-llama/" + name))
            self.assertEqual(result["model_type"], name)
            self.assertEqual(len(result["layer_partitions"]), 28)

    def test_base_and_instruct_are_not_interchangeable(self):
        for requested, returned in [("Llama-3.2-3B", "Llama-3.2-3B-Instruct"),
                                    ("Llama-3.2-3B-Instruct", "Llama-3.2-3B")]:
            with self.assertRaisesRegex(ValueError, "model_type"):
                normalize_algorithm_decision(requested, self.payload("meta-llama/" + returned))

    def test_unknown_namespace_and_other_models_remain_rejected(self):
        for name in ["other/Llama-3.2-3B-Instruct", "Meta-Llama-3.1-8B-Instruct", "BERT-Base-Uncased"]:
            with self.assertRaisesRegex(ValueError, "model_type"):
                normalize_algorithm_decision("Llama-3.2-3B-Instruct", self.payload(name))
