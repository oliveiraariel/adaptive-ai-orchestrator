from __future__ import annotations

import threading
import time
from dataclasses import replace

from application.agent_runtime import AgentRuntimeResult, AgentRuntimeStatus, ExecutionReference
from application.continuous_project_orchestration import RunContinuousProjectOrchestration
from application.governed_takeover import GovernedTakeoverStore
from application.run_project_orchestration import (
    ProjectOrchestrationRequest, ProjectRunStatus, RecoveryLoopMode, AcceptanceMode,
)
from domain.project_execution_plan import PlannedWorkUnit, ProjectExecutionPlan
from domain.work_unit import WorkUnitKind
from infrastructure.claim_registry import InMemoryClaimRegistry
from infrastructure.project_orchestration_checkpoint import FileProjectOrchestrationCheckpointStore


class Plan:
    def plan(self, request):
        return ProjectExecutionPlan(
            summary="Governed ownership transfer",
            work_units=(
                PlannedWorkUnit(
                    id="wu-1", objective="Finish the pending review",
                    role="review", kind=WorkUnitKind.EXECUTION,
                    acceptance_criteria=("runtime-completed",),
                    expected_output=("review finished",),
                ),
            ),
        )


class Runtime:
    def __init__(self):
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.completed = threading.Event()
        self.tasks = []
        self.states = {}
        self.lock = threading.Lock()

    def submit(self, task):
        with self.lock:
            self.tasks.append(task)
            index = len(self.tasks)
        external_id = f"external-{index}"
        self.states[external_id] = AgentRuntimeStatus.RUNNING
        if index == 1:
            self.started.set()
        return ExecutionReference(
            id=f"execution-{index}", runtime="fake", external_id=external_id,
            status=AgentRuntimeStatus.SUBMITTED,
        )

    def recover_execution(self, external_id):
        raise AssertionError("no recovery expected in one live controller")

    def get_status(self, execution):
        return self.states[execution.external_id]

    def cancel(self, execution):
        self.states[execution.external_id] = AgentRuntimeStatus.CANCELLED
        self.cancelled.set()
        return replace(execution, status=AgentRuntimeStatus.CANCELLED)

    def retrieve_result(self, execution):
        if execution.external_id == "external-1":
            if not self.cancelled.wait(timeout=6):
                raise AssertionError("controller failed to cancel old executor")
            raise RuntimeError("old executor terminated")
        self.states[execution.external_id] = AgentRuntimeStatus.COMPLETED
        self.completed.set()
        return AgentRuntimeResult(
            execution=replace(execution, status=AgentRuntimeStatus.COMPLETED),
            raw_result={
                "output": (
                    "Work Unit reviewed.\nADAPTIVE_WORK_STATUS: COMPLETE\n"
                    "ADAPTIVE_BLOCKER_TYPE: NONE\nADAPTIVE_UNMET_CRITERIA: NONE"
                )
            },
        )


def test_user_takeover_aborts_old_attempt_and_owner_completes_same_wu(tmp_path):
    runtime = Runtime()
    store = FileProjectOrchestrationCheckpointStore(project_root=tmp_path)
    takeover = GovernedTakeoverStore(project_root=tmp_path)
    runner = RunContinuousProjectOrchestration(
        runtime=runtime, claim_registry=InMemoryClaimRegistry(),
        planner=Plan(), skill_profiles=(), checkpoint_store=store,
    )
    request = ProjectOrchestrationRequest(
        objective="Finish review of original project",
        orchestration_id="orch-1",
        agent="delegated-worker",
        planner_agent="coordinator",
        worker_observation_interval_seconds=1,
        max_concurrency=1, max_waves=3,
        recovery_loop_mode=RecoveryLoopMode.DISABLED,
        acceptance_mode=AcceptanceMode.STRICT,
    )
    result = []
    error = []

    def execute():
        try:
            result.append(runner.execute(request))
        except Exception as exc:
            error.append(exc)

    thread = threading.Thread(target=execute, daemon=True)
    thread.start()
    assert runtime.started.wait(timeout=6)
    row = takeover.request(
        orchestration_id="orch-1", work_unit_id="wu-1",
        mode="direct", actor="user", owner_agent="coordinator",
        reason="User observed stalled review; direct fallback is preferable.",
    )
    assert row["state"] == "REQUESTED"
    thread.join(timeout=10)
    assert not thread.is_alive(), "governed takeover must not hang the controller"
    assert not error, str(error)
    assert runtime.cancelled.is_set()
    assert runtime.completed.is_set()
    assert len(runtime.tasks) == 2
    assert runtime.tasks[0].configuration.agent == "delegated-worker"
    assert runtime.tasks[1].configuration.agent == "coordinator"
    assert runtime.tasks[1].work_unit_id == runtime.tasks[0].work_unit_id
    assert result[0].status is ProjectRunStatus.COMPLETED
    assert takeover.current("orch-1", "wu-1")["state"] == "COMPLETED"
    records = store.load("orch-1")["records"]
    assert any("governed-takeover" in row["reason"] for row in records)


