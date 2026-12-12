"""Local operator and timer entrypoint. There is no network-facing write API."""

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from application.engineering import MANIFEST, RESULTS, TRACE, Baseline, digest, read
from application.project_progress import check, now, totals
from infrastructure.project_orchestration_checkpoint import (
    FileProjectOrchestrationCheckpointStore,
)
from infrastructure.project_sync import endpoint, git, inventory, synchronize


def home_path():
    return (
        Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "adaptive-ai-orchestrator/projects"
    )


def load(path, default):
    return json.loads(path.read_bytes()) if path.exists() else default


def atomic(path, payload):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(json.dumps(payload, ensure_ascii=False).encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inspect(root):
    base = Baseline.load(root)
    check(base and base.project_id, "initialize or migrate engineering profile first")
    raw = read(root, MANIFEST)
    check(base.revision == digest(raw), "revision changed")
    data = json.loads(raw)
    project = data["project"]
    approved = {r["phase"] for r in data["approvals"]}
    requirements = []
    if "03" in approved:
        results = (
            {r["criterion"]: r for r in json.loads(read(root, RESULTS))} if "12" in approved else {}
        )
        for r in json.loads(read(root, TRACE)):
            result = results.get(r["criterion"], {})
            requirements.append(
                {
                    **{k: r[k] for k in ("criterion", "requirement", "rule", "scenario")},
                    **{
                        k: result[k]
                        for k in ("test", "component", "version", "result", "evidence")
                        if k in result
                    },
                }
            )
    runs = []
    store = FileProjectOrchestrationCheckpointStore(project_root=root)
    checkpoints = store.list_all()
    incomplete = len(list(store.root.glob("*.json"))) != len(checkpoints)
    busy = incomplete
    for ident, c in checkpoints:
        busy |= bool(c.get("active_executions"))
        eng = c.get("engineering") or {}
        if eng.get("project_id") == base.project_id:
            runs.append(
                dict(
                    id=ident,
                    phase=eng["phase"],
                    terminal=c.get("terminal") is True,
                    current=eng["revision"] == base.revision,
                    units=[
                        dict(
                            id=k,
                            state=v,
                            criteria=eng.get("criteria_by_unit", {}).get(k, []),
                            activities=eng.get("activities_by_unit", {}).get(k, []),
                        )
                        for k, v in c.get("work_unit_states", {}).items()
                    ],
                )
            )
    events = [
        {
            k: e.get(k)
            for k in ("seq", "at", "action", "subject", "decision", "scope", "earned", "phase", "hash")
        }
        for e in project["events"]
    ]
    release = {}
    if "13" in approved:
        m = json.loads(read(root, "releases/delivery-manifest.json"))
        release = {k: m.get(k) for k in ("version", "artifact_path", "report_path", "sha256")}
    return dict(
        id=project["id"],
        name=project["name"],
        phase=base.phase,
        revision=base.revision,
        phases=totals(data),
        history=events,
        requirements=requirements,
        runs=runs,
        release=release,
        documents=[
            dict(phase=r["phase"], at=r["at"], paths=list(r["files"])) for r in data["approvals"]
        ],
        busy=busy,
        checkpoint_warning=incomplete,
        verified_at=now(),
    )


def cache(home, rows):
    # Derived query cache can be discarded and rebuilt even after disk corruption.
    path = home / "views.sqlite"
    for attempt in range(2):
        db = sqlite3.connect(path)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, payload TEXT)")
                db.execute("DELETE FROM projects")
                db.executemany(
                    "INSERT INTO projects VALUES (?,?)", [(r["id"], json.dumps(r)) for r in rows]
                )
                return [json.loads(r[0]) for r in db.execute("SELECT payload FROM projects ORDER BY id")]
        except sqlite3.DatabaseError:
            if attempt:
                raise
            db.close()
            path.replace(home / "views.sqlite.invalid")
        finally:
            db.close()


def run(home, cfg, force=False, allow_delete=False):
    ident = cfg["id"]
    root = Path(cfg["root"])
    path = home / (ident + ".state")
    try:
        old = load(path, {"id": ident, "name": cfg["name"]})
    except (ValueError, OSError):
        old = {"id": ident, "name": cfg["name"]}
    status = old.get("sync", {})
    try:
        row = inspect(root)
        check(row["id"] == ident, "identity changed")
        previous = old.get("history", [])
        if previous:
            check(
                len(previous) <= len(row["history"])
                and row["history"][len(previous) - 1]["hash"] == previous[-1]["hash"],
                "history rolled back",
            )
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError, AttributeError):
        row = {**old, "integrity_error": True}
        status["status"] = "suspended"
    else:
        if "includes" in cfg:
            try:
                required = {path for d in row["documents"] for path in d["paths"]}
                required.update(
                    t["evidence"] for phase in row["phases"] for t in phase["tasks"] if t["evidence"]
                )
                status["missing_evidence"] = sorted(
                    required.difference(inventory(root, cfg["includes"]))
                )
                check(not status["missing_evidence"], "approved evidence missing from sync scope")
                synchronize(
                    root,
                    home,
                    cfg,
                    status,
                    row["history"][-1],
                    row["busy"],
                    row["revision"],
                    force,
                    allow_delete,
                )
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, IndexError):
                status["status"] = "review"
        else:
            status = {"status": "disabled"}
    row["sync"] = status
    atomic(path, row)
    return row


