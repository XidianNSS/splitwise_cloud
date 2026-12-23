"""Render a deployment copy of the scheduler's existing CUDA dashboard."""

import json


def render(root, site):
    source = root.parents[1] / "splitwise_cloud/monitor/grafana/dashboards/ad9hqhg.json"
    doc = json.loads(source.read_text(encoding="utf-8"))
    if doc["uid"] != "ad9hqhg":
        raise ValueError("Expected the scheduler's ad9hqhg dashboard")
    for panel in doc["panels"]:
        panel["datasource"]["uid"] = "dual-prom"
        for target in panel["targets"]:
            if isinstance(target.get("datasource"), dict):
                target["datasource"]["uid"] = "dual-prom"
            target["expr"] = target["expr"].replace(
                "${device}:9100", "${device}:(9100|19100)"
            )
    device = next(x for x in doc["templating"]["list"] if x["name"] == "device")
    options = [
        dict(text="A100 Cloud", value=site["cloud"], selected=True),
        dict(text="nss-d Edge", value=site["edge"], selected=False),
    ]
    device.update(
        query=", ".join(o["text"] + " : " + o["value"] for o in options),
        current=options[0],
        options=options,
        hide=2,
        includeAll=False,
        multi=False,
        skipUrlSync=False,
    )
    dest = root / "dashboards/hardware.json"
    dest.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
