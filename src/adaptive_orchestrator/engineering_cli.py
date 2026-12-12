"""Operator commands. Only explicit human review advances a baseline."""
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from application.engineering import (
    Baseline, MANIFEST, PHASES, digest, evidence, local, read, require, validate_manifest,
)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="adaptive-engineering")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init").add_argument("--profile", required=True, type=Path)
    commands.add_parser("status")
    for action in ("approve", "reopen"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--phase", choices=PHASES, required=True)
        cmd.add_argument("--by", required=True)
    args = parser.parse_args(argv)
    root = args.root.resolve(strict=True)
    try:
        target = local(root, MANIFEST)
        if args.action == "init":
            data = json.loads(args.profile.read_bytes())
            require(isinstance(data, dict), "invalid profile")
            data["approvals"] = []
            data["history"] = []
            validate_manifest(data)
            target.parent.mkdir()
        elif args.action != "status":
            original = read(root, MANIFEST)
            data = json.loads(original)
            validate_manifest(data)
            require(args.by.strip(), "named reviewer required")
            event = dict(phase=args.phase, by=args.by.strip(),
                         at=datetime.now(timezone.utc).isoformat())
            if args.action == "approve":
                baseline = Baseline.load(root)
                require(baseline and baseline.revision == digest(original)
                        and baseline.phase == args.phase, "approve only current phase")
                event["files"] = evidence(root, args.phase, set(baseline.criteria))
                data["approvals"].append(event)
            else:
                index = PHASES.index(args.phase)
                require(index < len(data["approvals"]), "phase not approved")
                event["superseded"] = data["approvals"][index:]
                data["history"].append(event)
                del data["approvals"][index:]
        if args.action != "status":
            with NamedTemporaryFile(mode="w", dir=target.parent, delete=False,
                                    encoding="utf-8") as stream:
                json.dump(data, stream, indent=2, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
            try:
                if args.action != "init":
                    require(read(root, MANIFEST) == original, "manifest changed")
                os.replace(stream.name, target)
            finally:
                Path(stream.name).unlink(missing_ok=True)
        baseline = Baseline.load(root)
        require(baseline, "initialize a project first")
        print(json.dumps(dict(phase=baseline.phase, revision=baseline.revision,
                              next_step=baseline.instruction), ensure_ascii=False))
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
