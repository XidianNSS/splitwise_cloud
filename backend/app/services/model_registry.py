import json
from pathlib import Path

from app.core.config import settings


MODEL_REGISTRY = {
    "deepseek-coder-33b-base": {
        "architecture": "llama", "num_hidden_layers": 62, "num_attention_heads": 56,
        "num_key_value_heads": 8, "head_dim": 128, "hidden_size": 7392,
        "intermediate_size": 19200, "vocab_size": 32256,
        "deployment_mode": "encrypted", "strategy_kind": "fixed_layer_wise",
        "edge_min_free_gpu_mem_mb": 8192, "cloud_min_free_gpu_mem_mb": 73728,
    },
    "erlangshen-megatronbert-3.9b-chinese": {
        "architecture": "megatron-bert", "capability": "embeddings",
        "capabilities": ["embeddings", "text_classification"],
        "deployment_mode": "encrypted", "strategy_kind": "fixed_bert_encoder",
        "num_hidden_layers": 48, "num_attention_heads": 40, "hidden_size": 2816,
        "intermediate_size": 10240, "vocab_size": 21248, "edge_attention_heads": 20,
        "edge_min_free_gpu_mem_mb": 4096, "cloud_min_free_gpu_mem_mb": 12288,
    },
    "qwen2.5-7b-instruct": {
        "architecture": "qwen2", "num_hidden_layers": 28,
        "num_attention_heads": 28, "num_key_value_heads": 4,
        "hidden_size": 3836, "head_dim": 128, "intermediate_size": 18944,
        "vocab_size": 152064, "deployment_mode": "encrypted",
        "strategy_kind": "fixed_layer_wise",
        # Expanded FP16 weights with FP32 projections, activations and KV on CUDA.
        "edge_min_free_gpu_mem_mb": 8192, "cloud_min_free_gpu_mem_mb": 24576,
    },
    "llama-3.2-1b-instruct": {
        "architecture": "llama", "num_hidden_layers": 16,
        "num_attention_heads": 32, "num_key_value_heads": 8,
        "hidden_size": 2304, "head_dim": 64, "intermediate_size": 8192,
        "vocab_size": 128256, "deployment_mode": "encrypted",
        "edge_min_free_gpu_mem_mb": 10240, "cloud_min_free_gpu_mem_mb": 10240,
    },
    "meta-llama-3.1-8b-instruct": {
        "architecture": "llama",
        "num_hidden_layers": 32,
        "num_attention_heads": 32,
        "num_key_value_heads": 8,
        "hidden_size": 4096,
        "intermediate_size": 14336,
        "vocab_size": 128256,
        "edge_min_free_gpu_mem_mb": 16384,
        "cloud_min_free_gpu_mem_mb": 20480,
    },
    "deepseek-r1-distill-llama-8b": {
        "architecture": "llama",
        "num_hidden_layers": 32,
        "num_attention_heads": 32,
        "num_key_value_heads": 8,
        "hidden_size": 4096,
        "intermediate_size": 14336,
        "vocab_size": 128256,
        # BF16 weights are about 15 GiB. Reserve capacity for runtime/cache
        # overhead; these startup bounds are not a long-context memory guarantee.
        "edge_min_free_gpu_mem_mb": 16384,
        "cloud_min_free_gpu_mem_mb": 20480,
    },
    "llama-3.2-3b": {
        "architecture": "llama",
        "num_hidden_layers": 28,
        "num_attention_heads": 24,
        "hidden_size": 3072,
        "intermediate_size": 8192,
        "vocab_size": 128256,
        "edge_min_free_gpu_mem_mb": 12288,
        "cloud_min_free_gpu_mem_mb": 12288,
    },
    "llama-3.2-3b-instruct": {
        "architecture": "llama",
        "num_hidden_layers": 28,
        "num_attention_heads": 24,
        "hidden_size": 3312,
        "head_dim": 128,
        "num_key_value_heads": 8,
        "deployment_mode": "encrypted",
        "intermediate_size": 8192,
        "vocab_size": 128256,
        "edge_min_free_gpu_mem_mb": 20480,
        "cloud_min_free_gpu_mem_mb": 20480,
    },
    "bert-base-uncased": {
        "architecture": "bert",
        "capability": "embeddings",
        "capabilities": ["embeddings", "text_classification"],
        "deployment_mode": "encrypted",
        "strategy_kind": "fixed_bert_encoder",
        "num_hidden_layers": 12,
        "num_attention_heads": 12,
        "hidden_size": 768,
        "intermediate_size": 3072,
        "vocab_size": 30522,
        "edge_min_free_gpu_mem_mb": 1024,
        "cloud_min_free_gpu_mem_mb": 1024,
    },
}


