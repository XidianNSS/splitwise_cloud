"""Shared settings for the isolated dual-host monitoring release."""

import json
import os
import re
import subprocess
from ipaddress import IPv4Address
from pathlib import Path

ROOT = Path(__file__).resolve().parent
USER_UNITS = Path.home() / ".config/systemd/user"
DROP_IN = "wyy-monitor-20261223.conf"


def load_site(root=ROOT):
    site = json.loads((root / "site.json").read_text(encoding="utf-8"))
    if set(site) != {"cloud", "edge", "workstation"}:
        raise ValueError("Expected cloud, edge and workstation IPv4 addresses")
    for value in site.values():
        ip = IPv4Address(value)
        if (
            str(ip) != value
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_loopback
            or ip.is_reserved
            or not ip.is_private
        ):
            raise ValueError("Use private unicast VLAN addresses")
    if len(set(site.values())) != len(site):
        raise ValueError("Expected three distinct addresses")
    return site


def prepare_install():
    os.umask(0o077)
    if ROOT.parent.name != "releases" or not re.fullmatch(
        r"/[A-Za-z0-9_./-]+", str(ROOT)
    ):
        raise RuntimeError("Install from a dedicated releases/<name> directory")
    site = load_site()
    check_stopped()
    return site


def check_stopped():
    for name in ("prometheus", "gpu-metrics", "grafana", "grafana-access"):
        # New Grafana units can be absent before first install.
        result = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                f"dual-a100-{name}.service",
                "--property=ActiveState,LoadState",
            ],
            capture_output=True,
            text=True,
        )
        state = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        if (
            name.startswith("grafana")
            and state.get("LoadState") == "not-found"
            and state.get("ActiveState") == "inactive"
            and result.returncode in (0, 4)
        ):
            continue
        result.check_returncode()
        if state.get("LoadState") != "loaded" or state.get("ActiveState") != "inactive":
            raise RuntimeError(
                f"{name} must be installed and inactive before installation"
            )


def install_units(files):
    # Check all affected paths before writing any systemd configuration.
    for path, content in files.items():
        if path.is_symlink() or (path.exists() and path.read_text() != content):
            raise FileExistsError(f"Conflicting user unit or drop-in: {path}")
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("x") as stream:
                stream.write(content)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
