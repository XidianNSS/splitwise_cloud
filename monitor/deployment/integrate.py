"""Install GPU temperature reporting and couple Grafana to Prometheus."""

import hashlib
import json
import subprocess

from settings import DROP_IN, ROOT, USER_UNITS, install_units, prepare_install

SOURCE_SHA256 = "78c389f999647c1211140b298458cd0328bb16148aa08e0c9ba8443e0a0d48f0"
METRICS = (
    "DCGM_FI_DEV_GPU_TEMP",
    "DCGM_FI_DEV_GPU_UTIL",
    "DCGM_FI_DEV_FB_USED",
    "DCGM_FI_DEV_FB_FREE",
)
TEMPERATURE = """    try:
        from pynvml import nvmlDeviceGetTemperature, NVML_TEMPERATURE_GPU
        temperature = nvmlDeviceGetTemperature(handle, NVML_TEMPERATURE_GPU)
        lines.extend(("# HELP DCGM_FI_DEV_GPU_TEMP GPU temperature in degrees Celsius",
                      "# TYPE DCGM_FI_DEV_GPU_TEMP gauge",
                      f'DCGM_FI_DEV_GPU_TEMP{{gpu="{device}",source="nvidia-nvml"}} {int(temperature)}'))
    except NVMLError:
        pass
"""


def exporter_command(root, site):
    base = root.parents[1]
    spec = json.loads((base / "config/services.json").read_text())["gpu-metrics"]
    source = base / "bin/gpu-metrics.py"
    original = source.read_bytes()
    if hashlib.sha256(original).hexdigest() != SOURCE_SHA256:
        raise ValueError(
            "Review the original GPU exporter before changing its pinned digest"
        )
    python = str(base / "envs/monitor/bin/python")
    args = ["--bind", site["cloud"], "--port", "19400", "--gpu", "0"]
    if (
        spec.get("gpu") is not None
        or spec.get("env")
        or spec["argv"] != [python, str(source), *args]
    ):
        raise ValueError("Unexpected GPU service specification")
    original = original.decode("utf-8")
    marker = "    return ("
    if marker not in original:
        raise ValueError("Unexpected GPU exporter layout")
    out = root / "gpu-metrics-temperature.py"
    out.write_text(original.replace(marker, TEMPERATURE + marker, 1), encoding="utf-8")
    return [python, "-B", str(out), *args]


def integrate(root, site, user_units):
    for service in ("grafana", "grafana-access"):
        unit = f"dual-a100-{service}.service"
        if (root / "units" / unit).read_bytes() != (user_units / unit).read_bytes():
            raise ValueError("Run configure.py first and check installed units")
    argv = exporter_command(root, site)
    sample = subprocess.check_output([*argv, "--once"], text=True, timeout=30)
    if not all(
        any(line.startswith(name + "{") for line in sample.splitlines())
        for name in METRICS
    ):
        raise RuntimeError("Incomplete NVML sample; systemd configuration unchanged")

    def drop(service):
        return user_units / f"dual-a100-{service}.service.d" / DROP_IN

    coupled = "[Unit]\nPartOf=dual-a100-prometheus.service\n"
    install_units(
        {
            drop("gpu-metrics"): "[Service]\nExecStart=\nExecStart="
            + " ".join(argv)
            + "\n",
            drop(
                "prometheus"
            ): "[Unit]\nWants=dual-a100-grafana.service dual-a100-grafana-access.service\n",
            drop("grafana"): coupled,
            drop("grafana-access"): coupled,
        }
    )


if __name__ == "__main__":
    integrate(ROOT, prepare_install(), USER_UNITS)
