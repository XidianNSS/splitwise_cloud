"""Prometheus 指标查询与缓存服务。"""
import asyncio
import logging
import time
from dataclasses import dataclass
from math import isfinite
from typing import Optional

import httpx

from app.core.config import settings

logger = logging.getLogger("PrometheusMetrics")
GPU_RELEASE_SETTLE_SECONDS = 45.0


@dataclass(frozen=True)
class RuntimeMemoryRelease:
    released_at: float
    deadline: float


_memory_releases: dict[str, RuntimeMemoryRelease] = {}


class PrometheusMetricsCache:
    """缓存按 (accelerator_type, IP) 的 Prometheus 指标结果。"""

    def __init__(self, ttl_seconds: float = 15.0):
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[dict, float]] = {}

    def get(self, key: str) -> Optional[dict]:
        entry = self._cache.get(key)
        if not entry:
            return None
        metrics, ts = entry
        if time.monotonic() - ts > self.ttl_seconds:
            self._cache.pop(key, None)
            return None
        return metrics

    def set(self, key: str, metrics: dict) -> None:
        self._cache[key] = (metrics, time.monotonic())

    def clear(self) -> None:
        self._cache.clear()

    def discard(self, key: str) -> None:
        self._cache.pop(key, None)

# 聚合查询：返回给调度算法的整机视图
PROMETHEUS_QUERY_TEMPLATES = {
    "nvidia": {
        "cpu": '100 - (avg(rate(node_cpu_seconds_total{{instance=~"{ip_regex}",mode="idle"}}[1m])) * 100)',
        "mem": '100 * (1 - node_memory_MemAvailable_bytes{{instance=~"{ip_regex}"}} / node_memory_MemTotal_bytes{{instance=~"{ip_regex}"}})',
        "gpu_util": 'avg(max_over_time(DCGM_FI_DEV_GPU_UTIL{{instance=~"{ip_regex}"}}[2m]))',
        "gpu_used": 'sum(DCGM_FI_DEV_FB_USED{{instance=~"{ip_regex}"}})',
        "gpu_free": 'sum(DCGM_FI_DEV_FB_FREE{{instance=~"{ip_regex}"}})',
    },
    "ascend": {
        "cpu": '100 - (avg(rate(node_cpu_seconds_total{{instance=~"{ip_regex}",mode="idle"}}[1m])) * 100)',
        "mem": '100 * (1 - node_memory_MemAvailable_bytes{{instance=~"{ip_regex}"}} / node_memory_MemTotal_bytes{{instance=~"{ip_regex}"}})',
        "gpu_util": 'avg(ascend_npu_aicore_usage_ratio{{instance=~"{ip_regex}"}}) * 100',
        "gpu_used": 'sum(ascend_npu_hbm_used_megabytes{{instance=~"{ip_regex}"}})',
        "gpu_free": 'sum(ascend_npu_hbm_capacity_megabytes{{instance=~"{ip_regex}"}}) - sum(ascend_npu_hbm_used_megabytes{{instance=~"{ip_regex}"}})',
    },
}

# 分片查询：每张加速卡一行，给前端展示
PER_CHIP_QUERY_TEMPLATES = {
    "nvidia": {
        "util": 'max_over_time(DCGM_FI_DEV_GPU_UTIL{{instance=~"{ip_regex}"}}[2m])',
        "used_mb": 'DCGM_FI_DEV_FB_USED{{instance=~"{ip_regex}"}}',
        "total_mb": 'DCGM_FI_DEV_FB_USED{{instance=~"{ip_regex}"}} + DCGM_FI_DEV_FB_FREE{{instance=~"{ip_regex}"}}',
    },
    "ascend": {
        "util": 'ascend_npu_aicore_usage_ratio{{instance=~"{ip_regex}"}} * 100',
        "used_mb": 'ascend_npu_hbm_used_megabytes{{instance=~"{ip_regex}"}}',
        "total_mb": 'ascend_npu_hbm_capacity_megabytes{{instance=~"{ip_regex}"}}',
    },
}

MEMORY_SAMPLE_QUERIES = {
    "nvidia": ("DCGM_FI_DEV_FB_USED", "DCGM_FI_DEV_FB_FREE"),
    "ascend": ("ascend_npu_hbm_used_megabytes", "ascend_npu_hbm_capacity_megabytes"),
}

CHIP_ID_LABEL = {
    "nvidia": "gpu",
    "ascend": "npu_id",
}

prometheus_metrics_cache = PrometheusMetricsCache(ttl_seconds=settings.PROMETHEUS_CACHE_SECONDS)

def resolve_accelerator_type(ip: str) -> str:
    """按 IP 白名单决定走 ascend 模板还是 nvidia 模板。"""
    return "ascend" if ip in settings.ASCEND_IPS else "nvidia"


def _metrics_cache_key(ip: str) -> str:
    return f"{resolve_accelerator_type(ip)}:{ip}"