def test_policy_can_choose_direct_owner_after_exhausted_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAPTIVE_AUTO_DIRECT_TAKEOVER_ON_EXHAUSTION", "1")

    class FailingThenOwner(Runtime):
        def submit(self, task):
            result = super().submit(task)
            self.states[result.external_id] = AgentRuntimeStatus.COMPLETED
            return result

        def retrieve_result(self, execution):
            if execution.external_id == "external-1":
                raise RuntimeError("worker exhausted its attempts")
            return super().retrieve_result(execution)

    runtime = FailingThenOwner()
    store = FileProjectOrchestrationCheckpointStore(project_root=tmp_path)
    takeover = GovernedTakeoverStore(project_root=tmp_path)
    runner = RunContinuousProjectOrchestration(
        runtime=runtime, claim_registry=InMemoryClaimRegistry(),
        planner=Plan(), skill_profiles=(), checkpoint_store=store,
    )
    result = runner.execute(ProjectOrchestrationRequest(
        objective="Complete the planned review",
        orchestration_id="orch-policy",
        agent="delegated-worker",
        planner_agent="coordinator",
        max_concurrency=1,
        max_waves=5,
        max_attempts_per_work_unit=1,
        max_strategies_per_work_unit=1,
        recovery_loop_mode=RecoveryLoopMode.ENABLED,
        acceptance_mode=AcceptanceMode.STRICT,
    ))
    assert result.status is ProjectRunStatus.COMPLETED
    assert [task.configuration.agent for task in runtime.tasks] == [
        "delegated-worker", "coordinator"
    ]
    assert takeover.current("orch-policy", "wu-1")["actor"] == (
        "adaptive-autonomous-recovery-policy"
    )
    assert takeover.current("orch-policy", "wu-1")["state"] == "COMPLETED"


def run_equilibrio(tmp_path, failures=0, approve=True, count=1, error=None, slots=3):
    from application.equilibrio import APPROVAL, REVIEW
    from application.execution_profiles import get_profile

    class Scripted(Runtime):
        def retrieve_result(self, execution):
            index = int(execution.external_id.split("-")[1])
            if index <= failures:
                if error: raise error
                raise RuntimeError("worker exhausted its attempts")
            result = AgentRuntimeResult(
                execution=replace(execution, status=AgentRuntimeStatus.COMPLETED),
                raw_result={"output": "Inspected.\nADAPTIVE_WORK_STATUS: COMPLETE\n"
                             "ADAPTIVE_BLOCKER_TYPE: NONE\nADAPTIVE_UNMET_CRITERIA: NONE"},
            )
            if approve and self.tasks[index-1].work_unit_id == REVIEW:
                result.raw_result["output"] += "\n" + APPROVAL
            return result

    runtime = Scripted()
    store = FileProjectOrchestrationCheckpointStore(project_root=tmp_path)
    runner = RunContinuousProjectOrchestration(
        runtime=runtime, claim_registry=InMemoryClaimRegistry(),
        planner=Plan(), skill_profiles=(), checkpoint_store=store,
    )
    plan = ProjectExecutionPlan(summary="test", work_units=tuple(
        PlannedWorkUnit(id=f"wu-{i}", objective="Inspect code") for i in range(count)))
    result = runner.execute(ProjectOrchestrationRequest(
        objective="Complete the planned review", orchestration_id="balanced",
        agent="worker", planner_agent="coordinator", plan=plan,
        max_concurrency=slots, max_waves=16, max_replans=0,
        max_attempts_per_work_unit=1, max_strategies_per_work_unit=1,
        execution_profile_snapshot=get_profile("equilibrio").to_dict(),
        recovery_loop_mode=RecoveryLoopMode.ENABLED, acceptance_mode=AcceptanceMode.STRICT,
    ))
    return result, runtime.tasks


