import hashlib
import json
import logging
from time import perf_counter

import httpx

from app.core.config import settings
from app.services.model_registry import (
    MODEL_REGISTRY,
    build_fixed_runtime_decision,
    fixed_generation_strategy_files,
    DYNAMIC_MODELS, strategy_mode,
    resolve_model_type_key,
)

logger = logging.getLogger("AlgorithmDispatcher")

POLICY_MODEL_IDENTIFIERS = {
    "llama-3.2-1b-instruct": "meta-llama/Llama-3.2-1B-Instruct",
    "qwen2.5-7b-instruct": "Qwen/Qwen2.5-7B-Instruct",
    "erlangshen-megatronbert-3.9b-chinese": "IDEA-CCNL/Erlangshen-MegatronBert-3.9B-Chinese",
    "llama-3.2-3b": "meta-llama/Llama-3.2-3B",
    "llama-3.2-3b-instruct": "meta-llama/Llama-3.2-3B-Instruct",
}

DEFAULT_PROMPT_LEN = settings.POLICY_PROMPT_LEN


def _require_policy_integer(value: object, field_name: str) -> int:
    # JSON booleans are Python int subclasses; do not accept them as assignments.
    if type(value) is not int:
        raise ValueError(f"算法模块的 {field_name} 必须为 JSON 整数")
    return value


def normalize_device_runtime_label(metrics: dict) -> str:
    total_mb = float(metrics.get("gpu_mem_total_mb", 0.0) or 0.0)
    if total_mb <= 1.0:
        return "cpu"

    if metrics.get("accelerator_type") == "ascend":
        return "npu:0"

    return "cuda:0"


def build_algorithm_request_payload(
    *,
    model_type: str,
    model_type_key: str,
    edge_metrics: dict,
    cloud_metrics: dict,
    network_metrics: dict,
    edge_storage_limit_gb: float,
    task_id: str | None = None,
    prompt_len: int | None = None,
) -> dict:
    model_spec = MODEL_REGISTRY[model_type_key]
    length = DEFAULT_PROMPT_LEN if prompt_len is None else prompt_len
    if type(length) is not int or length <= 0:
        raise ValueError("prompt_len must be a positive integer")
    dimensions = {k: model_spec[k] for k in ("num_hidden_layers", "num_attention_heads")}
    if model_type_key in DYNAMIC_MODELS:
        dimensions["num_key_value_heads"] = model_spec.get("num_key_value_heads", dimensions["num_attention_heads"])
    return {
        "model_type": POLICY_MODEL_IDENTIFIERS.get(model_type_key, model_type),
        "prompt_len": length,
        **({"task_id": task_id, "prompt_source": "provided" if prompt_len else "estimated"} if task_id else {}),
        "env": {
            "edge": {
                "device": normalize_device_runtime_label(edge_metrics),
                "model_spec": dimensions.copy(),
                "metrics": edge_metrics,
                "storage_limit_gb": round(edge_storage_limit_gb, 2),
            },
            "cloud": {
                "device": normalize_device_runtime_label(cloud_metrics),
                "model_spec": dimensions.copy(),
                "metrics": cloud_metrics,
            },
            "network": network_metrics,
        },
    }


