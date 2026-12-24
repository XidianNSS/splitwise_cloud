"""Build a local, non-secret configuration delta for the existing dual CUDA deployment."""

import argparse
import json
from copy import deepcopy
from pathlib import Path

NAME = "DeepSeek-Coder-33B-base"
RUNTIME = NAME.lower()
BASE = {"llama-3.2-1b-instruct", "llama-3.2-3b-instruct", "qwen2.5-7b-instruct"}
ENCODER = "erlangshen-megatronbert-3.9b-chinese"
STRATEGY = "ModelSplit/configs/deepseek_coder_33b_osnip_fixed.json"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def registration(role, art, fingerprint):
    require(role in {"decode", "prefill", "coordinator", "openai"}, "unknown role")
    server = str(art / "server")
    protected = dict(
        scheme="aloepri_osnip_prompt_only",
        server_dir=server,
        artifact_fingerprint=fingerprint,
    )
    if role in {"prefill", "coordinator"}:
        protected["client_secret"] = str(art / "client/client_secret.pt")
    if role == "prefill":
        protected["osnip_encoder_dir"] = str(art / "osnip")
    return dict(model_type=RUNTIME, model_path=server, encrypted_model=protected)


def append_entry(registry, entry):
    result = deepcopy(registry)
    rows = result["models"]
    current = [row["model_type"].lower() for row in rows]
    if RUNTIME in current:
        require(rows[current.index(RUNTIME)] == entry, "conflicting 33B registration")
    else:
        rows.append(entry)
    require(
        len(rows) == 5
        and {m["model_type"].lower() for m in rows} == BASE | {RUNTIME, ENCODER},
        "expected exactly four generation models and one encoder",
    )
    return result


def update_scheduler(env, strategy):
    layers = read(strategy)
    require(
        layers["model_type"].lower() == RUNTIME
        and len(layers["layer_partitions"]) == 62,
        "invalid Coder strategy",
    )
    for i, part in enumerate(layers["layer_partitions"]):
        require(
            part["layer_id"] == i
            and part["head_assignments"] == [0] * 7 + [1] * 49
            and part["ffn_assignment"] == 1,
            "expected fixed 7/49 heads and cloud FFN",
        )
    require(
        env.get("ERLANGSHEN_ENCODER_ENABLED", "").lower() == "true", "encoder disabled"
    )
    require(
        not (
            {x.strip().lower() for x in env.get("DISABLED_MODEL_TYPES", "").split(",")}
            & (BASE | {ENCODER, RUNTIME})
        ),
        "required model disabled",
    )
    require(
        all(
            v == "fixed"
            for v in json.loads(env.get("SPLIT_STRATEGY_MODES") or "{}").values()
        ),
        "expected existing fixed policy",
    )
    mapping = json.loads(env["FIXED_GENERATION_STRATEGY_FILES"])
    for key, value in mapping.items():
        if key.lower() == RUNTIME:
            require(value == str(strategy), "conflicting fixed strategy")
            break
    else:
        mapping[NAME] = str(strategy)
    require(
        len(mapping) == 4 and {k.lower() for k in mapping} == BASE | {RUNTIME},
        "unexpected model set",
    )
    env["FIXED_GENERATION_STRATEGY_FILES"] = json.dumps(mapping, separators=(",", ":"))
    env["CLOUD_SLOT_STARTUP_TIMEOUT_SECONDS"] = str(
        max(480, int(env.get("CLOUD_SLOT_STARTUP_TIMEOUT_SECONDS", 0)))
    )


def plan(root, fingerprint):
    require(
        len(fingerprint) == 64 and all(c in "0123456789abcdef" for c in fingerprint),
        "invalid fingerprint",
    )
    candidate = root / "releases/ds33-fp16"
    require(
        read(candidate / "verified.json")["fingerprint"] == fingerprint,
        "candidate digest mismatch",
    )
    services = read(root / "config/services.json")
    cloud = "scheduler" in services
    roles = ["decode"] if cloud else ["prefill", "coordinator", "openai"]
    result = {}
    for role in roles:
        name = f"config/model_registry.{role}.json"
        (item,) = read(candidate / name)["models"]
        art = Path(item["model_path"]).parent
        require(
            art.is_absolute() and item == registration(role, art, fingerprint),
            f"unexpected {role} registration",
        )
        config = read(art / "server/config.json")
        require(
            config.get("dtype", config.get("torch_dtype")) == "float16"
            and config.get("aloepri_variant") == "expanded-corrected"
            and config["hidden_size"] == 7392,
            "expected corrected FP16 expanded weights",
        )
        if role == "prefill":
            require(
                (art / "client/client_secret.pt").is_file()
                and (art / "osnip").is_dir(),
                "missing edge artifacts",
            )
        result[name] = append_entry(read(root / name), item)
        svc = services["scheduler" if cloud else role]
        env = svc["env"]
        require(
            env[role.upper() + "_MODEL_REGISTRY_PATH"] == str(root / name),
            "wrong registry path",
        )
        if role in {"decode", "prefill"}:
            key = "RUNTIME_EDGE_CONFIRMATION_WAIT_TIMEOUT_MS"
            env[key] = str(max(600000, int(env.get(key, 0))))
        if cloud:
            update_scheduler(env, root / STRATEGY)
    result["config/services.json"] = services
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fingerprint")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    files = plan(Path.cwd(), args.fingerprint)
    args.output.mkdir(mode=0o700, exist_ok=False)
    for name, data in files.items():
        (args.output / Path(name).name).write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
