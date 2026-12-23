"""Offline checks for the dual-host Grafana release. No systemd or GPU needed."""

import asyncio
import hashlib
import json
import shutil
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

MONITOR = Path(__file__).resolve().parents[1] / "monitor"
sys.path.insert(0, str(MONITOR / "deployment"))
try:
    import access
    import configure
    import integrate
    import settings
finally:
    sys.path.pop(0)


class MonitorDeploymentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = self.base = Path(tmp.name)
        self.root = base / "releases/monitor-test"
        self.units = base / "test-units"
        self.root.mkdir(parents=True)
        self.site = {"cloud": "10.0.1.1", "edge": "10.0.1.2", "workstation": "10.0.1.3"}
        (self.root / "site.json").write_text(json.dumps(self.site))
        self.source = base / "splitwise_cloud/monitor/grafana/dashboards/ad9hqhg.json"
        self.source.parent.mkdir(parents=True)
        shutil.copyfile(MONITOR / "grafana/dashboards/ad9hqhg.json", self.source)
        binary = self.root / "dist/usr/share/grafana/bin/grafana"
        binary.parent.mkdir(parents=True)
        binary.touch()
        ctl = patch("settings.subprocess.run")
        self.ctl = ctl.start()
        self.addCleanup(ctl.stop)

    def configure(self):
        configure.configure(self.root, settings.load_site(self.root), self.units)

    def test_render_original_panels_and_preserve_secret(self):
        original = self.source.read_bytes()
        self.configure()
        secret = (self.root / "secret").read_bytes()
        self.configure()
        self.assertTrue(secret)
        self.assertEqual(secret, (self.root / "secret").read_bytes())
        self.assertEqual(self.source.read_bytes(), original)
        data = json.loads((self.root / "dashboards/hardware.json").read_bytes())
        self.assertEqual(data["uid"], "ad9hqhg")
        self.assertEqual(len(data["panels"]), 5)
        self.assertTrue(
            all(p["datasource"]["uid"] == "dual-prom" for p in data["panels"])
        )
        device = next(d for d in data["templating"]["list"] if d["name"] == "device")
        self.assertEqual(
            [o["value"] for o in device["options"]],
            [self.site["cloud"], self.site["edge"]],
        )
        self.assertFalse(device["skipUrlSync"])
        exprs = [t["expr"] for p in data["panels"] for t in p["targets"]]
        self.assertEqual(sum("${device}:(9100|19100)" in e for e in exprs), 2)
        ini = (self.root / "grafana.ini").read_text()
        self.assertIn("http_addr = 127.0.0.1", ini)
        self.assertIn("frame-ancestors 'self' http://10.0.1.1:18010", ini)
        ds = (self.root / "provisioning/datasources/prometheus.yml").read_text()
        self.assertIn("uid: dual-prom", ds)
        self.assertIn("http://127.0.0.1:19091", ds)

    def test_install_requires_inactive_services(self):
        stopped = subprocess.CompletedProcess(
            [], 0, "LoadState=loaded\nActiveState=inactive"
        )
        absent = subprocess.CompletedProcess(
            [], 4, "LoadState=not-found\nActiveState=inactive"
        )
        busy = subprocess.CompletedProcess(
            [], 0, "LoadState=loaded\nActiveState=active"
        )
        self.ctl.side_effect = [stopped, stopped, absent, absent]
        settings.check_stopped()
        self.ctl.side_effect = [stopped, busy]
        with self.assertRaisesRegex(RuntimeError, "gpu-metrics"):
            settings.check_stopped()
        self.ctl.side_effect = [absent]
        with self.assertRaises(subprocess.CalledProcessError):
            settings.check_stopped()

    def test_conflict_preserves_unrelated_service(self):
        self.units.mkdir()
        unit = self.units / "dual-a100-grafana-access.service"
        unit.write_text("other service")
        with self.assertRaises(FileExistsError):
            self.configure()
        self.assertEqual(unit.read_text(), "other service")
        self.assertEqual(list(self.units.iterdir()), [unit])
        self.ctl.assert_not_called()

    def test_reject_invalid_or_ambiguous_sites(self):
        for addr in ("0.0.0.0", "127.0.0.1", "10.0.1.1", "10.0.1.2\nextra", "8.8.8.8"):
            with self.subTest(addr=addr), self.assertRaises(ValueError):
                (self.root / "site.json").write_text(
                    json.dumps(dict(self.site, workstation=addr))
                )
                settings.load_site(self.root)

    def test_access_filter_before_connect(self):
        writer = Mock()
        writer.get_extra_info.return_value = (self.site["edge"], 1222)
        with patch("access.asyncio.open_connection", new_callable=AsyncMock) as connect:
            asyncio.run(access.accept(None, writer, self.site["workstation"]))
            connect.assert_not_awaited()
            writer.close.assert_called_once()

    def exporter(self):
        source = self.base / "bin/gpu-metrics.py"
        source.parent.mkdir()
        source.write_bytes(b"def collect():\n    lines = []\n    return (lines)\n")
        args = [
            str(self.base / "envs/monitor/bin/python"),
            str(source),
            "--bind",
            self.site["cloud"],
            "--port",
            "19400",
            "--gpu",
            "0",
        ]
        (self.base / "config").mkdir()
        (self.base / "config/services.json").write_text(
            json.dumps({"gpu-metrics": {"argv": args}})
        )
        return source

    def test_unrecognized_exporter_rejected(self):
        self.exporter()
        with self.assertRaisesRegex(ValueError, "digest"):
            integrate.exporter_command(self.root, self.site)
        self.assertFalse((self.root / "gpu-metrics-temperature.py").exists())

    def test_sample_gate_and_service_linkage(self):
        self.configure()
        source = self.exporter()
        original = source.read_bytes()
        with (
            patch.object(
                integrate, "SOURCE_SHA256", hashlib.sha256(original).hexdigest()
            ),
            patch("integrate.subprocess.check_output", return_value="") as sample,
        ):
            with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                integrate.integrate(self.root, self.site, self.units)
            self.assertFalse(list(self.units.rglob("*.conf")))
            sample.return_value = "\n".join(
                k + '{gpu="0"} 23' for k in integrate.METRICS
            )
            integrate.integrate(self.root, self.site, self.units)
            self.assertEqual(sample.call_args.args[0][-1], "--once")
        self.assertEqual(source.read_bytes(), original)
        copy = (self.root / "gpu-metrics-temperature.py").read_text()
        compile(copy, "temperature", "exec")
        self.assertIn("nvmlDeviceGetTemperature", copy)
        drops = {p.parent.name: p.read_text() for p in self.units.rglob("*.conf")}
        self.assertEqual(len(drops), 4)
        self.assertIn(
            "--bind 10.0.1.1 --port 19400 --gpu 0",
            drops["dual-a100-gpu-metrics.service.d"],
        )
        for name in ("grafana", "grafana-access"):
            self.assertIn(
                f"dual-a100-{name}.service", drops["dual-a100-prometheus.service.d"]
            )
            self.assertIn(
                "PartOf=dual-a100-prometheus.service",
                drops[f"dual-a100-{name}.service.d"],
            )
        for call in self.ctl.call_args_list:
            self.assertEqual(call.args[0], ["systemctl", "--user", "daemon-reload"])
