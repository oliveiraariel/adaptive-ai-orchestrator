"""JSON protocol. No OpenClaw writes, provider calls or permissions granted."""
import json
import re
import sys

from application.role_routes import LEVELS, ROLES, validate_routes

GROUPS = {"orchestrator": ["planner"], "executor": ["worker1", "worker2", "worker3"],
          "reviewer": ["reviewer"]}
PRESERVE = ["chat", "direct", "specialist"]
PURPOSES = ["general", "study", "code", "research", "review"]
FIELDS = ("model", "thinking")


def validate(profile):
    if (not isinstance(profile, dict) or set(profile) != {"version", "name", "purpose", "routes"}
            or type(profile["version"]) is not int or profile["version"] != 1
            or not isinstance(profile["name"], str) or profile["name"].strip() != profile["name"]
            or not re.fullmatch(r"[\w][\w .()\-]{0,47}", profile["name"])
            or profile["purpose"] not in PURPOSES):
        raise ValueError("Invalid profile")
    validate_routes(profile["routes"])
    return profile


def project(profile):
    routes = validate(profile)["routes"]
    # Omitted fields are mixed. Never choose worker1 on behalf of all workers.
    return {group: {field: routes[roles[0]][field] for field in FIELDS
                    if len({routes[r][field] for r in roles}) == 1}
            for group, roles in GROUPS.items()}


def resolve(profile, changes, session=None):
    """Materialize an explicit patch for one run, keeping the original untouched."""
    routes = validate(profile)["routes"].copy()
    if not isinstance(changes, dict) or changes.keys() - GROUPS.keys():
        raise ValueError("Invalid role")
    for group, patch in changes.items():
        if not isinstance(patch, dict) or patch.keys() - set(FIELDS):
            raise ValueError("Invalid field")
        values = patch.copy()
        for field, value in patch.items():
            if value == "$session":
                if group != "orchestrator" or not isinstance(session, dict) or field not in session:
                    raise ValueError("Session value unavailable")
                values[field] = session[field]
        for role in GROUPS[group]:
            routes[role] = {**routes[role], **values}
    return validate({**profile, "routes": routes})


def request(data):
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Invalid protocol")
    op = data.get("op")
    if op in ("list", "save", "delete", "activate"):
        from application.profile_store import catalog
        return catalog(data, validate)
    if op == "capabilities":
        return dict(groups=GROUPS, preserved=PRESERVE, roles=ROLES, fields=FIELDS,
                    levels=LEVELS, purposes=PURPOSES, session={"orchestrator": FIELDS},
                    automaticSession=False, maxExecutors=3)
    if op == "validate":
        profiles = data["profiles"]
        if not isinstance(profiles, list) or len(profiles) > 65:
            raise ValueError("Invalid list")
        for profile in profiles:
            if resolve(profile, project(profile)) != profile:
                raise ValueError("Lossy conversion")
        return {"validated": len(profiles)}
    if op == "project":
        return project(data["profile"])
    if op == "resolve":
        return resolve(data["profile"], data["changes"], data.get("session"))
    raise ValueError("Unknown operation")


def main():
    try:
        raw = sys.stdin.buffer.read(1000001)
        if len(raw) > 1000000:
            raise ValueError("Too large")
        print(json.dumps(dict(version=1, result=request(json.loads(raw)))))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print(json.dumps(dict(version=1, error="invalid_request")))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