def test_equilibrio_specialist_then_direct_then_review(tmp_path):
    result, tasks = run_equilibrio(tmp_path, failures=2)
    assert [(t.configuration.agent, t.configuration.thinking) for t in tasks] == [
        ("worker", "low"), ("worker", "medium"), ("coordinator", "medium"),
        ("worker", "medium"),
    ]
    assert result.status is ProjectRunStatus.COMPLETED


def test_equilibrio_no_implicit_approval(tmp_path):
    result, tasks = run_equilibrio(tmp_path, failures=1, approve=False)
    assert tasks[-1].work_unit_id == "adaptive-final-review"
    assert result.status is not ProjectRunStatus.COMPLETED


def test_equilibrio_three_slots_then_replenish(tmp_path):
    result, tasks = run_equilibrio(tmp_path, count=10)
    assert result.status is ProjectRunStatus.COMPLETED
    assert len(tasks) == 11
    assert tasks[-1].work_unit_id == "adaptive-final-review"
    assert max(len(w.selected_work_unit_ids) for w in result.waves) == 3
    assert all(t.configuration.thinking == "low" for t in tasks[:-1])


def test_equilibrio_openclaw_dispatch(tmp_path, monkeypatch):
    from application.execution_profiles import get_profile
    from infrastructure.openclaw_adapter import OpenClawAdapter

    monkeypatch.setenv("ADAPTIVE_OPENAI_OAUTH_PROFILE", "openai:oauth-test")
    profile = get_profile("equilibrio")
    assert profile.routing_policy("planner").pinned_thinking == "low"
    assert (profile.max_concurrency, profile.worker_stall_overflow_slots) == (3, 0)
    _, tasks = run_equilibrio(tmp_path, failures=2)
    sent = []

    class Client:
        def submit(self, payload):
            sent.append(payload["configuration"])
            return str(len(sent))

    adapter = OpenClawAdapter(Client(), equilibrio=True, owner_agent="coordinator",
                              model_routing_policy=profile.routing_policy("worker"),
                              audit_log=[])
    for task in tasks:
        adapter.submit(replace(task, configuration=replace(task.configuration, thinking="high")))
    assert [c["thinking"] for c in sent] == ["low", "medium", "medium", "medium"]
    for config in sent:
        assert config["model"] == "openai/gpt-6.3-astra"
        assert "adaptive-speed:standard" in config["policy_constraints"]
        assert "adaptive-profile-quota-fallback-models:none" in config["policy_constraints"]


def test_equilibrio_direct_failure_does_not_recurse(tmp_path):
    result, tasks = run_equilibrio(tmp_path, failures=3)
    assert result.status is not ProjectRunStatus.COMPLETED
    assert [t.configuration.agent for t in tasks] == ["worker", "worker", "coordinator"]


def test_managed_reviewer_and_serial_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv("ADAPTIVE_REVIEW_AGENT", "reviewer")
    result, tasks = run_equilibrio(tmp_path, count=4, slots=1)
    assert result.status is ProjectRunStatus.COMPLETED
    assert result.max_parallelism_observed == 1
    assert [task.configuration.agent for task in tasks] == ["worker"] * 4 + ["reviewer"]


def test_network_error_does_not_trigger_owner_takeover(tmp_path):
    result, tasks = run_equilibrio(tmp_path, failures=1, error=ConnectionError("offline"))
    assert len(tasks) == 1
    assert result.status is ProjectRunStatus.PAUSED
