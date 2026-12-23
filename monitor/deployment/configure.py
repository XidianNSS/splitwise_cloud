"""Provision local Grafana and its restricted workstation proxy."""

import secrets

from dashboards import render
from settings import ROOT, USER_UNITS, install_units, prepare_install


def configure(root, site, user_units):
    home = root / "dist/usr/share/grafana"
    if not (home / "bin/grafana").is_file():
        raise FileNotFoundError("Unpack Grafana into dist/ first")
    for d in (
        "data",
        "logs",
        "plugins",
        "dashboards",
        "provisioning/dashboards",
        "provisioning/datasources",
        "provisioning/alerting",
        "provisioning/plugins",
        "units",
    ):
        (root / d).mkdir(exist_ok=True, parents=True)
    if not (root / "secret").exists():
        with (root / "secret").open("x") as f:
            f.write(secrets.token_hex(48))
    (root / "grafana.ini").write_text(f"""
[paths]
data = {root}/data
logs = {root}/logs
plugins = {root}/plugins
provisioning = {root}/provisioning
[server]
http_addr = 127.0.0.1
http_port = 13001
domain = {site["cloud"]}
root_url = http://{site["cloud"]}:3001/
enable_gzip = true
[security]
disable_initial_admin_creation = true
secret_key = $__file{{{root}/secret}}
allow_embedding = true
[server.custom_response_headers]
Content-Security-Policy = frame-ancestors 'self' http://{site["cloud"]}:18010
[auth]
disable_login_form = true
disable_signout_menu = true
[auth.basic]
enabled = false
[auth.anonymous]
enabled = true
org_role = Viewer
org_name = Main Org.
[users]
allow_sign_up = false
allow_org_create = false
default_theme = dark
default_language = zh-Hans
[analytics]
reporting_enabled = false
check_for_updates = false
check_for_plugin_updates = false
[plugins]
preinstall_disabled = true
[news]
news_feed_enabled = false
[snapshots]
external_enabled = false
[live]
max_connections = 0
[dashboards]
default_home_dashboard_path = {root}/dashboards/hardware.json
[log]
mode = console
level = warn
""")
    (root / "provisioning/datasources/prometheus.yml").write_text("""apiVersion: 1
datasources:
  - name: Dual Prometheus
    type: prometheus
    uid: dual-prom
    access: proxy
    url: http://127.0.0.1:19091
    isDefault: true
    editable: false
    jsonData:
      httpMethod: POST
      timeInterval: 15s
""")
    (root / "provisioning/dashboards/default.yml").write_text(f"""apiVersion: 1
providers:
  - name: dual
    orgId: 1
    type: file
    disableDeletion: false
    updateIntervalSeconds: 10
    allowUiUpdates: false
    options:
      path: {root}/dashboards
""")

    render(root, site)
    files = {}
    for k, desc, exe, deps in [
        (
            "grafana",
            "Read-only dual resource dashboards",
            f"{home}/bin/grafana server --homepath={home} --config={root}/grafana.ini",
            "After=dual-a100-prometheus.service",
        ),
        (
            "grafana-access",
            "Workstation access for dual resource dashboards",
            f"/usr/bin/python3 -B {root}/access.py",
            "After=dual-a100-grafana.service\nPartOf=dual-a100-grafana.service",
        ),
    ]:
        unit = f"dual-a100-{k}.service"
        content = f"""[Unit]
Description={desc}
{deps}
StartLimitIntervalSec=300
StartLimitBurst=4
[Service]
Type=simple
WorkingDirectory={root}
UMask=0077
Environment=CUDA_VISIBLE_DEVICES=
Environment=GOMAXPROCS=2
NoNewPrivileges=true
Nice=10
ExecStart={exe}
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
"""
        path = user_units / unit
        (root / "units" / unit).write_text(content)
        files[path] = content
    install_units(files)


if __name__ == "__main__":
    configure(ROOT, prepare_install(), USER_UNITS)