def normalize_algorithm_decision(model_type: str, payload: dict, *, dynamic: bool = False) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Expected a policy response object")
    status = str(payload.get("status", "")).strip().lower()
    if status and status != "ok":
        raise ValueError(f"算法模块返回异常状态: {status}")

    raw_layers = payload.get("layer_partitions")
    if not isinstance(raw_layers, list) or not raw_layers:
        raise ValueError("算法模块未返回有效的 layer_partitions")

    model_key = resolve_model_type_key(model_type)
    spec = MODEL_REGISTRY.get(model_key, {})
    response_model = str(payload.get("model_type") or model_type)
    # The deployed policy API returns the official HF repository identifier.
    # Only known aliases are accepted; base and instruct remain distinct models.
    response_model = {value.lower(): key for key, value in POLICY_MODEL_IDENTIFIERS.items()}.get(
        response_model.strip().lower(), response_model
    )
    if model_key and resolve_model_type_key(response_model) != model_key:
        raise ValueError("算法模块返回的 model_type 与请求不一致")
    normalized_layers = []
    adjustments = []
    for raw_layer in raw_layers:
        if not isinstance(raw_layer, dict):
            raise ValueError("算法模块返回的 layer_partitions 格式非法")

        raw_heads = raw_layer.get("head_assignments")
        if not isinstance(raw_heads, list):
            raise ValueError("算法模块的 head_assignments 必须为数组")
        head_assignments = [
            _require_policy_integer(assignment, "head_assignments")
            for assignment in raw_heads
        ]
        if any(value not in (0, 1) for value in head_assignments):
            raise ValueError("算法模块的 head_assignments 只允许 0/1")
        if spec and len(head_assignments) != spec["num_attention_heads"]:
            raise ValueError("算法模块返回的 attention head 数与模型规格不一致")
        layer_id = _require_policy_integer(raw_layer.get("layer_id"), "layer_id")
        ffn_assignment = _require_policy_integer(raw_layer.get("ffn_assignment"), "ffn_assignment")
        if dynamic:
            if ffn_assignment not in (0, 1):
                raise ValueError("Dynamic FFN assignment must be binary")
            if model_key == "erlangshen-megatronbert-3.9b-chinese":
                n = head_assignments.count(0)
                if not 4 <= n <= 22 or head_assignments != [0]*n + [1]*(40-n):
                    raise ValueError("Invalid Erlangshen attention prefix")
            else:
                group = spec["num_attention_heads"] // spec["num_key_value_heads"]
                if set(head_assignments) != {0, 1} or any(
                    len(set(head_assignments[i:i+group])) != 1 for i in range(0, len(head_assignments), group)
                ):
                    raise ValueError("Dynamic strategy must preserve complete GQA groups on both peers")
        elif spec.get("strategy_kind") == "fixed_layer_wise":
            if model_key == "deepseek-coder-33b-base" and head_assignments != [0] * 7 + [1] * 49:
                raise ValueError("DeepSeek Coder OSNIP requires the fixed 7/49 head layout")
            group_size = spec["num_attention_heads"] // spec["num_key_value_heads"]
            if set(head_assignments) != {0, 1} or any(
                len(set(head_assignments[start:start + group_size])) != 1
                for start in range(0, len(head_assignments), group_size)
            ):
                raise ValueError("固定切分必须把完整 GQA 组分配到边端和云端")
            if ffn_assignment != 1:
                raise ValueError("固定切分必须把 FFN 分配到云端")
        if ffn_assignment == 2:
            ffn_assignment = 1
            adjustments.append({
                "layer_id": layer_id, "field": "ffn_assignment",
                "requested": 2, "applied": 1,
                "reason": "runtime supports whole FFNs only; execute this FFN on Cloud",
            })
        if ffn_assignment not in (0, 1):
            raise ValueError("runtime 不支持算法模块返回的 FFN 分配；只允许 0/1")
        edge_head_count = sum(1 for assignment in head_assignments if assignment == 0)
        cloud_head_count = sum(1 for assignment in head_assignments if assignment == 1)

        for field_name, expected in (("edge_heads", edge_head_count), ("cloud_heads", cloud_head_count)):
            if field_name in raw_layer:
                provided = _require_policy_integer(raw_layer[field_name], field_name)
                if provided != expected:
                    raise ValueError(f"算法模块的 {field_name} 与 head_assignments 不一致")

        normalized_layers.append(
            {
                "layer_id": layer_id,
                "head_assignments": head_assignments,
                "ffn_assignment": ffn_assignment,
                "edge_head_count": edge_head_count,
                "cloud_head_count": cloud_head_count,
            }
        )

    if spec and [layer["layer_id"] for layer in normalized_layers] != list(range(spec["num_hidden_layers"])):
        raise ValueError("算法模块返回的 layer_id 必须覆盖模型全部层且从 0 连续递增")
    decision = {
        "model_type": model_type,
        "layer_partitions": normalized_layers,
    }
    if dynamic:
        meta = payload.get("decision", {})
        if not isinstance(meta, dict):
            raise ValueError("Invalid decision metadata")
        layout = [{k: row[k] for k in ("layer_id", "head_assignments", "ffn_assignment")}
                  for row in normalized_layers]
        digest = hashlib.sha256(json.dumps(layout, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if meta.get("partition_sha256", digest) != digest:
            raise ValueError("Policy partition digest does not match the returned layers")
        decision.update(partition_sha256=digest, strategy_kind="algorithm", strategy_source="dynamic_policy",
                        capability=spec.get("capability", "generation"),
                        deployment_mode=spec.get("deployment_mode", "standard"))
        for field in ("candidate_id", "candidate_catalog_version"):
            if isinstance(meta.get(field), str):
                decision[field] = meta[field]
    if adjustments:
        decision["runtime_adjustments"] = adjustments
        logger.warning("策略经过 runtime 兼容调整: model=%s adjustments=%s", model_type, adjustments)
    return decision


def derive_edge_storage_limit_gb_from_metrics(edge_metrics: dict) -> float:
    """
    当前将 storage_limit_gb 解释为“边端可用显存预算(GB)”。
    直接由已有 GPU 指标推导：
    available_vram_gb = (gpu_mem_total_mb - gpu_mem_used_mb) / 1024
    若 GPU 指标异常，则回退为 16GB。
    """
    gpu_total_mb = float(edge_metrics.get("gpu_mem_total_mb", 0.0) or 0.0)
    gpu_used_mb = float(edge_metrics.get("gpu_mem_used_mb", 0.0) or 0.0)
    gpu_available_mb = gpu_total_mb - gpu_used_mb

    if gpu_total_mb <= 1.0 or gpu_available_mb <= 0:
        logger.warning("边端可用显存预算推导失败，已回退为默认 16GB: metrics=%s", edge_metrics)
        return 16.0

    return round(gpu_available_mb / 1024.0, 2)


async def request_algorithm_decision(task_id: str, model_type: str, raw_input_json: dict) -> dict:
    logger.info(
        "发送策略计算请求: task_id=%s, payload=%s",
        task_id,
        json.dumps(raw_input_json, ensure_ascii=False),
    )

    start = perf_counter()
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.post(
            settings.ALGORITHM_API_URL,
            json=raw_input_json,
            timeout=settings.ALGORITHM_API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()

    mode = strategy_mode(resolve_model_type_key(model_type))
    dynamic = mode in ("dynamic", "dynamic_with_fallback")
    payload = response.json()
    if dynamic and (not isinstance(payload, dict) or payload.get("task_id") != task_id
                    or not payload.get("model_type") or payload.get("status") != "ok"):
        raise ValueError("Invalid dynamic policy response or mismatched task_id")
    decision_result = normalize_algorithm_decision(model_type, payload, dynamic=dynamic)
    if dynamic:
        decision_result["policy_latency_ms"] = round((perf_counter() - start) * 1000, 3)
    logger.info(
        "策略计算完成: task_id=%s, algorithm_result=%s",
        task_id,
        json.dumps(decision_result, ensure_ascii=False),
    )
    return decision_result


def fixed_decision(task_id: str, model_type: str, model_type_key: str) -> dict:
    spec = MODEL_REGISTRY[model_type_key]
    if spec.get("strategy_kind") == "fixed_bert_encoder":
        return build_fixed_runtime_decision(model_type, model_type_key)
    fixed_path = fixed_generation_strategy_files().get(model_type_key)
    if fixed_path is None:
        raise ValueError(f"模型缺少固定切分配置: {model_type}")
    payload = json.loads(fixed_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Fixed generation strategy must contain a JSON object")
    decision = normalize_algorithm_decision(model_type, payload)
    decision.update(strategy_kind="fixed_layer_wise", capability="generation",
                    deployment_mode=spec.get("deployment_mode", "standard"))
    logger.info("使用本地固定切分配置: task_id=%s model=%s", task_id, model_type)
    return decision


async def resolve_runtime_decision(
    task_id: str,
    model_type: str,
    model_type_key: str,
    raw_input_json: dict,
) -> dict:
    mode = strategy_mode(model_type_key)
    if mode == "fixed" or (mode == "legacy" and (
        model_type_key in fixed_generation_strategy_files()
        or MODEL_REGISTRY[model_type_key].get("strategy_kind", "").startswith("fixed_")
    )):
        return fixed_decision(task_id, model_type, model_type_key)
    if mode != "legacy":
        raw_input_json = {**raw_input_json, "task_id": task_id}
    try:
        if settings.NETWORK_ENABLE_IPERF3 and raw_input_json.get("env", {}).get("network", {}).get("estimated_bandwidth_mbps") is None:
            raise ValueError("双向带宽实测不可用，无法请求动态切分策略")
        return await request_algorithm_decision(task_id, model_type, raw_input_json)
    except (httpx.HTTPError, ValueError) as exc:
        if mode != "dynamic_with_fallback":
            raise
        # A resource rejection must not be bypassed with an unmeasured fixed split.
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
            raise
        logger.warning("Dynamic policy fallback task_id=%s reason=%s", task_id, type(exc).__name__)
        decision = fixed_decision(task_id, model_type, model_type_key)
        decision.update(strategy_source="fixed_fallback", fallback_reason=type(exc).__name__)
        return decision