MODEL_CANONICAL_NAMES = {
    "deepseek-coder-33b-base": "DeepSeek-Coder-33B-base",
    "erlangshen-megatronbert-3.9b-chinese": "Erlangshen-MegatronBert-3.9B-Chinese",
    "qwen2.5-7b-instruct": "Qwen2.5-7B-Instruct",
    "llama-3.2-1b-instruct": "Llama-3.2-1B-Instruct",
    "meta-llama-3.1-8b-instruct": "Meta-Llama-3.1-8B-Instruct",
    "deepseek-r1-distill-llama-8b": "DeepSeek-R1-Distill-Llama-8B",
    "llama-3.2-3b": "Llama-3.2-3b",
    "llama-3.2-3b-instruct": "Llama-3.2-3B-Instruct",
    "bert-base-uncased": "BERT-Base-Uncased",
}

MODEL_RUNTIME_NAMES = {
    "deepseek-coder-33b-base": "deepseek-coder-33b-base",
    "erlangshen-megatronbert-3.9b-chinese": "Erlangshen-MegatronBert-3.9B-Chinese",
    "qwen2.5-7b-instruct": "Qwen2.5-7B-Instruct",
    "llama-3.2-1b-instruct": "Llama-3.2-1B-Instruct",
    "meta-llama-3.1-8b-instruct": "Meta-Llama-3.1-8B-Instruct",
    "deepseek-r1-distill-llama-8b": "DeepSeek-R1-Distill-Llama-8B",
    "llama-3.2-3b": "Llama-3.2-3B",
    "llama-3.2-3b-instruct": "Llama-3.2-3B-Instruct",
    "bert-base-uncased": "BERT-Base-Uncased",
}


def is_model_disabled(model_type: str) -> bool:
    key = (model_type or "").strip().lower()
    if key == "deepseek-coder-33b-base" and key not in fixed_generation_strategy_files():
        return True
    if key == "erlangshen-megatronbert-3.9b-chinese" and not settings.ERLANGSHEN_ENCODER_ENABLED:
        return True
    return key in settings.DISABLED_MODEL_TYPES


def list_model_catalog() -> list[dict]:
    """Return the public model capabilities supported by the scheduler."""
    catalog: list[dict] = []
    for key, spec in MODEL_REGISTRY.items():
        if is_model_disabled(key):
            continue
        capability = spec.get("capability", "generation")
        catalog.append({
            "model_type": MODEL_CANONICAL_NAMES.get(key, key),
            "runtime_model_type": MODEL_RUNTIME_NAMES.get(key, key),
            "architecture": spec["architecture"],
            "capability": capability,
            "capabilities": list(spec.get("capabilities", [capability])),
            "deployment_mode": spec.get("deployment_mode", "standard"),
            "strategy_kind": runtime_strategy_kind(key),
        })
    return catalog


def uses_fixed_runtime_strategy(model_type_key: str) -> bool:
    return runtime_strategy_kind(model_type_key) != "algorithm"


