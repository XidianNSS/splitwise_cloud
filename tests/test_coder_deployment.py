import json
import tempfile
import unittest
from pathlib import Path

from scripts.prepare_coder33 import (
    BASE,
    ENCODER,
    NAME,
    RUNTIME,
    append_entry,
    registration,
    update_scheduler,
)


class CoderDeploymentTest(unittest.TestCase):
    def test_role_separation(self):
        for role in ("decode", "openai", "prefill", "coordinator"):
            entry = registration(role, Path("models/coder"), "a" * 64)
            spec = entry["encrypted_model"]
            self.assertEqual(
                "client_secret" in spec, role in {"prefill", "coordinator"}
            )
            self.assertEqual("osnip_encoder_dir" in spec, role == "prefill")
            self.assertEqual(spec["scheme"], "aloepri_osnip_prompt_only")

    def test_preserve_catalog_and_reject_conflicts(self):
        registry = {"models": [{"model_type": key} for key in sorted(BASE | {ENCODER})]}
        item = registration("decode", Path("models/coder"), "a" * 64)
        result = append_entry(registry, item)
        self.assertEqual(len(result["models"]), 5)
        self.assertEqual(result["models"][:-1], registry["models"])
        self.assertEqual(append_entry(result, item), result)
        with self.assertRaises(ValueError):
            append_entry(result, dict(item, model_path="/wrong"))

    def test_fixed_only(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "strategy.json"
            policy = dict(
                model_type=RUNTIME,
                layer_partitions=[
                    dict(
                        layer_id=i,
                        head_assignments=[0] * 7 + [1] * 49,
                        ffn_assignment=1,
                    )
                    for i in range(62)
                ],
            )
            p.write_text(json.dumps(policy))
            fixed = {key: "/" + key for key in BASE}
            env = {
                "ERLANGSHEN_ENCODER_ENABLED": "true",
                "ADMISSION_GPU_ID": "0",
                "FIXED_GENERATION_STRATEGY_FILES": json.dumps(fixed),
            }
            update_scheduler(env, p)
            update_scheduler(env, p)
            self.assertEqual(
                json.loads(env["FIXED_GENERATION_STRATEGY_FILES"]),
                {**fixed, NAME: str(p)},
            )
            self.assertEqual(env["ADMISSION_GPU_ID"], "0")
            self.assertEqual(env["CLOUD_SLOT_STARTUP_TIMEOUT_SECONDS"], "480")
            with self.assertRaises(ValueError):
                update_scheduler(dict(env, DISABLED_MODEL_TYPES=NAME), p)
            policy["layer_partitions"][61]["ffn_assignment"] = 0
            p.write_text(json.dumps(policy))
            with self.assertRaises(ValueError):
                update_scheduler(env, p)
