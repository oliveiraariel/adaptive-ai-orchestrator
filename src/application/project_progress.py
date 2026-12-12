"""Project ledger. Never derive acceptance from worker telemetry."""

import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import uuid4

STATES = ("planned", "active", "waiting", "review", "blocked", "accepted", "reopened", "na")
CLOSED = {"accepted", "na"}


def now():
    return datetime.now(UTC).isoformat()


def check(condition, error):
    if not condition:
        raise ValueError(error)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def initialize(data, root):
    data["project"] = dict(id=uuid4().hex, name=root.name, events=[], decisions={}, weights={}, plan={})
    for phase in data["phases"]:
        phase_id = phase["id"]
        data["project"]["weights"][phase_id] = phase.pop("points")
        data["project"]["plan"][phase_id] = phase.pop("activities")


def state_hash(data):
    return fingerprint({**data, "project": {k: v for k, v in data["project"].items() if k != "events"}})


def validate(data):
    if "progress_version" not in data:
        check("project" not in data, "missing progress version")
        return
    check(data["progress_version"] == 1, "unsupported progress version")
    project = data["project"]
    check(re.fullmatch("[a-f0-9]{32}", project["id"]), "project id")
    keys = set()
    for phase in data["phases"]:
        key = phase["id"]
        weight = project["weights"][key]
        check(type(weight) is int and 0 < weight <= 100000, "phase points")
        for task in project["plan"][key]:
            ident = task["id"]
            check(
                ident not in keys
                and re.fullmatch(key + r"-[A-Za-z0-9_-]{1,50}", ident)
                and task["title"].strip()
                and type(task["share"]) is int
                and 0 < task["share"] <= 100000,
                "invalid activity",
            )
            keys.add(ident)
        check(project["plan"][key], "empty phase")
    check(set(project["decisions"]) <= keys, "unknown activity")
    prev = ""
    for n, event in enumerate(project["events"], 1):
        check(
            event["seq"] == n
            and event["previous"] == prev
            and fingerprint({k: v for k, v in event.items() if k != "hash"}) == event["hash"],
            "corrupt project history",
        )
        prev = event["hash"]
    check(prev and project["events"][-1]["state"] == state_hash(data), "inconsistent project ledger")


def totals(data):
    project = data["project"]
    rows = []
    for i, phase in enumerate(data["phases"]):
        key = phase["id"]
        tasks = []
        for task in project["plan"][key]:
            decision = project["decisions"].get(task["id"], {})
            status = decision.get("state", "planned")
            if i < len(data["approvals"]) and status != "na":
                status = "accepted"
            tasks.append(
                dict(
                    **task,
                    state=status,
                    evidence=decision.get("evidence"),
                    criterion=decision.get("criterion"),
                )
            )
        eligible = [t for t in tasks if t["state"] != "na"]
        fraction = (
            1
            if i < len(data["approvals"])
            else sum(t["share"] for t in eligible if t["state"] == "accepted")
            / max(1, sum(t["share"] for t in eligible))
        )
        points = project["weights"][key]
        questions = [
            dict(
                id=q["id"],
                state=phase.get("answers", {}).get(q["id"], {}).get("state", "open"),
                docs=q["artifacts"],
            )
            for q in phase.get("interview", [])
        ]
        rows.append(
            dict(
                id=key,
                title=phase["title"],
                points=points,
                earned=round(points * fraction, 5),
                tasks=tasks,
                questions=questions,
                docs=phase.get("artifacts", []),
                approved=i < len(data["approvals"]),
            )
        )
    return rows


def log(data, args, before=None):
    if "project" not in data:
        return
    p = data["project"]
    events = p["events"]
    rows = totals(data)
    event = dict(
        seq=len(events) + 1,
        at=now(),
        action=args.action,
        subject=getattr(args, "id", None) or getattr(args, "phase", None),
        phase=before,
        by=getattr(args, "by", None),
        decision=getattr(args, "state", None),
        state=state_hash(data),
        earned=round(sum(r["earned"] for r in rows), 5),
        scope=sum(r["points"] for r in rows),
        previous=events[-1]["hash"] if events else "",
    )
    if args.action == "activity":
        event["record"] = p["decisions"][args.id].copy()
    events.append({**event, "hash": fingerprint(event)})
    validate(data)


def options(commands):
    for action in ("activity", "scope", "migrate"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--by", required=True)
        if action == "migrate":
            cmd.add_argument("--profile")
        elif action == "activity":
            cmd.add_argument("--id", required=True)
            cmd.add_argument("--state", choices=STATES, required=True)
            cmd.add_argument("--reason", required=True)
            cmd.add_argument("--evidence")
            cmd.add_argument("--criterion")
        else:
            cmd.add_argument("--phase", required=True)
            cmd.add_argument("--points", type=int, required=True)
            cmd.add_argument("--id")
            cmd.add_argument("--title")
            cmd.add_argument("--share", type=int, default=10)


def change(root, data, args, baseline):
    from application.engineering import digest, read

    p = data.get("project")
    check(p and args.by.strip(), "registered plan and reviewer required")
    phase = baseline.phase
    if args.action == "scope":
        check(
            args.phase in p["plan"] and args.phase not in [a["phase"] for a in data["approvals"]],
            "reopen approved scope first",
        )
        p["weights"][args.phase] = args.points
        check(bool(args.id) == bool(args.title), "supply both id and title")
        if args.id:
            p["plan"][args.phase].insert(-1, dict(id=args.id, title=args.title, share=args.share))
        return
    check(args.id in [a["id"] for a in p["plan"][phase][:-1]], "unknown or reserved approval activity")
    check(args.reason.strip(), "reason required")
    record = dict(state=args.state, reason=args.reason, by=args.by, criterion=args.criterion)
    if args.criterion:
        check(args.criterion in baseline.criteria, "unknown criterion")
    if args.state == "accepted":
        check(baseline.interview_resolved == baseline.interview_total, "unresolved questions")
        check(
            args.evidence and not args.evidence.startswith((".engineering/", ".git/", ".adaptive/")),
            "independent evidence required",
        )
        if phase in ("10", "11", "12"):
            check(args.criterion, "criterion required")
        record.update(evidence=args.evidence, sha=digest(read(root, args.evidence)))
    p["decisions"][args.id] = record


def invalidate(data, phases):
    p = data.get("project")
    if p:
        for key in phases:
            for task in p["plan"][key][:-1]:
                d = p["decisions"].get(task["id"])
                if d and d["state"] in CLOSED:
                    p["decisions"][task["id"]] = dict(state="reopened")


def check_files(root, data):
    from application.engineering import digest, read

    for d in data.get("project", {}).get("decisions", {}).values():
        if d["state"] == "accepted":
            check(digest(read(root, d["evidence"])) == d["sha"], "activity evidence changed")