def record_runtime_memory_release(ips: list[str]) -> None:
    """Drop snapshots for devices whose runtimes have confirmed unloading."""
    now = time.monotonic()
    for ip in list(_memory_releases):
        if _memory_releases[ip].deadline <= now:
            del _memory_releases[ip]
    release = RuntimeMemoryRelease(time.time(), now + GPU_RELEASE_SETTLE_SECONDS)
    for ip in ips:
        _memory_releases[ip] = release
        prometheus_metrics_cache.discard(_metrics_cache_key(ip))


def get_recent_runtime_memory_release(ip: str) -> RuntimeMemoryRelease | None:
    release = _memory_releases.get(ip)
    return release if release and time.monotonic() < release.deadline else None


def _apply_best_available_chip_view(metrics: dict) -> dict:
    """
    调度算法请求体保持原格式，但多卡机器的顶层显存字段使用“最大可用单卡”视图。

    这样策略模块不会把多卡 HBM 聚合值误认为单个 runtime 可用显存；完整分卡数据仍保留在
    chips 中，便于排查和后续做精确 slot/NPU 绑定。
    """
    chips = metrics.get("chips") or []
    candidates = []
    for chip in chips:
        total_mb = float(chip.get("total_mb", 0.0) or 0.0)
        used_mb = float(chip.get("used_mb", 0.0) or 0.0)
        if total_mb <= 0:
            continue
        candidates.append((max(total_mb - used_mb, 0.0), total_mb, used_mb, chip))

    if not candidates:
        return metrics

    _free_mb, total_mb, used_mb, best_chip = max(candidates, key=lambda item: item[0])
    metrics["gpu_mem_used_mb"] = round(used_mb, 2)
    metrics["gpu_mem_total_mb"] = round(total_mb, 2)
    if "gpu_memory_sample_at" in best_chip:
        metrics["gpu_memory_sample_at"] = best_chip["gpu_memory_sample_at"]
    if "util" in best_chip:
        metrics["gpu_util_percent"] = round(float(best_chip.get("util") or 0.0), 2)
    return metrics


