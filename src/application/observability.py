from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from typing import Any, Protocol
from datetime import datetime, timezone
from uuid import uuid4


def canonical_observability_path() -> Path:
    """Return the shared persistent telemetry path, with an optional override."""
    override = os.environ.get("ADAPTIVE_OBSERVABILITY_LOG")
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")
    return Path(state_home).expanduser() / "adaptive-ai-orchestrator" / "observability.jsonl"


class ObservabilitySink(Protocol):
    def emit(self, event_type: str, **fields: Any) -> None: ...


class NullObservabilitySink:
    def emit(self, event_type: str, **fields: Any) -> None:
        return None


class JsonlObservabilitySink:
    """Append-only, allowlisted operational events; never stores raw payloads."""

    _fields = {
        "project_id", "engineering_phase", "interview_total", "interview_resolved",
        "event_id", "timestamp", "session_id", "orchestration_id", "work_unit_id",
        "execution_id", "external_id", "role", "skills",
        "model", "provider", "thinking", "attempt", "wave", "status", "verdict",
        "runtime_status",
        "usage", "cost",
        "failure_category", "failure_code", "phase",
        "heartbeat_sequence", "last_heartbeat_at", "last_progress_at",
        "silence_seconds", "action", "reason", "terminal", "controller_state",
        "incident_id", "recovery_epoch", "recommended_path_id", "disposition",
        "reconciled_by_work_unit_id",
        "confidence", "scope", "targets", "runtime_candidate_recorded", "mode",
        "strategy", "summary", "work_unit_count", "recovered", "replan_count",
        "auth_profile_configured", "auth_product", "from_model", "to_model",
        "runtime_attempt", "circuit_state", "stalled_recovery_cycles", "result_ref",
        "concurrency_mode", "configured_max_concurrency",
        "effective_concurrency_limit", "ready_work_unit_count",
        "active_execution_count", "soft_stalled_worker_count", "elapsed_seconds",
        "idle_seconds", "recovery_loop_mode", "question", "suggested_skills",
        "classification", "report_id", "checkpoint_digest", "backup_sha256",
        "actor", "release_valid", "release_reason", "release_required",
    }
    _event_types = {
        "orchestration_admitted", "orchestration_started", "work_unit_created", "work_unit_ready",
        "worker_dispatched", "model_selected", "worker_started",
        "work_unit_status_changed", "worker_escalated", "evaluation_finalized",
        "worker_heartbeat", "worker_observer_pulse", "worker_liveness_timeout",
        "worker_soft_stall_observed", "orchestration_concurrency_adjusted",
        "worker_recovered", "work_unit_reconciled", "work_unit_reconciliation_rejected",
        "work_unit_returned_audit",
        "recovery_strategy_analyzed",
        "work_unit_recovery_retry", "work_unit_recovery_suspended",
        "work_unit_recovery_skipped", "work_unit_practical_test_ready",
        "work_unit_local_delivery_accepted",
        "recovery_human_question_requested",
        "automatic_learning_triggered", "automatic_learning_failed",
        "orchestration_paused", "orchestration_supervisor_started",
        "recovery_plan_rejected", "recovery_strategy_failed", "model_failover",
        "orchestration_heartbeat", "orchestration_terminalized",
        "orchestration_recovery_yielded", "orchestration_idle_watchdog_triggered",
        "orchestration_completed", "governed_takeover_applied",
        "governed_takeover_requested", "governed_takeover_completed",
        "checkpoint_reconciliation_detected", "checkpoint_reconciliation_classified",
        "checkpoint_reconciliation_persisted",
    }

    def __init__(self, path: str | Path, session_id: str | None = None) -> None:
        self._path = Path(path)
        self._session_id = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        self._lock = Lock()

    def emit(self, event_type: str, **fields: Any) -> None:
        if event_type not in self._event_types:
            raise ValueError(f"Unsupported observability event type: {event_type!r}")
        if not isinstance(fields.get("orchestration_id"), str) or not fields["orchestration_id"].strip():
            raise ValueError(f"{event_type} requires nonblank orchestration_id")
        work_unit_events = {
            "work_unit_created", "work_unit_ready", "worker_dispatched",
            "model_selected", "worker_started", "work_unit_status_changed",
            "worker_escalated", "evaluation_finalized",
            "worker_heartbeat", "worker_observer_pulse", "worker_liveness_timeout",
            "worker_soft_stall_observed",
            "worker_recovered", "work_unit_reconciled", "work_unit_reconciliation_rejected",
        "work_unit_returned_audit",
            "recovery_strategy_analyzed",
            "recovery_strategy_failed", "work_unit_recovery_retry",
            "work_unit_recovery_suspended", "work_unit_recovery_skipped",
            "work_unit_practical_test_ready", "work_unit_local_delivery_accepted",
            "recovery_human_question_requested",
            "governed_takeover_applied", "governed_takeover_requested",
            "governed_takeover_completed",
            "automatic_learning_triggered", "automatic_learning_failed",
        }
        if event_type in work_unit_events and (
            not isinstance(fields.get("work_unit_id"), str)
            or not fields["work_unit_id"].strip()
        ):
            raise ValueError(f"{event_type} requires nonblank work_unit_id")
        safe = {key: value for key, value in fields.items() if key in self._fields}
        if self._session_id:
            safe["session_id"] = self._session_id
        if "usage" in safe and not isinstance(safe["usage"], dict):
            safe.pop("usage")
        if "cost" in safe and not isinstance(safe["cost"], dict):
            safe.pop("cost")
        if isinstance(safe.get("usage"), dict):
            safe["usage"] = {
                key: value for key, value in safe["usage"].items()
                if key in {"input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens"}
                and isinstance(value, int) and value >= 0
            }
        if isinstance(safe.get("cost"), dict):
            raw_cost = safe["cost"]
            cost: dict[str, Any] = {}
            if raw_cost.get("status") in {"actual", "estimated", "unknown"}:
                cost["status"] = raw_cost["status"]
            if isinstance(raw_cost.get("usd"), (int, float)) and raw_cost["usd"] >= 0:
                cost["usd"] = raw_cost["usd"]
            if isinstance(raw_cost.get("pricing_source"), str):
                cost["pricing_source"] = raw_cost["pricing_source"][:300]
            safe["cost"] = cost
        safe["event_type"] = event_type
        safe.setdefault("event_id", f"adaptive:{uuid4().hex}")
        safe.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n")
