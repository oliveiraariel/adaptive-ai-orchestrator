"""Operator commands. Only explicit human review advances a baseline."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from application import project_progress as progress
from application.engineering import (
    Baseline, MANIFEST, PHASES, digest, evidence, local, read, require, validate_manifest,
)
from application.phase_interview import STATES, record, seal, view


def _parser():
    parser = argparse.ArgumentParser(prog="adaptive-engineering")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init").add_argument("--profile", type=Path)
    commands.add_parser("status")
    commands.add_parser("interview")
    for action in ("approve", "reopen"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--phase", choices=PHASES, required=True)
        cmd.add_argument("--by", required=True)
    ask = commands.add_parser("ask")
    ask.add_argument("--id", required=True)
    ask.add_argument("--after", action="append", default=[])
    ask.add_argument("--doc", action="append", required=True)
    ask.add_argument("--text", required=True)
    answer = commands.add_parser("answer")
    answer.add_argument("--id", required=True)
    answer.add_argument("--by", required=True)
    answer.add_argument("--state", choices=STATES, required=True)
    answer.add_argument("--text", help="Omit to read the answer from stdin")
    progress.options(commands)
    return parser


def _edit(root, data, args):
    index = len(data["approvals"])
    now = datetime.now(timezone.utc).isoformat()
    if args.action == "reopen":
        require(args.by.strip(), "named reviewer required")
        first = PHASES.index(args.phase)
        require(first < index, "phase not approved")
        previous = {}
        for phase in data["phases"][first:]:
            if "answers" in phase:
                previous[phase["id"]] = phase.pop("answers")
        data["history"].append(dict(phase=args.phase, by=args.by.strip(), at=now,
                                    superseded=data["approvals"][first:], answers=previous))
        progress.invalidate(data, PHASES[first:])
        del data["approvals"][first:]
        return
    if args.action == "migrate":
        require("project" not in data and args.by.strip(), "existing plan or missing reviewer")
        Baseline.load(root)
        path = args.profile or os.environ.get("ADAPTIVE_ENGINEERING_PROFILE")
        require(path, "supply --profile")
        template = json.loads(Path(path).read_bytes())
        for old, new in zip(data["phases"], template["phases"], strict=True):
            require(old["id"] == new["id"], "phase mismatch")
            old.update(activities=new["activities"], points=new["points"])
        data["progress_version"] = 1
        progress.initialize(data, root)
        return
    if args.action == "activity" and args.state == "reopened":
        require(index < len(PHASES), "closed baseline")
        progress.change(root, data, args, Baseline(root, "", PHASES[index], frozenset(), ""))
        return
    baseline = Baseline.load(root)
    require(index < len(PHASES), "closed baseline")
    phase = data["phases"][index]
    if args.action in ("activity", "scope"):
        return progress.change(root, data, args, baseline)
    enabled = data.get("interview_version")
    if args.action == "approve":
        require(args.by.strip(), "named reviewer required")
        require(args.phase == phase["id"], "approve only current phase")
        plan = data.get("project")
        if plan:
            for task in plan["plan"][args.phase]:
                decision = plan["decisions"].get(task["id"])
                require(not decision or decision["state"] in progress.CLOSED, "pending activity " + task["id"])
        event = dict(phase=args.phase, by=args.by.strip(), at=now)
        if enabled:
            event["interview_hash"] = seal(phase)
        event["files"] = evidence(root, args.phase, set(baseline.criteria))
        data["approvals"].append(event)
        return
    require(enabled, "legacy profile without interviews")
    if args.action == "ask":
        phase["interview"].append(dict(id=args.id, question=args.text,
                                       artifacts=args.doc, after=args.after))
    else:
        text = args.text if args.text is not None else sys.stdin.read()
        previous = record(phase, args.id, dict(state=args.state, text=text.strip(),
                                               by=args.by.strip(), at=now))
        if previous:
            data["history"].append(dict(phase=phase["id"], changed=args.id,
                                        at=now, by=args.by.strip(), replaced=previous))
    progress.invalidate(data, [phase["id"]])
    view(phase)


def _save(target, data, original):
    validate_manifest(data)
    with NamedTemporaryFile(mode="w", dir=target.parent, delete=False, encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        if original is not None:
            require(target.read_bytes() == original, "manifest changed")
        os.replace(stream.name, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve(strict=True)
        target = local(root, MANIFEST)
        if args.action == "init":
            profile = args.profile or os.environ.get("ADAPTIVE_ENGINEERING_PROFILE")
            require(profile, "supply --profile or ADAPTIVE_ENGINEERING_PROFILE")
            data = json.loads(Path(profile).read_bytes())
            require(isinstance(data, dict), "invalid profile")
            data.update(approvals=[], history=[])
            data.pop("project", None)
            if "progress_version" in data:
                progress.initialize(data, root)
                progress.log(data, args)
            validate_manifest(data)
            for phase in data["phases"]:
                require("answers" not in phase, "profile must not supply answers")
            target.parent.mkdir()
            _save(target, data, None)
        elif args.action not in ("status", "interview"):
            # Serialize operator edits on Linux. The manifest is replaced atomically.
            import fcntl
            fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                original = read(root, MANIFEST)
                data = json.loads(original)
                validate_manifest(data)
                before = (PHASES + ("DONE",))[len(data["approvals"])]
                _edit(root, data, args)
                progress.log(data, args, before)
                _save(target, data, original)
            finally:
                os.close(fd)
        baseline = Baseline.load(root)
        require(baseline, "initialize a project first")
        output = dict(phase=baseline.phase, revision=baseline.revision,
                      next_step=baseline.instruction, total=baseline.interview_total,
                      resolved=baseline.interview_resolved)
        if args.action == "interview":
            require(baseline.interview_total, "no active interview in this profile")
            raw = read(root, MANIFEST)
            require(baseline.revision == digest(raw), "manifest changed")
            output.update(view(json.loads(raw)["phases"][PHASES.index(baseline.phase)]))
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except (IndexError, KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