def configure(root, home, configs, args):
    if args.action in ("disable", "remove"):
        ident = next((k for k, v in configs.items() if v["root"] == str(root)), None)
        check(ident, "unknown project")
        cfg = configs.pop(ident)
        if args.action == "disable":
            configs[ident] = {k: cfg[k] for k in ("id", "root", "name")}
        return ident
    row = inspect(root)
    ident = row["id"]
    cfg = configs.get(ident, {})
    if args.action == "register":
        check(
            not cfg or cfg["root"] == str(root) or args.move, "identity registered elsewhere, use --move"
        )
        if cfg and cfg["root"] != str(root):
            cfg = {}
        configs[ident] = dict(cfg, id=ident, root=str(root), name=row["name"])
    else:
        check(cfg.get("root") == str(root), "register this root first")
        if args.action == "enable":
            check(git(root, "rev-parse", "--show-toplevel") == str(root), "expected Git root")
            check(not home.resolve().is_relative_to(root), "service state must be outside project")
            includes = [MANIFEST]
            for item in args.include:
                path = Path(item)
                check(
                    path.parts
                    and not path.is_absolute()
                    and ".." not in path.parts
                    and not item.startswith(".")
                    and (root / path).resolve() == root / path,
                    "invalid scope",
                )
                includes.append(str(path))
            remote = endpoint(args.remote) if args.remote else None
            check(
                not remote or args.private_confirmed,
                "verify private destination and confirm selected files",
            )
            backup = Path(args.backup).resolve() if args.backup else None
            check(
                not backup or (backup.is_dir() and not backup.is_relative_to(root)),
                "external backup folder required",
            )
            check(cfg.get("remote") in (None, remote), "disable before changing destination")
            if args.adopt:
                check(remote and len(args.adopt) == 40, "specify the exact remote commit")
                repo = home / (ident + ".git")
                ref = "refs/heads/work/" + ident
                if not repo.exists():
                    git(home, "init", "--bare", str(repo))
                check(
                    not git(repo, "rev-parse", "--verify", ref, fail=False), "existing local checkpoints"
                )
                git(repo, "fetch", "--no-tags", remote, ref)
                check(
                    git(repo, "rev-parse", "FETCH_HEAD") == args.adopt
                    and git(repo, "rev-parse", args.adopt + ":" + MANIFEST)
                    == git(repo, "hash-object", "--stdin", data=read(root, MANIFEST)),
                    "remote baseline mismatch",
                )
                git(repo, "update-ref", ref, args.adopt, "0" * 40)
                atomic(home / (ident + ".state"), {**row, "sync": {"confirmed": args.adopt}})
            check(
                all(len(a) == 64 and all(c in "0123456789abcdef" for c in a) for a in args.allow_zip),
                "invalid archive hash",
            )
            cfg.update(
                includes=includes,
                remote=remote,
                backup=str(backup) if backup else None,
                archives=args.allow_zip,
            )

    return ident


def main(argv=None):
    parser = argparse.ArgumentParser(prog="adaptive-project")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("register").add_argument("--move", action="store_true")
    commands.add_parser("checkpoint").add_argument("--confirm-deletions", action="store_true")
    for action in ("tick", "show", "disable", "remove"):
        commands.add_parser(action)
    enable = commands.add_parser("enable")
    enable.add_argument("--include", action="append", required=True)
    enable.add_argument("--remote")
    enable.add_argument("--private-confirmed", action="store_true")
    enable.add_argument("--backup")
    enable.add_argument("--allow-zip", action="append", default=[])
    enable.add_argument("--adopt")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    os.umask(0o077)
    if args.action == "show":
        print(json.dumps(inspect(root), ensure_ascii=False))
        return 0
    home = home_path()
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (home / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        configs = load(home / "registry.json", {})
        target = None
        if args.action != "tick":
            target = configure(root, home, configs, args)
            atomic(home / "registry.json", configs)
        rows = []
        for ident, cfg in configs.items():
            force = args.action == "checkpoint" and target == ident
            if target and target != ident and (home / (ident + ".state")).exists():
                try:
                    rows.append(load(home / (ident + ".state"), {}))
                except (OSError, ValueError):
                    rows.append(run(home, cfg))
            else:
                rows.append(run(home, cfg, force, force and args.confirm_deletions))
        atomic(home / "portfolio.json", dict(schema=1, generated=now(), projects=cache(home, rows)))
        failed = False
        for row in rows:
            if target and row["id"] != target:
                continue
            state = row["sync"]
            print(json.dumps(dict(id=row["id"], sync=state), ensure_ascii=False))
            failed |= state["status"] in ("review", "suspended", "conflict", "offline") or bool(
                state.get("backup_error")
            )
            if args.action == "checkpoint":
                failed |= state["status"] not in ("confirmed", "local")
        return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