async def fetch_admission_memory_samples(ip: str) -> list[dict]:
    """Read both values and their original scrape times in one Prometheus query."""
    accelerator = resolve_accelerator_type(ip)
    used_metric, capacity_metric = MEMORY_SAMPLE_QUERIES[accelerator]
    query = f'{{__name__=~"{used_metric}|{capacity_metric}",instance=~"^{ip}:.*"}}[45s]'
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(
                f"{settings.PROMETHEUS_URL}/api/v1/query",
                params={"query": query},
                timeout=settings.PROMETHEUS_QUERY_TIMEOUT,
            )
            response.raise_for_status()
            series = response.json()["data"]["result"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Prometheus 准入显存查询失败: ip=%s error=%s", ip, exc)
        return []

    samples: dict[tuple, dict] = {}
    for row in series:
        try:
            labels = row["metric"]
            if CHIP_ID_LABEL[accelerator] not in labels:
                continue
            series_key = tuple(sorted((key, value) for key, value in labels.items() if key != "__name__"))
            stamp, value = map(float, row["values"][-1])
            samples.setdefault(series_key, {})[labels["__name__"]] = (stamp, value)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue

    chips = []
    for labels, observed in samples.items():
        if used_metric not in observed or capacity_metric not in observed:
            continue
        used_at, used = observed[used_metric]
        capacity_at, capacity = observed[capacity_metric]
        total = used + capacity if accelerator == "nvidia" else capacity
        if (
            used_at != capacity_at or not isfinite(used_at) or used_at <= 0
            or not isfinite(used) or not isfinite(total) or not (0 <= used <= total and total > 1)
        ):
            continue
        chip_labels = dict(labels)
        chips.append({
            **{key: chip_labels[key] for key in ("pcie_bus", "product_name") if key in chip_labels},
            "chip_id": chip_labels[CHIP_ID_LABEL[accelerator]],
            "used_mb": used,
            "total_mb": total,
            "gpu_memory_sample_at": used_at,
        })
    return sorted(chips, key=lambda chip: chip["chip_id"])


async def query_prom(client: httpx.AsyncClient, query: str) -> float:
    try:
        response = await client.get(
            f"{settings.PROMETHEUS_URL}/api/v1/query",
            params={"query": query},
            timeout=settings.PROMETHEUS_QUERY_TIMEOUT,
        )
        data = response.json()
        result = data.get("data", {}).get("result", [])
        if result:
            return float(result[0].get("value", [0, "0"])[1])
        logger.warning("Prometheus 查询结果为空，已回退为 0.0: %s", query)
    except Exception as exc:
        logger.warning("Prometheus 查询失败，已回退为 0.0: %s, error=%s", query, exc)
    return 0.0

async def query_prom_series(client: httpx.AsyncClient, query: str) -> list[dict]:
    """返回 [{labels, value}, ...]，用于分片展示。"""
    try:
        response = await client.get(
            f"{settings.PROMETHEUS_URL}/api/v1/query",
            params={"query": query},
            timeout=settings.PROMETHEUS_QUERY_TIMEOUT,
        )
        results = response.json().get("data", {}).get("result", [])
        return [
            {"labels": r.get("metric", {}), "value": float(r.get("value", [0, "0"])[1])}
            for r in results
        ]
    except Exception as exc:
        logger.warning("Prometheus 分片查询失败: %s, error=%s", query, exc)
        return []


async def fetch_metrics_from_prometheus(ip: str) -> dict:
    accelerator_type = resolve_accelerator_type(ip)
    ip_regex = f"^{ip}:.*"
    agg_templates = PROMETHEUS_QUERY_TEMPLATES[accelerator_type]
    agg_queries = {name: tpl.format(ip_regex=ip_regex) for name, tpl in agg_templates.items()}
    chip_templates = PER_CHIP_QUERY_TEMPLATES.get(accelerator_type, {})
    chip_queries = {name: tpl.format(ip_regex=ip_regex) for name, tpl in chip_templates.items()}

    async with httpx.AsyncClient(trust_env=False) as client:
        agg_results = await asyncio.gather(*(query_prom(client, q) for q in agg_queries.values()))
        chip_series_results = await asyncio.gather(
            *(query_prom_series(client, q) for q in chip_queries.values())
        )

    agg_values = dict(zip(agg_queries.keys(), agg_results))
    cpu = agg_values.get("cpu", 0.0)
    mem = agg_values.get("mem", 0.0)
    gpu_util = agg_values.get("gpu_util", 0.0)
    gpu_used = agg_values.get("gpu_used", 0.0)
    gpu_free = agg_values.get("gpu_free", 0.0)
    gpu_total = gpu_used + gpu_free

    chips: dict[str, dict] = {}
    chip_id_label = CHIP_ID_LABEL.get(accelerator_type)
    if chip_id_label and chip_series_results:
        for metric_name, series_list in zip(chip_queries.keys(), chip_series_results):
            for s in series_list:
                cid = s["labels"].get(chip_id_label)
                if cid is None:
                    continue
                entry = chips.setdefault(cid, {"chip_id": cid})
                for label_key in ("pcie_bus", "product_name"):
                    if label_key in s["labels"]:
                        entry.setdefault(label_key, s["labels"][label_key])
                entry[metric_name] = round(s["value"], 2)

    metrics = {
        "cpu_percent": round(cpu, 2),
        "memory_percent": round(mem, 2),
        "gpu_util_percent": round(gpu_util, 2),
        "gpu_mem_used_mb": round(gpu_used, 2),
        "gpu_mem_total_mb": round(gpu_total, 2) if gpu_total > 0 else 1.0,
        "accelerator_type": accelerator_type,
        "chips": sorted(chips.values(), key=lambda c: c["chip_id"]),
    }
    return _apply_best_available_chip_view(metrics)


async def get_prometheus_metrics(
    ip: str, *, force_refresh: bool = False, gpu_sample_after: float = 0.0,
) -> dict:
    cache_key = _metrics_cache_key(ip)
    release = _memory_releases.get(ip)
    if not force_refresh:
        cached = prometheus_metrics_cache.get(cache_key)
        if cached is not None:
            logger.debug("Prometheus 指标命中缓存: key=%s", cache_key)
            return cached

    if force_refresh:
        metrics, chips = await asyncio.gather(fetch_metrics_from_prometheus(ip), fetch_admission_memory_samples(ip))
        chips = [chip for chip in chips if chip["gpu_memory_sample_at"] > gpu_sample_after]
        gpu_id = settings.ADMISSION_GPU_ID
        if ip == settings.CLOUD_RUNTIME_REAL_HOST and settings.ADMISSION_CLOUD_GPU_ID:
            gpu_id = settings.ADMISSION_CLOUD_GPU_ID
        if gpu_id:
            chips = [chip for chip in chips if str(chip["chip_id"]) == gpu_id]
        utilization = {chip["chip_id"]: chip["util"] for chip in metrics["chips"] if "util" in chip}
        for chip in chips:
            if chip["chip_id"] in utilization:
                chip["util"] = utilization[chip["chip_id"]]
        metrics.update(chips=chips, gpu_memory_sample_at=0.0)
        if gpu_id and len(chips) != 1:
            metrics.update(gpu_mem_total_mb=0.0, gpu_mem_used_mb=0.0, chips=[])
        _apply_best_available_chip_view(metrics)
        for chip in chips:
            chip.pop("gpu_memory_sample_at")
        return metrics

    metrics = await fetch_metrics_from_prometheus(ip)
    if _memory_releases.get(ip) is release:
        prometheus_metrics_cache.set(cache_key, metrics)
    return metrics