def fixed_generation_strategy_files() -> dict[str, Path]:
    """Validate configured overrides without changing the model catalog defaults."""
    raw = json.loads(settings.FIXED_GENERATION_STRATEGY_FILES or "{}")
    if not isinstance(raw, dict):
        raise ValueError("FIXED_GENERATION_STRATEGY_FILES must be a JSON object")
    result: dict[str, Path] = {}
    for model_name, value in raw.items():
        key = resolve_model_type_key(model_name)
        if key is None:
            raise ValueError(f"Unknown fixed-strategy model: {model_name!r}")
        spec = MODEL_REGISTRY[key]
        if spec.get("capability", "generation") != "generation":
            raise ValueError("Fixed generation files cannot override the BERT encoder protocol")
        if key in result:
            raise ValueError(f"Duplicate fixed-strategy model: {model_name!r}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Fixed generation strategy paths must be nonempty strings")
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("Fixed generation strategy paths must be absolute")
        result[key] = path
    return result


DYNAMIC_MODELS = {
    "llama-3.2-1b-instruct", "llama-3.2-3b-instruct",
    "qwen2.5-7b-instruct", "erlangshen-megatronbert-3.9b-chinese",
}


def strategy_mode(model_type_key: str) -> str:
    """Only explicit overrides change the legacy routes."""
    raw = json.loads(settings.SPLIT_STRATEGY_MODES)
    if not isinstance(raw, dict):
        raise ValueError("SPLIT_STRATEGY_MODES must be a JSON object")
    modes = {}
    for name, mode in raw.items():
        key = resolve_model_type_key(name)
        if (key is None or key in modes or mode not in ("fixed", "dynamic", "dynamic_with_fallback")
                or (mode != "fixed" and key not in DYNAMIC_MODELS)):
            raise ValueError(f"Unsupported or duplicate split policy route: {name}={mode}")
        modes[key] = mode
    return modes.get(model_type_key, "legacy")


def runtime_strategy_kind(model_type_key: str) -> str:
    mode = strategy_mode(model_type_key)
    if mode in ("dynamic", "dynamic_with_fallback"):
        return "algorithm"
    if mode == "fixed" and MODEL_REGISTRY[model_type_key].get("strategy_kind") != "fixed_bert_encoder":
        return "fixed_layer_wise"
    configured = fixed_generation_strategy_files()
    if model_type_key in configured:
        return "fixed_layer_wise"
    return MODEL_REGISTRY[model_type_key].get("strategy_kind", "algorithm")


def build_fixed_runtime_decision(model_type: str, model_type_key: str) -> dict:
    """Build the deterministic runtime contract for non-generative BERT."""
    spec = MODEL_REGISTRY[model_type_key]
    if spec.get("strategy_kind") != "fixed_bert_encoder":
        raise ValueError(f"模型不使用固定 runtime 策略: {model_type}")
    heads = spec["num_attention_heads"]
    edge_heads = spec.get("edge_attention_heads", 0)
    return {
        "model_type": model_type,
        "strategy_kind": "fixed_bert_encoder",
        "capability": "embeddings",
        "deployment_mode": spec.get("deployment_mode", "encrypted"),
        "layer_partitions": [
            {
                "layer_id": layer_id,
                "head_assignments": [0] * edge_heads + [1] * (heads - edge_heads),
                "ffn_assignment": 1,
                "edge_head_count": edge_heads,
                "cloud_head_count": heads - edge_heads,
            }
            for layer_id in range(spec["num_hidden_layers"])
        ],
    }


def resolve_model_type_key(model_type: str) -> str | None:
    normalized = (model_type or "").strip().lower()
    return normalized if normalized in MODEL_REGISTRY else None


def canonicalize_model_type(model_type: str) -> str:
    model_type_key = resolve_model_type_key(model_type)
    if model_type_key is None:
        return (model_type or "").strip()
    return MODEL_CANONICAL_NAMES.get(model_type_key, model_type_key)


def runtime_model_type(model_type: str) -> str:
    model_type_key = resolve_model_type_key(model_type)
    if model_type_key is None:
        return (model_type or "").strip()
    return MODEL_RUNTIME_NAMES.get(model_type_key, model_type_key)
