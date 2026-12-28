"""DevStation v1. Checkpoints carry a revision, never credentials or cost grants."""
import hashlib
import json
from pathlib import Path
import re
from threading import RLock

from application.model_routing_policy import ModelRoutingDecision

ROLES = ("chat", "planner", "worker1", "worker2", "worker3", "specialist", "direct", "reviewer")
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "adaptive", "max", "persistent", "ultra")


def directory():
    return Path.home() / ".config/adaptive-ai-orchestrator/routes-v1"


def active_revision():
    path = directory() / "active"
    try:
        value = path.read_text()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("Invalid route pointer")
        return None
    if value == "equilibrio":
        return None
    return value


def load_routes(revision):
    if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{64}", revision):
        raise ValueError("Invalid route revision")
    path = directory() / (revision + ".json")
    if path.resolve() != path or path.stat().st_mode & 0o077:
        raise ValueError("Non-private route revision")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != revision:
        raise ValueError("Route revision changed")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("version") != 1
            or data.get("authorized") is not True or not isinstance(data.get("routes"), dict)
            or set(data["routes"]) != set(ROLES)):
        raise ValueError("Missing approved routes")
    return validate_routes(data["routes"])


def validate_routes(routes):
    if not isinstance(routes, dict) or set(routes) != set(ROLES):
        raise ValueError("Invalid roles")
    for item in routes.values():
        if (not isinstance(item, dict) or set(item) != {"model", "thinking"}
                or not isinstance(item["model"], str) or not re.fullmatch(
                    r"[a-z0-9][a-z0-9_.-]{0,79}/[A-Za-z0-9_.:/+-]{1,200}", item["model"])
                or item["thinking"] not in LEVELS):
            raise ValueError("Invalid model or thinking level")
    return routes


class RoleRoutes:
    """One live lease per worker session, including sessions recovered on resume."""
    def __init__(self, revision, planner=False):
        self.routes = load_routes(revision)
        self.planner = planner
        self.lock = RLock()
        self.leases = {}

    def choose(self, task):
        flags = task.configuration.policy_constraints
        if self.planner:
            role = "planner"
        elif task.work_unit_id == "adaptive-final-review":
            if task.configuration.agent != "reviewer":
                raise ValueError("Independent reviewer required")
            role = "reviewer"
        elif "adaptive-role:recovery" in flags:
            role = "specialist"
        elif "adaptive-role:direct" in flags:
            role = "direct"
        else:
            used = [r for oid, r in self.leases.values() if oid == task.orchestration_id]
            role = next((r for r in ROLES[2:5] if r not in used), None)
            if not role:
                raise ValueError("No vacant worker slot")
        if role != "planner" and sum(oid == task.orchestration_id for oid, _ in self.leases.values()) >= 3:
            raise ValueError("Orchestration capacity exhausted")
        row = self.routes[role]
        model = row["model"]
        return ModelRoutingDecision(
            model=model, provider=model.partition("/")[0], auth_profile=None,
            tier="role-route", reason=role, attempt=1,
            thinking=row["thinking"],
            thinking_reason="role-route",
        )
