"""Promote the validated dual-host Coder configuration. Run in a stopped deployment."""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from prepare_coder33 import plan, require, read, NAME

BASE = "fastkv-20261220"
NAME_RELEASE = "coder33-20261224"
OLD = Path("releases") / BASE
NEW = Path("releases") / NAME_RELEASE
BACK = NEW / "backup"
STATE = Path("state/current-release.json")
CLOUD = Path("splitwise_cloud").is_dir()
# Reviewed FastKV changes already present on both nodes. No runtime writes.
ENGINE = "612bb0dc1f3975fa8147a9dc660dd149078abec3"
PATCH = {
    "ModelSplit/app/runtime/fastkv.py": "889f947506620e65510a03a335dceebf6224dd5f",
    "ModelSplit/docs/FASTKV.md": "496a76dc20c31501efb73530d47b914b9245c522",
    "ModelSplit/tests/test_fastkv.py": "511b596333f6e7f744b3dc6fec388029284028a4",
}


def encoded(data):
    return (
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    require(not path.is_symlink(), str(path))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    tmp = Path(f.name)
    if path.exists():
        shutil.copymode(path, tmp)
    tmp.replace(path)


def stopped():
    for unit in Path("units").glob("dual-a100-*.service"):
        state = subprocess.check_output(
            ["systemctl", "--user", "show", unit.name, "-p", "ActiveState", "--value"],
            text=True,
        )
        require(state.strip() == "inactive", unit.name)
    if CLOUD:
        with sqlite3.connect("file:data/cloud_edge.db?mode=ro", uri=True) as db:
            require(
                not db.execute(
                    "SELECT 1 FROM runtime_slots WHERE task_id IS NOT NULL OR active_request_count>0 OR process_pid IS NOT NULL OR slot_state!='free' OR owner_session_id IS NOT NULL"
                ).fetchall(),
                "slots busy",
            )
            require(
                not db.execute(
                    "SELECT 1 FROM schedule_tasks WHERE status IN ('accepted','running')"
                ).fetchall(),
                "tasks busy",
            )


def check_files(files):
    for name, value in files.items():
        require(digest(Path(name).read_bytes()) == value, f"deployment drift: {name}")


def verify():
    stopped()
    meta = read(STATE)
    freeze = read(NEW / "freeze.json")
    require(
        meta["release"] == NAME_RELEASE and meta["phase"] == "stopped", "release state"
    )
    require(
        freeze["source"] == digest((NEW / "source.json").read_bytes()), "source digest"
    )
    subprocess.run(["python3", str(NEW / "ops.py"), "verify"], check=True)
    for name in read(Path("config/services.json")):
        subprocess.run(["python3", "bin/run-service.py", "check", name], check=True)
    for name, value in read(NEW / "git-blobs.json").items():
        require(blob(Path(name).read_bytes()) == value, name)
    for repo, commit in read(NEW / "commits.json").items():
        m = read(Path(f"state/{repo}-source.json"))
        require(m["commit"] == meta["source"][repo]["commit"] == commit, repo)
        require(
            m["source_tree_sha256"]
            == digest(
                json.dumps(m["files"], sort_keys=True, separators=(",", ":")).encode()
            ),
            repo,
        )
    print(NAME_RELEASE, "verified", meta["role"])


def prepare():
    stopped()
    meta = read(STATE)
    require(meta["release"] == BASE and meta["phase"] == "stopped", "unexpected base")
    require(
        read(OLD / "freeze.json")["source"]
        == digest((OLD / "source.json").read_bytes()),
        "base digest",
    )
    manifest = read(OLD / "source.json")
    git = read(OLD / "git-blobs.json")
    commits = read(OLD / "commits.json")
    for path, oid in PATCH.items():
        data = Path(path).read_bytes()
        require(blob(data) == oid, path)
        manifest[path] = digest(data)
        git[path] = oid
    check_files(manifest)
    for path, oid in git.items():
        require(blob(Path(path).read_bytes()) == oid, path)
    payload = {}
    updates = {"ModelSplit": ENGINE}
    if CLOUD:
        delta = read(NEW / "delta.json")
        require(commits["splitwise_cloud"] == delta["base"], "scheduler base")
        updates["splitwise_cloud"] = delta["commit"]
        for rel, oid in delta["files"].items():
            require(
                rel
                in {
                    "README.md",
                    "scripts/prepare_coder33.py",
                    "scripts/coder33_release.py",
                    "tests/test_coder_deployment.py",
                    "tests/test_monitor_deployment.py",
                }
                or (
                    rel.startswith("monitor/deployment/")
                    and Path(rel).name
                    in {
                        ".gitignore",
                        "README.md",
                        "access.py",
                        "configure.py",
                        "dashboards.py",
                        "integrate.py",
                        "settings.py",
                        "site.example.json",
                    }
                ),
                "unexpected file",
            )
            require(".." not in Path(rel).parts, rel)
            path = "splitwise_cloud/" + rel
            require(path in git or not Path(path).exists(), path)
            data = (NEW / "incoming" / rel).read_bytes()
            require(blob(data) == oid, path)
            payload[path] = data
            git[path] = oid
    fp = (NEW / "fingerprint").read_text().strip()
    for path, data in plan(Path.cwd(), fp).items():
        payload[path] = encoded(data)
    for repo, commit in updates.items():
        path = f"state/{repo}-source.json"
        m = read(Path(path))
        require(m["commit"] == commits[repo] == meta["source"][repo]["commit"], repo)
        files = {
            k.split("/", 1)[1]: digest(
                payload[k] if k in payload else Path(k).read_bytes()
            )
            for k in git
            if k.startswith(repo + "/")
        }
        tree = digest(json.dumps(files, sort_keys=True, separators=(",", ":")).encode())
        fields = meta["source"][repo]
        fields.update(
            previous_commit=commits[repo],
            commit=commit,
            base_commit=commit,
            changed_from_base=[],
            source_tree_sha256=tree,
            manifest=str(NEW / "source.json"),
            deployment_release=NAME_RELEASE,
        )
        m.update(fields, files=files)
        payload[path] = encoded(m)
        commits[repo] = commit
    meta.update(
        previous_release=BASE,
        release=NAME_RELEASE,
        freeze_manifest=str(NEW / "freeze.json"),
        installed_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        coder=dict(
            name=NAME, fingerprint=fp, precision="FP16", heads=[7, 49], strategy="fixed"
        ),
    )
    payload[str(STATE)] = encoded(meta)
    guide = (
        Path("DEPLOYMENT.md")
        .read_text()
        .replace("releases/" + BASE + "/", "releases/" + NAME_RELEASE + "/")
    )
    payload["DEPLOYMENT.md"] = (
        guide
        + "\n## "
        + NAME_RELEASE
        + "\n\nDeepSeek-Coder-33B-base FP16 OSNIP, 62 layers, fixed 7/49. Four generators and one encoder. Stop before release.py verify or rollback.\n"
    ).encode()
    return payload, manifest, git, commits


def restore():
    stopped()
    records = read(BACK / "files.json")
    for name, (before, after) in records.items():
        p = Path(name)
        require(
            (digest(p.read_bytes()) if p.exists() else None) in (before, after), name
        )
        if before:
            require(digest((BACK / name).read_bytes()) == before, name)
    for name, (before, after) in records.items():
        p = Path(name)
        if before:
            put(p, (BACK / name).read_bytes())
        elif p.exists():
            dest = BACK / "withdrawn" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            p.rename(dest)
    check_files(read(BACK / "baseline.json"))
    print("Restored pre-upgrade configuration including existing FastKV overlay")


def install():
    payload, manifest, git, commits = prepare()
    BACK.mkdir(mode=0o700)
    put(BACK / "baseline.json", encoded(manifest))
    records = {}
    for name, data in payload.items():
        path = Path(name)
        before = None
        if path.exists():
            orig = path.read_bytes()
            before = digest(orig)
            put(BACK / name, orig)
        records[name] = [before, digest(data)]
    put(BACK / "files.json", encoded(records))
    if CLOUD:
        with (
            sqlite3.connect("file:data/cloud_edge.db?mode=ro", uri=True) as db,
            sqlite3.connect(BACK / "cloud_edge.db") as backup,
        ):
            db.backup(backup)
    put(
        NEW / "ops.py",
        (OLD / "ops.py").read_bytes().replace(BASE.encode(), NAME_RELEASE.encode()),
    )
    put(NEW / "commits.json", encoded(commits))
    put(NEW / "git-blobs.json", encoded(git))
    for file in [
        "ops.py",
        "release.py",
        "prepare_coder33.py",
        "commits.json",
        "git-blobs.json",
        "fingerprint",
    ]:
        manifest[str(NEW / file)] = digest((NEW / file).read_bytes())
    manifest.update({p: h[1] for p, h in records.items()})
    put(NEW / "source.json", encoded(manifest))
    put(
        NEW / "freeze.json",
        encoded(
            dict(
                release=NAME_RELEASE,
                source=digest((NEW / "source.json").read_bytes()),
                git=commits,
            )
        ),
    )
    stopped()
    try:
        for name, data in payload.items():
            p = Path(name)
            require(
                (digest(p.read_bytes()) if p.exists() else None) == records[name][0],
                name,
            )
            put(p, data)
        verify()
    except BaseException:
        restore()
        raise


if __name__ == "__main__":
    os.umask(0o077)
    actions = {
        "prepare": prepare,
        "install": install,
        "verify": verify,
        "rollback": restore,
    }
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=actions)
    args = parser.parse_args()
    actions[args.action]()
    print(args.action, "OK")
