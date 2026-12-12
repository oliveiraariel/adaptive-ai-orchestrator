"""Local phase interviews. Answers are operator records, never telemetry."""
from __future__ import annotations

import json
import re
from hashlib import sha256

CLOSED = {"answered", "na"}
STATES = ("answered", "na", "proposed", "blocked")


def validate_questions(phase: dict) -> None:
    known = set()
    docs = phase.get("artifacts")
    seeds = phase.get("interview")
    if not isinstance(docs, list) or not docs or not isinstance(seeds, list) or not seeds:
        raise ValueError("Missing interview or artifact set")
    covered = set()
    for row in seeds:
        if not isinstance(row, dict):
            raise ValueError("Invalid question")
        key = row.get("id")
        deps = row.get("after")
        refs = row.get("artifacts")
        text = row.get("question")
        if (not isinstance(key, str) or not re.fullmatch(r"Q-" + phase["id"] + r"-[A-Za-z0-9_-]{1,60}", key)
                or key in known or not isinstance(text, str) or not text.strip()
                or not isinstance(deps, list) or not all(isinstance(x, str) and x in known for x in deps)
                or not isinstance(refs, list) or not refs
                or not all(isinstance(x, str) and x in docs for x in refs)):
            raise ValueError(f"Invalid question, dependencies or documents for {key}")
        known.add(key)
        covered.update(refs)
    if covered != set(docs):
        raise ValueError("Questions do not cover phase artifacts")
    answers = phase.get("answers", {})
    if not isinstance(answers, dict) or not set(answers) <= known:
        raise ValueError("Unrecognized decision")
    for item in answers.values():
        if (not isinstance(item, dict) or item.get("state") not in STATES
                or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("text", "by", "at"))):
            raise ValueError("Decision needs a state, answer, owner and timestamp")


def view(phase: dict) -> dict:
    validate_questions(phase)
    answers = phase.get("answers", {})
    closed = {k for k, item in answers.items() if item["state"] in CLOSED}
    available, waiting, blocked = [], [], []
    for row in phase["interview"]:
        key = row["id"]
        if not closed.issuperset(row["after"]):
            if key in answers:
                raise ValueError(f"Unresolved dependency for {key}")
            waiting.append(key)
        elif key not in closed:
            available.append(row)
            if answers.get(key, {}).get("state") == "blocked":
                blocked.append(key)
    return dict(phase=phase["id"], title=phase["title"], exit=phase["exit"],
                questions=phase["interview"], answers=answers,
                available=available, waiting=waiting, blocked=blocked,
                total=len(phase["interview"]), resolved=len(closed),
                ready=len(closed) == len(phase["interview"]))


def seal(phase: dict) -> str:
    state = view(phase)
    if not state["ready"]:
        raise ValueError("Unresolved interview: " + ", ".join(r["id"] for r in state["available"]))
    return sha256(json.dumps(phase, sort_keys=True).encode()).hexdigest()


def record(phase: dict, key: str, value: dict) -> dict:
    """Invalidate all dependent decisions, preserving unrelated answers."""
    state = view(phase)
    if key not in state["answers"] and not any(q["id"] == key for q in state["available"]):
        raise ValueError(f"{key} is unknown or waiting for prerequisites")
    dirty = {key}
    for question in phase["interview"]:
        if dirty.intersection(question["after"]):
            dirty.add(question["id"])
    answers = phase.setdefault("answers", {})
    prior = {k: answers.pop(k) for k in sorted(dirty.intersection(answers))}
    answers[key] = value
    validate_questions(phase)
    return prior
