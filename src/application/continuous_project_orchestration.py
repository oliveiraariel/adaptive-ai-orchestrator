from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy
import json
from dataclasses import replace
import os
import time
from typing import Callable, Sequence
from uuid import uuid4

from application import equilibrio as eq
from application.agent_runtime import AgentRuntimeResult, AgentRuntimeStatus
from application.engineering import Baseline
from application.governed_takeover import GovernedTakeoverStore
from application.execution_liveness import ExecutionLivenessTimeout
from application.completion_integrity import parse_worker_completion
from application.project_orchestration_checkpoint import ProjectOrchestrationCheckpointStore
from application.observability import NullObservabilitySink, ObservabilitySink
from application.execution_coordinator import (
    DispatchFrontierRequest,
    DispatchOutcome,
    DispatchStatus,
    ExecutionCoordinator,
    WorkAssignment,
)
from application.run_project_orchestration import (
    AcceptanceMode,
    ConcurrencyMode,
    RecoveryLoopMode,
    ParallelWaveRecord,
    ProjectOrchestrationError,
    RecoveryPlanTopologyError,
    ProjectOrchestrationRequest,
    ProjectOrchestrationResult,
    ProjectRunStatus,
    RunProjectOrchestration,
    WorkUnitExecutionRecord,
)
from application.investigation_strategy import RecoveryStrategyError
from application.run_orchestration import RunOrchestrationError
from application.runtime_project_planner import ProjectPlanningError, ProjectPlanningRequest
from application.skill_resolution import SkillResolutionError
from domain.dependency import Dependency, DependencyStatus
from domain.investigation import RecoveryDisposition
from domain.release_delivery import (
    release_delivery_required,
    release_delivery_work_unit_ids,
    validate_release_delivery,
)
from domain.evaluation import EvaluationVerdict
from domain.execution_policy import AutonomyClass, ExecutionPolicy
from domain.project_execution_plan import (
    PlannedDependency,
    PlannedWorkUnit,
    ProjectExecutionPlan,
)
from domain.work_unit import WorkUnit, WorkUnitKind, WorkUnitState


class RunContinuousProjectOrchestration(RunProjectOrchestration):
    """Continuously execute the safe ready frontier with bounded concurrency.

    The scheduler keeps up to ``max_concurrency`` independent runtime sessions
    active. As soon as one result is available it is evaluated and finalized;
    newly-unblocked work can consume the free slot while unrelated workers keep
    running. ``ParallelWaveRecord`` is retained as a compatibility data type, but
    each record represents one dispatch generation rather than a barrier.

    Replanning is intentionally conservative: once a worker requests bounded
    replanning, no new workers are launched until already-active work drains.
    This avoids exceeding the project concurrency budget with the planner itself
    and prevents graph mutation underneath in-flight work.
    """

    def __init__(
        self,
        *args,
        checkpoint_store: ProjectOrchestrationCheckpointStore | None = None,
        on_quiescent: Callable[[str], None] | None = None,
        on_terminalized: Callable[[str], None] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._checkpoint_store = checkpoint_store
        # The scheduler deliberately depends only on this narrow callback.  The
        # filesystem control-plane implementation is infrastructure owned by
        # the CLI, not a dependency of the application scheduler.
        self._on_quiescent = on_quiescent
        self._on_terminalized = on_terminalized

    def execute(
        self,
        request: ProjectOrchestrationRequest,
        *,
        observability: ObservabilitySink | None = None,
    ) -> ProjectOrchestrationResult:
        return self._execute(request, observability=observability, checkpoint=None)

    def execute_reserved(
        self,
        request: ProjectOrchestrationRequest,
        *,
        observability: ObservabilitySink | None = None,
    ) -> ProjectOrchestrationResult:
        """Begin a pre-admitted project without clearing cooperative PAUSED intent.

        The CLI persists the reservation while holding the project admission
        lock. This method does not overwrite that snapshot or implicitly
        reactivate the controller (unlike an explicit resume-project action).
        """
        if self._checkpoint_store is None or not request.orchestration_id:
            raise ProjectOrchestrationError(
                "Reserved execution requires a checkpoint store and orchestration id."
            )
        checkpoint = self._checkpoint_store.load(request.orchestration_id)
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("phase") != "ADMITTED"
            or checkpoint.get("terminal") is True
            or "plan" in checkpoint
            or checkpoint.get("request") != json.loads(
                json.dumps(self._request_to_payload(request))
            )
        ):
            raise ProjectOrchestrationError(
                "Durable admission reservation is missing or mismatches the request."
            )
        return self._execute(request, observability=observability, checkpoint=checkpoint)

    def resume(
        self,
        orchestration_id: str,
        *,
        observability: ObservabilitySink | None = None,
        recovery_loop_mode: RecoveryLoopMode | None = None,
        acceptance_mode: AcceptanceMode | None = None,
    ) -> ProjectOrchestrationResult:
        if self._checkpoint_store is None:
            raise ProjectOrchestrationError(
                "Project resume requires a durable checkpoint store."
            )
        checkpoint = self._checkpoint_store.load(orchestration_id)
        if checkpoint is None:
            raise ProjectOrchestrationError(
                f"No project checkpoint exists for orchestration '{orchestration_id}'."
            )
        request = self._request_from_checkpoint(checkpoint)
        if recovery_loop_mode is not None or acceptance_mode is not None:
            request = replace(
                request,
                recovery_loop_mode=(recovery_loop_mode or request.recovery_loop_mode),
                acceptance_mode=(acceptance_mode or request.acceptance_mode),
            )
            checkpoint["request"] = self._request_to_payload(request)
        if checkpoint.get("desired_state") == "PAUSED":
            checkpoint["desired_state"] = "RUNNING"
        self._checkpoint_store.save(orchestration_id, checkpoint)
        return self._execute(
            request,
            observability=observability,
            checkpoint=checkpoint,
        )

    def _execute(
        self,
        request: ProjectOrchestrationRequest,
        *,
        observability: ObservabilitySink | None,
        checkpoint: dict | None,
    ) -> ProjectOrchestrationResult:
        observability = observability or NullObservabilitySink()
        orchestration_id = request.orchestration_id or uuid4().hex
        try:
            baseline = Baseline.load(getattr(self._checkpoint_store, "project_root", None))
        except (ValueError, RuntimeError, OSError) as exc:
            raise ProjectOrchestrationError(f"Engineering baseline invalid: {exc}") from exc
        revision = baseline.revision if baseline else None
        if (checkpoint and ("plan" in checkpoint or "engineering" in checkpoint)
                and checkpoint.get("engineering", {}).get("revision") != revision):
            raise ProjectOrchestrationError("Engineering baseline changed. Review and start a fresh run.")
        if baseline and baseline.instruction not in request.context:
            request = replace(request, context=(*request.context, baseline.instruction))
        balanced = (request.execution_profile_snapshot or {}).get("name") == "equilibrio"
        if balanced:
            if getattr(self._checkpoint_store, "project_root", None) is None:
                raise ProjectOrchestrationError("Equilibrio requires a persistent project store")
            if not request.planner_agent or request.planner_agent == request.agent:
                raise ProjectOrchestrationError("Equilibrio requires distinct owner and worker")
            request = replace(request, max_concurrency=min(3, request.max_concurrency),
                              worker_stall_overflow_slots=0)
        planning_request = ProjectPlanningRequest(
            objective=request.objective,
            scope=request.scope,
            context=request.context,
            constraints=request.constraints,
            agent=request.planner_agent or request.agent,
            max_work_units=request.max_work_units,
            max_concurrency=request.max_concurrency,
        )
        admission_only = (
            checkpoint is not None
            and checkpoint.get("phase") == "ADMITTED"
            and "plan" not in checkpoint
        )
        if checkpoint is None:
            self._save_admission_checkpoint(
                orchestration_id=orchestration_id,
                request=request,
            )
            observability.emit(
                "orchestration_admitted",
                orchestration_id=orchestration_id,
                phase="ADMITTED",
                mode="project",
            )
        observability.emit(
            "orchestration_started",
            orchestration_id=orchestration_id,
            recovered=checkpoint is not None,
            **(baseline.telemetry() if baseline else {}),
            phase="ADMITTED" if admission_only else "EXECUTION",
            mode="project",
        )
        plan = request.plan or self._planner.plan(planning_request)
        delivery_count = sum(1 for unit in plan.work_units if not balanced or unit.id != eq.REVIEW)
        if delivery_count > request.max_work_units:
            raise ProjectOrchestrationError(
                f"Plan contains {delivery_count} Work Units; "
                f"limit is {request.max_work_units}."
            )

        if balanced:
            plan = eq.with_review(plan)
        specs = {spec.id: spec for spec in plan.work_units}
        release_unit_ids = release_delivery_work_unit_ids(
            work_units=plan.work_units, constraints=request.constraints
        )
        if (
            release_delivery_required(
                objective=request.objective,
                scope=request.scope,
                context=request.context,
                constraints=request.constraints,
            )
            and not release_unit_ids
        ):
            raise ProjectOrchestrationError(
                "Release objective requires a dedicated delivery Work Unit; "
                "checkpoint plan is missing the release obligation."
            )
        work_units = {
            spec.id: self._instantiate_work_unit(spec) for spec in plan.work_units
        }
        dependencies = [self._instantiate_dependency(item) for item in plan.dependencies]

        if checkpoint is None or admission_only:
            for spec in plan.work_units:
                observability.emit(
                    "work_unit_created", orchestration_id=orchestration_id,
                    work_unit_id=spec.id, role=spec.role,
                    skills=list(spec.requested_skills), status="WAITING",
                )
            attempts = {work_unit_id: 0 for work_unit_id in work_units}
            strategy_generations = {work_unit_id: 1 for work_unit_id in work_units}
            outputs: dict[str, str] = {}
            output_refs: dict[str, str] = {}
            revision_feedback: dict[str, str] = {}
            records: list[WorkUnitExecutionRecord] = []
            dispatch_records: list[ParallelWaveRecord] = []
            max_parallelism_observed = 0
            replan_count = 0
            dispatch_generation = 0
            pending_replan = False
            replan_feedback = ""
            recovery_epoch_counts = {work_unit_id: 0 for work_unit_id in work_units}
            recovery_replans_in_epoch = {work_unit_id: 0 for work_unit_id in work_units}
            recovery_no_progress_counts = {
                work_unit_id: 0 for work_unit_id in work_units
            }
            recovery_guidance: dict[str, str] = {}
            recovered_active: list[dict] = []
        else:
            self._restore_work_unit_states(work_units, checkpoint)
            self._restore_dependency_states(dependencies, checkpoint)
            attempts = self._restore_int_map(
                checkpoint, "attempts", tuple(work_units)
            )
            strategy_generations = self._restore_strategy_generations(
                checkpoint, tuple(work_units)
            )
            outputs = self._restore_str_map(checkpoint, "outputs")
            output_refs = self._restore_str_map(checkpoint, "output_refs")
            revision_feedback = self._restore_str_map(
                checkpoint, "revision_feedback"
            )
            records = [
                self._record_from_payload(item)
                for item in self._require_list(checkpoint, "records")
            ]
            dispatch_records = [
                self._wave_from_payload(item)
                for item in self._require_list(checkpoint, "dispatch_records")
            ]
            max_parallelism_observed = self._require_nonnegative_int(
                checkpoint, "max_parallelism_observed"
            )
            replan_count = self._require_nonnegative_int(
                checkpoint, "replan_count"
            )
            dispatch_generation = self._require_nonnegative_int(
                checkpoint, "dispatch_generation"
            )
            pending_replan = bool(checkpoint.get("pending_replan", False))
            replan_feedback = str(checkpoint.get("replan_feedback") or "")
            recovery_epoch_counts = self._restore_optional_int_map(
                checkpoint, "recovery_epoch_counts", tuple(work_units), default=0
            )
            recovery_replans_in_epoch = self._restore_optional_int_map(
                checkpoint, "recovery_replans_in_epoch", tuple(work_units), default=0
            )
            recovery_no_progress_counts = self._restore_optional_int_map(
                checkpoint,
                "recovery_no_progress_counts",
                tuple(work_units),
                default=0,
            )
            recovery_guidance = self._restore_str_map_optional(
                checkpoint, "recovery_guidance"
            )
            recovered_active = self._require_list(
                checkpoint, "active_executions"
            )

        skill_sets, skill_resolution_failures = (
            self._preflight_skill_sets_progressive(specs, request.agent)
        )
        for work_unit_id, reason in skill_resolution_failures.items():
            if work_units[work_unit_id].state in {
                WorkUnitState.COMPLETED,
                WorkUnitState.CANCELLED,
                WorkUnitState.BLOCKED,
            }:
                continue
            work_units[work_unit_id].mark_blocked()
            records.append(
                WorkUnitExecutionRecord(
                    work_unit_id=work_unit_id,
                    role=specs[work_unit_id].role,
                    wave=dispatch_generation + 1,
                    attempt=attempts[work_unit_id],
                    status=WorkUnitState.BLOCKED.value,
                    skills=(),
                    verdict=EvaluationVerdict.BLOCKED.value,
                    reason=f"skill-resolution:{reason}",
                    strategy=strategy_generations[work_unit_id],
                )
            )
            observability.emit(
                "work_unit_status_changed",
                orchestration_id=orchestration_id,
                work_unit_id=work_unit_id,
                role=specs[work_unit_id].role,
                status="BLOCKED",
                verdict="BLOCKED",
                reason=f"skill-resolution:{reason}",
            )
        self._validate_graph(request, work_units, dependencies)

        if checkpoint is not None and checkpoint.get("terminal") is True:
            return self._result_from_state(
                orchestration_id=orchestration_id,
                plan=plan,
                work_units=work_units,
                records=records,
                dispatch_records=dispatch_records,
                max_parallelism_observed=max_parallelism_observed,
                replan_count=replan_count,
            )

        active: dict[
            Future[AgentRuntimeResult],
            tuple[DispatchOutcome, int],
        ] = {}
        active_by_id: dict[str, DispatchOutcome] = {}
        active_started_at: dict[str, float] = {}
        soft_stalled_ids: set[str] = set()
        stall_notified_ids: set[str] = set()
        last_effective_concurrency_limit: int | None = None
        recovery_yield_requested = False
        recovery_yield_reason = ""
        quota_halted = False
        infrastructure_halted = False
        last_productive_activity_at = time.monotonic()
        takeovers = (
            GovernedTakeoverStore(project_root=self._checkpoint_store.project_root)
            if self._checkpoint_store is not None
            and getattr(self._checkpoint_store, "project_root", None) is not None
            else None
        )

        def _maybe_request_auto_owner_takeover(work_unit_id: str) -> None:
            # AUTONOMOUS project authority permits direct coordinator execution
            # after strategy exhaustion; explicit owner requests bypass this
            # heuristic. Human-approval-required projects never auto-escalate.
            profile_snapshot = request.execution_profile_snapshot
            if isinstance(profile_snapshot, dict) and profile_snapshot.get("name") != "original":
                allow_direct = profile_snapshot.get("quality_direct_fallback", False) is True
            else:
                allow_direct = os.environ.get(
                    "ADAPTIVE_AUTO_DIRECT_TAKEOVER_ON_EXHAUSTION", "1"
                ).strip().casefold() in {"1", "true", "yes", "on"}
            if (
                takeovers is None
                or not allow_direct
                or request.execution_policy.autonomy
                not in {AutonomyClass.AUTONOMOUS, AutonomyClass.AUTONOMOUS_WITH_REVIEW}
                or not request.planner_agent
                or request.planner_agent == request.agent
                or work_units[work_unit_id].state is not WorkUnitState.RECOVERY_REQUIRED
                or (balanced and work_unit_id == eq.REVIEW)
            ):
                return
            previous = takeovers.current(orchestration_id, work_unit_id)
            if previous and not (balanced and eq.specialist(previous)):
                return
            if balanced and not previous:
                takeovers.request(
                    orchestration_id=orchestration_id, work_unit_id=work_unit_id,
                    mode="replacement", actor=eq.SPECIALIST,
                    reason="One specialist attempt after worker exhaustion.",
                )
                return
            takeovers.request(
                orchestration_id=orchestration_id,
                work_unit_id=work_unit_id,
                mode="direct",
                owner_agent=request.planner_agent,
                actor="adaptive-autonomous-recovery-policy",
                reason="Bounded worker strategy exhausted; owner continuation is permitted.",
            )
        def attempt_limit(uid):
            if balanced and takeovers is not None:
                intent = takeovers.current(orchestration_id, uid)
                if eq.specialist(intent) or (intent and intent["mode"] == "direct"):
                    return 1
            return request.max_attempts_per_work_unit

        def persist(*, terminal: bool = False) -> None:
            self._save_checkpoint(
                orchestration_id=orchestration_id,
                request=request,
                plan=plan,
                work_units=work_units,
                dependencies=dependencies,
                attempts=attempts,
                strategy_generations=strategy_generations,
                outputs=outputs,
                output_refs=output_refs,
                revision_feedback=revision_feedback,
                records=records,
                dispatch_records=dispatch_records,
                max_parallelism_observed=max_parallelism_observed,
                replan_count=replan_count,
                dispatch_generation=dispatch_generation,
                pending_replan=pending_replan,
                replan_feedback=replan_feedback,
                recovery_epoch_counts=recovery_epoch_counts,
                recovery_replans_in_epoch=recovery_replans_in_epoch,
                recovery_no_progress_counts=recovery_no_progress_counts,
                recovery_guidance=recovery_guidance,
                active=tuple(active.values()),
                active_started_at=active_started_at,
                terminal=terminal,
                engineering_status={
                    "revision": revision,
                    "project_id": baseline.project_id,
                    "activities_by_unit": {
                        key: sorted(set(baseline.activity_ids).intersection(spec.inputs))
                        for key, spec in specs.items()
                    },
                    "phase": baseline.phase,
                    "interview_total": baseline.interview_total,
                    "interview_resolved": baseline.interview_resolved,
                    "criteria_by_unit": {
                        key: sorted(baseline.criteria.intersection(spec.inputs))
                        for key, spec in specs.items()
                    },
                } if baseline else None,
                force_pause=quota_halted or infrastructure_halted,
            )

        def engineering_blocked(unit_id: str) -> bool:
            if baseline is None:
                return False
            try:
                baseline.check(specs[unit_id], request.constraints)
                return False
            except (ValueError, RuntimeError, OSError) as exc:
                reason = f"engineering-gate: {exc}"
            work_units[unit_id].mark_blocked()
            records.append(WorkUnitExecutionRecord(
                work_unit_id=unit_id, role=specs[unit_id].role,
                wave=dispatch_generation, attempt=attempts[unit_id],
                status=WorkUnitState.BLOCKED.value,
                skills=skill_sets.get(unit_id, ()),
                verdict=EvaluationVerdict.BLOCKED.value, reason=reason,
                strategy=strategy_generations[unit_id],
            ))
            observability.emit(
                "work_unit_status_changed", orchestration_id=orchestration_id,
                work_unit_id=unit_id, role=specs[unit_id].role,
                status="BLOCKED", verdict="BLOCKED", reason=reason,
            )
            return True

        def _reconcile_existing_authoritative_completion(
            work_unit_id: str,
        ) -> bool:
            if (
                baseline is not None
                or not request.pragmatic_low_criticality_acceptance
                or request.execution_policy.require_independent_review
                or specs[work_unit_id].criticality != 0
                or work_units[work_unit_id].state
                is not WorkUnitState.RECOVERY_REQUIRED
            ):
                return False

            candidate: WorkUnitExecutionRecord | None = None
            for previous in reversed(records):
                if previous.work_unit_id != work_unit_id:
                    continue
                if (
                    previous.runtime_status != "COMPLETED"
                    or not previous.result_authoritative
                    or not previous.result_ref
                ):
                    continue
                completion = parse_worker_completion(previous.output or "")
                if not completion.is_terminal_success:
                    continue
                candidate = previous
                break
            if candidate is None:
                return False

            delivery_check = None
            if work_unit_id in release_unit_ids:
                delivery_check = validate_release_delivery(
                    raw_result=(
                        {"release_manifest": candidate.release_manifest_path}
                        if candidate.release_manifest_path
                        else {}
                    ),
                    output=candidate.output or "",
                )
                if not delivery_check.valid:
                    observability.emit(
                        "work_unit_reconciliation_rejected",
                        orchestration_id=orchestration_id,
                        work_unit_id=work_unit_id,
                        status=WorkUnitState.RECOVERY_REQUIRED.value,
                        verdict="RETURNED",
                        reason=f"release-delivery-required:{delivery_check.reason}",
                        result_ref=candidate.result_ref,
                    )
                    return False

            work_units[work_unit_id].complete_by_reconciliation()
            for dependency in dependencies:
                if dependency.source_id == work_unit_id:
                    dependency.satisfy()
            if candidate.output:
                outputs[work_unit_id] = candidate.output
            if candidate.result_ref:
                output_refs[work_unit_id] = candidate.result_ref
            revision_feedback.pop(work_unit_id, None)
            recovery_guidance.pop(work_unit_id, None)
            recovery_replans_in_epoch[work_unit_id] = 0
            recovery_no_progress_counts[work_unit_id] = 0
            records.append(
                WorkUnitExecutionRecord(
                    work_unit_id=work_unit_id,
                    role=specs[work_unit_id].role,
                    wave=dispatch_generation + 1,
                    attempt=attempts[work_unit_id],
                    status=WorkUnitState.COMPLETED.value,
                    skills=skill_sets[work_unit_id],
                    execution_id=None,
                    external_id=None,
                    runtime_status=None,
                    verdict=EvaluationVerdict.ACCEPTED.value,
                    output=(
                        "Recovered from prior authoritative COMPLETE evidence. "
                        f"Source result: {candidate.result_ref}"
                    ),
                    result_ref=candidate.result_ref,
                    result_authoritative=True,
                    release_manifest_path=(
                        delivery_check.manifest_path if delivery_check is not None
                        else None
                    ),
                    release_artifact_path=(
                        delivery_check.artifact_path if delivery_check is not None
                        else None
                    ),
                    release_report_path=(
                        delivery_check.report_path if delivery_check is not None
                        else None
                    ),
                    release_version=(
                        delivery_check.version if delivery_check is not None
                        else None
                    ),
                    release_size_bytes=(
                        delivery_check.size_bytes if delivery_check is not None
                        else None
                    ),
                    release_sha256=(
                        delivery_check.sha256 if delivery_check is not None
                        else None
                    ),
                    reason="recovery-evidence-reconciled",
                    strategy=strategy_generations[work_unit_id],
                )
            )
            observability.emit(
                "work_unit_reconciled",
                orchestration_id=orchestration_id,
                work_unit_id=work_unit_id,
                status="COMPLETED",
                verdict="ACCEPTED",
                reason="existing-authoritative-complete-evidence",
                result_ref=candidate.result_ref,
            )
            return True

        def _retry_or_suspend_recovery(
            work_unit_id: str,
            *,
            reason: str,
            guidance: str = "",
            suspend_now: bool = False,
        ) -> str:
            recovery_no_progress_counts[work_unit_id] += 1
            stalled = recovery_no_progress_counts[work_unit_id]
            should_suspend = (
                suspend_now
                or stalled >= request.max_stalled_recovery_cycles
            )
            recovery_guidance.pop(work_unit_id, None)
            recovery_replans_in_epoch[work_unit_id] = 0

            if should_suspend:
                work_units[work_unit_id].mark_blocked()
                records.append(
                    WorkUnitExecutionRecord(
                        work_unit_id=work_unit_id,
                        role=specs[work_unit_id].role,
                        wave=dispatch_generation + 1,
                        attempt=attempts[work_unit_id],
                        status=WorkUnitState.BLOCKED.value,
                        skills=skill_sets[work_unit_id],
                        verdict=EvaluationVerdict.BLOCKED.value,
                        output=guidance.strip(),
                        reason=(
                            "recovery-suspended:"
                            f"{stalled}:{reason}"
                        ),
                        strategy=strategy_generations[work_unit_id],
                    )
                )
                observability.emit(
                    "work_unit_recovery_suspended",
                    orchestration_id=orchestration_id,
                    work_unit_id=work_unit_id,
                    status="BLOCKED",
                    stalled_recovery_cycles=stalled,
                    reason=reason,
                )
                return "SUSPENDED"

            work_units[work_unit_id].resume_after_recovery()
            attempts[work_unit_id] = 0
            strategy_generations[work_unit_id] = 1
            retry_feedback = (
                "Adaptive recovery could not justify blocking the whole project. "
                "Retry this same Work Unit with a materially different approach, "
                "preserve valid WIP/evidence, and focus only on its own acceptance "
                "surface."
            )
            if guidance.strip():
                retry_feedback += "\n" + guidance.strip()
            if reason.strip():
                retry_feedback += "\nRecovery reason: " + reason.strip()
            revision_feedback[work_unit_id] = retry_feedback
            records.append(
                WorkUnitExecutionRecord(
                    work_unit_id=work_unit_id,
                    role=specs[work_unit_id].role,
                    wave=dispatch_generation + 1,
                    attempt=attempts[work_unit_id],
                    status=WorkUnitState.REVISION_REQUIRED.value,
                    skills=skill_sets[work_unit_id],
                    verdict=EvaluationVerdict.RETURNED.value,
                    reason=(
                        "recovery-fallback-retry:"
                        f"{stalled}:{reason}"
                    ),
                    strategy=strategy_generations[work_unit_id],
                )
            )
            observability.emit(
                "work_unit_recovery_retry",
                orchestration_id=orchestration_id,
                work_unit_id=work_unit_id,
                status="REVISION_REQUIRED",
                stalled_recovery_cycles=stalled,
                reason=reason,
            )
            return "RETRY"

        if checkpoint is None or admission_only:
            persist()

        executor_capacity = self._executor_capacity(request)
        with ThreadPoolExecutor(max_workers=executor_capacity) as executor:
            if checkpoint is not None:
                for item in recovered_active:
                    work_unit_id = self._require_str(item, "work_unit_id")
                    if work_unit_id not in work_units:
                        raise ProjectOrchestrationError(
                            f"Recovered execution references unknown Work Unit '{work_unit_id}'."
                        )
                    if work_units[work_unit_id].state is not WorkUnitState.RUNNING:
                        raise ProjectOrchestrationError(
                            f"Recovered active Work Unit '{work_unit_id}' is not RUNNING."
                        )
                    external_id = self._require_str(item, "external_id")
                    expected_execution_id = self._require_str(item, "execution_id")
                    generation = self._require_nonnegative_int(item, "generation")
                    execution = self._runtime.recover_execution(external_id)
                    if execution.id != expected_execution_id:
                        raise ProjectOrchestrationError(
                            "Recovered runtime execution identity mismatch for "
                            f"Work Unit '{work_unit_id}'."
                        )
                    claim = self._claims.acquire(
                        work_unit_id=work_unit_id,
                        claimant_id=f"project:{orchestration_id}:recovery",
                    )
                    if claim is None:
                        raise ProjectOrchestrationError(
                            f"Recovered Work Unit '{work_unit_id}' is already claimed."
                        )
                    bound_claim = self._claims.bind_execution(
                        claim,
                        execution_id=execution.id,
                    )
                    outcome = DispatchOutcome(
                        work_unit_id=work_unit_id,
                        status=DispatchStatus.DISPATCHED,
                        reason="recovered-existing-execution",
                        execution=execution,
                        claim=bound_claim,
                    )
                    future = executor.submit(
                        self._runtime.retrieve_result,
                        execution,
                    )
                    active[future] = (outcome, generation)
                    active_by_id[work_unit_id] = outcome
                    started_at_raw = item.get("started_at")
                    active_started_at[work_unit_id] = (
                        float(started_at_raw)
                        if isinstance(started_at_raw, (int, float))
                        else time.time()
                    )
                    observability.emit(
                        "worker_recovered",
                        orchestration_id=orchestration_id,
                        work_unit_id=work_unit_id,
                        execution_id=execution.id,
                        external_id=execution.external_id,
                        attempt=attempts[work_unit_id],
                        wave=generation,
                        status="RECOVERED",
                    )
                running_without_execution = [
                    work_unit_id
                    for work_unit_id, work_unit in work_units.items()
                    if work_unit.state is WorkUnitState.RUNNING
                    and work_unit_id not in active_by_id
                ]
                if running_without_execution:
                    raise ProjectOrchestrationError(
                        "Checkpoint contains RUNNING Work Units without persisted "
                        "execution identities: "
                        + ", ".join(sorted(running_without_execution))
                    )
                persist()
            while True:
                # The controlling scheduler is the only writer of runtime/WU
                # ownership. A CLI/user writes a durable intent, never changes
                # active_executions or claims behind the controller's back.
                if takeovers is not None:
                    takeover_state = takeovers.load(orchestration_id)
                    for intent in (
                        takeover_state.get("requests", ())
                        if isinstance(takeover_state, dict) else ()
                    ):
                        if intent.get("state") not in {"REQUESTED", "QUIESCING"}:
                            continue
                        work_unit_id = intent.get("work_unit_id")
                        if work_unit_id not in work_units:
                            takeovers.transition(
                                orchestration_id, intent["id"], state="FAILED",
                                detail="Work Unit not found in active graph",
                            )
                            continue
                        if balanced and work_unit_id == eq.REVIEW:
                            takeovers.transition(orchestration_id, intent["id"], state="FAILED",
                                                 detail="Final review must remain independent")
                            continue
                        wu = work_units[work_unit_id]
                        if intent.get("state") == "REQUESTED":
                            takeovers.transition(
                                orchestration_id, intent["id"], state="QUIESCING",
                                detail="Controller acknowledged the authorized request",
                            )
                            observability.emit(
                                "governed_takeover_requested",
                                orchestration_id=orchestration_id,
                                work_unit_id=work_unit_id, mode=intent["mode"],
                                actor=intent["actor"], status="REQUESTED",
                            )
                        if wu.state in {WorkUnitState.COMPLETED, WorkUnitState.CANCELLED}:
                            takeovers.transition(
                                orchestration_id, intent["id"], state="SUPERSEDED",
                                detail="Work Unit already terminal; accepted evidence preserved",
                            )
                            continue

                        active_outcome = active_by_id.get(work_unit_id)
                        if active_outcome is not None:
                            assert active_outcome.execution is not None
                            try:
                                status = self._runtime.get_status(active_outcome.execution)
                            except Exception as exc:
                                takeovers.transition(
                                    orchestration_id, intent["id"],
                                    state="QUIESCING",
                                    detail="Runtime status unconfirmed: " + type(exc).__name__,
                                )
                                continue
                            if status is AgentRuntimeStatus.COMPLETED:
                                # Drain and evaluate an already completed worker
                                # rather than cancel a valid final publication.
                                continue
                            if status not in {
                                AgentRuntimeStatus.CANCELLED, AgentRuntimeStatus.FAILED,
                            }:
                                try:
                                    self._runtime.cancel(active_outcome.execution)
                                    status = self._runtime.get_status(active_outcome.execution)
                                except Exception as exc:
                                    takeovers.transition(
                                        orchestration_id, intent["id"],
                                        state="QUIESCING",
                                        detail="Abort not confirmed: " + type(exc).__name__,
                                    )
                                    continue
                            if status not in {
                                AgentRuntimeStatus.CANCELLED, AgentRuntimeStatus.FAILED,
                            }:
                                takeovers.transition(
                                    orchestration_id, intent["id"], state="QUIESCING",
                                    detail="Waiting for terminal executor status after abort",
                                )
                                continue
                            # Confirmed terminal: remove the old Future from
                            # authoritative processing before releasing its claim.
                            # Any late result from that cancelled attempt cannot
                            # subsequently complete the Work Unit in this controller.
                            for future, (outcome, generation) in tuple(active.items()):
                                if outcome.work_unit_id == work_unit_id:
                                    active.pop(future)
                                    future.cancel()
                                    break
                            active_by_id.pop(work_unit_id, None)
                            active_started_at.pop(work_unit_id, None)
                            soft_stalled_ids.discard(work_unit_id)
                            stall_notified_ids.discard(work_unit_id)
                            if active_outcome.claim is not None:
                                self._claims.release(active_outcome.claim)
                            if wu.state is WorkUnitState.RUNNING:
                                wu.start_evaluation()
                                wu.require_revision()
                            records.append(WorkUnitExecutionRecord(
                                work_unit_id=work_unit_id,
                                role=specs[work_unit_id].role,
                                wave=dispatch_generation,
                                attempt=attempts[work_unit_id],
                                status=wu.state.value,
                                skills=skill_sets[work_unit_id],
                                execution_id=active_outcome.execution.id,
                                external_id=active_outcome.execution.external_id,
                                runtime_status=status.value,
                                verdict="RETURNED",
                                reason="governed-takeover:old-executor-terminated",
                                strategy=strategy_generations[work_unit_id],
                            ))
                        elif wu.state is WorkUnitState.RUNNING:
                            # A stale RUNNING checkpoint is not evidence of
                            # cancellation. The existing recovery path must
                            # reconcile the real execution identity first.
                            takeovers.transition(
                                orchestration_id, intent["id"], state="QUIESCING",
                                detail="RUNNING without confirmed retired execution",
                            )
                            continue

                        if wu.state is WorkUnitState.BLOCKED:
                            wu.mark_ready()
                        elif wu.state is WorkUnitState.RECOVERY_REQUIRED:
                            wu.resume_after_recovery()
                        # A human-authorized strategy change is not constrained
                        # by exhausted previous retry budget; retain the historic
                        # attempt and strategy records for audit.
                        attempts[work_unit_id] = 0
                        strategy_generations[work_unit_id] += 1
                        revision_feedback[work_unit_id] = (
                            (revision_feedback.get(work_unit_id, "")[-2000:] + "\n" if balanced else "")
                            + "GOVERNED TAKEOVER AUTHORIZED by " + str(intent["actor"])
                            + ": " + str(intent["reason"])
                            + ". Preserve accepted results and existing workspace. "
                            + (
                                "Direct owner execution requested."
                                if intent["mode"] == "direct"
                                else "Replacement agent execution requested."
                            )
                        )
                        takeovers.transition(
                            orchestration_id, intent["id"], state="APPLIED",
                            detail="Previous execution quiesced; new governed strategy selected",
                        )
                        pending_replan = any(
                            entry.state is WorkUnitState.RECOVERY_REQUIRED
                            for entry in work_units.values()
                        )
                        observability.emit(
                            "governed_takeover_applied",
                            orchestration_id=orchestration_id,
                            work_unit_id=work_unit_id,
                            mode=intent["mode"], actor=intent["actor"],
                            status="REVISION_REQUIRED",
                        )
                        persist()

                unfinished = self._unfinished(work_units)
                pause_requested = self._pause_requested(orchestration_id) or quota_halted or infrastructure_halted
                if pause_requested and not active:
                    persist(terminal=False)
                    if self._on_quiescent is not None:
                        self._on_quiescent(orchestration_id)
                    observability.emit(
                        "orchestration_paused",
                        orchestration_id=orchestration_id,
                        status="PAUSED",
                        terminal=False,
                        reason=(
                            "infrastructure-unavailable" if infrastructure_halted else
                            "profile-model-capacity-exhausted" if quota_halted else "developer-requested-pause"
                        ),
                    )
                    break

                # Recovery/replan is control-plane work, but it must not
                # globally starve ordinary execution. If an independent Work Unit
                # is already ready, prefer useful functional progress first and
                # return to recovery when the execution lane has no ready work.
                ready_before_control = self._ready_ids(unfinished, dependencies)
                dispatchable_before_control = [
                    work_unit_id
                    for work_unit_id in ready_before_control
                    if work_units[work_unit_id].kind is not WorkUnitKind.HUMAN_ACTION
                ]
                prefer_execution_over_recovery = bool(
                    dispatchable_before_control
                    and not pause_requested
                    and dispatch_generation
                    < self._effective_wave_budget(request, len(work_units))
                )

                # Heartbeat is not progress. When there is actionable work and no
                # worker is active, 30s (configurable) is a watchdog ceiling, not
                # an intentional idle period. The loop immediately continues into
                # dispatch/recovery; the event makes any breach externally visible.
                actionable_without_worker = bool(
                    not active
                    and not pause_requested
                    and (dispatchable_before_control or pending_replan)
                )
                idle_seconds = time.monotonic() - last_productive_activity_at
                if (
                    actionable_without_worker
                    and idle_seconds >= request.max_idle_without_worker_seconds
                ):
                    observability.emit(
                        "orchestration_idle_watchdog_triggered",
                        orchestration_id=orchestration_id,
                        idle_seconds=round(idle_seconds, 3),
                        active_execution_count=0,
                        ready_work_unit_count=len(dispatchable_before_control),
                        pending_replan=pending_replan,
                        recovery_loop_mode=request.recovery_loop_mode.value,
                    )
                    last_productive_activity_at = time.monotonic()

                # A recovery-disabled run never enters strategist/replan churn for
                # returned work. Legacy RECOVERY_REQUIRED state is isolated and
                # independent work is allowed to continue.
                if (
                    request.recovery_loop_mode is RecoveryLoopMode.DISABLED
                    and pending_replan
                    and not active
                ):
                    changed = False
                    for work_unit_id, work_unit in work_units.items():
                        if work_unit.state is not WorkUnitState.RECOVERY_REQUIRED:
                            continue
                        work_unit.mark_blocked()
                        records.append(
                            WorkUnitExecutionRecord(
                                work_unit_id=work_unit_id,
                                role=specs[work_unit_id].role,
                                wave=dispatch_generation + 1,
                                attempt=attempts[work_unit_id],
                                status=WorkUnitState.BLOCKED.value,
                                skills=skill_sets[work_unit_id],
                                verdict=EvaluationVerdict.BLOCKED.value,
                                reason="recovery-loop-disabled:deferred",
                                strategy=strategy_generations[work_unit_id],
                            )
                        )
                        observability.emit(
                            "work_unit_recovery_skipped",
                            orchestration_id=orchestration_id,
                            work_unit_id=work_unit_id,
                            status="BLOCKED",
                            reason="recovery-loop-disabled",
                        )
                        changed = True
                    pending_replan = False
                    if changed:
                        last_productive_activity_at = time.monotonic()
                    persist()
                    continue

                # A replan signal is itself pending orchestration work. Process it
                # before declaring the current graph terminal only when there is
                # no independent functional work ready to run.
                if (
                    pending_replan
                    and not active
                    and not prefer_execution_over_recovery
                ):
                    recovery_before = {
                        work_unit_id
                        for work_unit_id, work_unit in work_units.items()
                        if work_unit.state is WorkUnitState.RECOVERY_REQUIRED
                    }
                    persistent_recovery_active = bool(
                        recovery_before
                        and request.recovery_loop_mode is RecoveryLoopMode.ENABLED
                        and request.persistent_recovery
                        and self._persistent_recovery is not None
                    )

                    if persistent_recovery_active:
                        per_epoch_replan_limit = max(1, request.max_replans)
                        for work_unit_id in sorted(recovery_before):
                            if (
                                recovery_replans_in_epoch[work_unit_id]
                                >= per_epoch_replan_limit
                            ):
                                epoch_feedback = (
                                    "The previous recovery epoch exhausted its "
                                    "bounded replans without material Work Graph "
                                    "progress."
                                )
                                _retry_or_suspend_recovery(
                                    work_unit_id,
                                    reason="replan-epoch-no-progress",
                                    guidance="\n\n".join(
                                        item
                                        for item in (
                                            replan_feedback.strip(),
                                            epoch_feedback,
                                        )
                                        if item
                                    ),
                                )
                                continue

                            if recovery_replans_in_epoch[work_unit_id] != 0:
                                continue
                            if recovery_guidance.get(work_unit_id):
                                continue
                            if (
                                request.max_recovery_epochs > 0
                                and recovery_epoch_counts[work_unit_id]
                                >= request.max_recovery_epochs
                            ):
                                work_units[work_unit_id].mark_blocked()
                                records.append(
                                    WorkUnitExecutionRecord(
                                        work_unit_id=work_unit_id,
                                        role=specs[work_unit_id].role,
                                        wave=dispatch_generation + 1,
                                        attempt=attempts[work_unit_id],
                                        status=WorkUnitState.BLOCKED.value,
                                        skills=skill_sets[work_unit_id],
                                        verdict="BLOCKED",
                                        reason="persistent-recovery:max-epochs-reached",
                                        strategy=strategy_generations[work_unit_id],
                                    )
                                )
                                observability.emit(
                                    "work_unit_status_changed",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    role=specs[work_unit_id].role,
                                    status="BLOCKED",
                                    verdict="BLOCKED",
                                    reason="persistent-recovery:max-epochs-reached",
                                )
                                continue

                            if _reconcile_existing_authoritative_completion(
                                work_unit_id
                            ):
                                continue

                            history = tuple(
                                (
                                    f"attempt={record.attempt}; strategy={record.strategy}; "
                                    f"status={record.status}; verdict={record.verdict or ''}; "
                                    f"reason={record.reason}; "
                                    f"result_ref={record.result_ref or ''}; "
                                    f"output={(record.output or '')[:1200]}"
                                )
                                for record in records
                                if record.work_unit_id == work_unit_id
                            )
                            recovery_state_summary = self._state_summary(
                                work_units, outputs, output_refs
                            )
                            if replan_feedback.strip():
                                recovery_state_summary += (
                                    "\nRECOVERY_REPLAN_HISTORY:\n"
                                    + replan_feedback.strip()
                                )
                            try:
                                cycle = self._persistent_recovery.analyze(
                                    project_objective=request.objective,
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    work_unit_objective=specs[work_unit_id].objective,
                                    state_summary=recovery_state_summary,
                                    project_id=request.project_id,
                                    attempt_history=history,
                                    constraints=request.constraints,
                                    authoritative_decisions=request.context,
                                    agent=(
                                        request.recovery_strategist_agent
                                        or request.planner_agent
                                        or request.agent
                                    ),
                                    failure_class="strategy-exhausted",
                                )
                            except (RecoveryStrategyError, RunOrchestrationError) as exc:
                                failure_reason = (
                                    f"{type(exc).__name__}: "
                                    + " ".join(str(exc).split())[:500]
                                )
                                observability.emit(
                                    "recovery_strategy_failed",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    status="RECOVERY_REQUIRED",
                                    failure_category=type(exc).__name__,
                                    reason=failure_reason,
                                )
                                _retry_or_suspend_recovery(
                                    work_unit_id,
                                    reason="strategist-transient-failure",
                                    guidance=failure_reason,
                                )
                                continue
                            recovery_epoch_counts[work_unit_id] = cycle.recovery_epoch
                            recovery_guidance[work_unit_id] = (
                                cycle.analysis.planner_guidance()
                            )
                            last_productive_activity_at = time.monotonic()
                            observability.emit(
                                "recovery_strategy_analyzed",
                                orchestration_id=orchestration_id,
                                work_unit_id=work_unit_id,
                                incident_id=cycle.incident_id,
                                recovery_epoch=cycle.recovery_epoch,
                                recommended_path_id=cycle.analysis.recommended_path_id,
                                disposition=cycle.analysis.disposition.value,
                                confidence=cycle.analysis.confidence,
                            )
                            disposition = cycle.analysis.disposition
                            human_question = cycle.analysis.human_question.strip()
                            if (
                                request.recovery_human_consultation
                                and human_question
                            ):
                                observability.emit(
                                    "recovery_human_question_requested",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    recovery_epoch=cycle.recovery_epoch,
                                    question=human_question,
                                    suggested_skills=["grill", "grill-me"],
                                    status="WAIT_HUMAN",
                                )
                                _retry_or_suspend_recovery(
                                    work_unit_id,
                                    reason=(
                                        "human-question:"
                                        + " ".join(human_question.split())[:400]
                                    ),
                                    guidance=cycle.analysis.planner_guidance(),
                                    suspend_now=True,
                                )
                                continue
                            if (
                                cycle.analysis.human_decision_required
                                or disposition
                                in {
                                    RecoveryDisposition.WAIT_HUMAN,
                                    RecoveryDisposition.PAUSE,
                                    RecoveryDisposition.NO_NOVEL_PATH,
                                }
                            ):
                                _retry_or_suspend_recovery(
                                    work_unit_id,
                                    reason=(
                                        "human-decision-required"
                                        if cycle.analysis.human_decision_required
                                        else f"strategist:{disposition.value}"
                                    ),
                                    guidance=cycle.analysis.planner_guidance(),
                                    suspend_now=True,
                                )
                                continue

                            if disposition is RecoveryDisposition.RETRY_DIFFERENT_STRATEGY:
                                _retry_or_suspend_recovery(
                                    work_unit_id,
                                    reason="strategist:RETRY_DIFFERENT_STRATEGY",
                                    guidance=cycle.analysis.planner_guidance(),
                                )
                                continue

                            if disposition is RecoveryDisposition.EXTERNAL_RESEARCH:
                                recovery_guidance[work_unit_id] = (
                                    cycle.analysis.planner_guidance()
                                    + "\nMaterialize a bounded RESEARCH prerequisite "
                                    "only if external evidence is truly necessary."
                                )

                        if recovery_yield_requested:
                            for work_unit_id in sorted(recovery_before):
                                if (
                                    work_units[work_unit_id].state
                                    is WorkUnitState.RECOVERY_REQUIRED
                                ):
                                    _retry_or_suspend_recovery(
                                        work_unit_id,
                                        reason=(
                                            recovery_yield_reason
                                            or "defensive-recovery-yield"
                                        ),
                                    )
                            recovery_yield_requested = False
                            recovery_yield_reason = ""

                        recovery_before = {
                            work_unit_id
                            for work_unit_id in recovery_before
                            if work_units[work_unit_id].state
                            is WorkUnitState.RECOVERY_REQUIRED
                        }
                        guidance = [
                            recovery_guidance[work_unit_id]
                            for work_unit_id in sorted(recovery_before)
                            if recovery_guidance.get(work_unit_id)
                        ]
                        if guidance:
                            replan_feedback = "\n\n".join(
                                item
                                for item in (
                                    replan_feedback.strip(),
                                    *guidance,
                                )
                                if item
                            )

                    # max_replans is a bounded per-recovery-epoch budget,
                    # not a lifetime project fuse. A long-running project may
                    # legitimately need later replans after earlier recovery
                    # activity has already raised the cumulative audit counter.
                    can_replan = hasattr(self._planner, "replan") and (
                        persistent_recovery_active or request.max_replans > 0
                    )
                    if not recovery_before and persistent_recovery_active:
                        pending_replan = False
                        persist()
                        continue
                    if not can_replan:
                        pending_replan = False
                    else:
                        old_edges = {
                            (
                                dependency.source_id,
                                dependency.target_id,
                                dependency.required,
                            )
                            for dependency in dependencies
                        }
                        previous_plan = plan
                        dependencies_before = list(dependencies)
                        work_unit_ids_before = set(work_units)

                        def rollback_replan_additions() -> None:
                            nonlocal plan
                            dependencies[:] = dependencies_before
                            plan = previous_plan
                            for added_id in set(work_units) - work_unit_ids_before:
                                specs.pop(added_id, None)
                                work_units.pop(added_id, None)
                                attempts.pop(added_id, None)
                                strategy_generations.pop(added_id, None)
                                outputs.pop(added_id, None)
                                output_refs.pop(added_id, None)
                                revision_feedback.pop(added_id, None)
                                recovery_epoch_counts.pop(added_id, None)
                                recovery_replans_in_epoch.pop(added_id, None)
                                recovery_no_progress_counts.pop(added_id, None)
                                recovery_guidance.pop(added_id, None)

                        try:
                            plan, new_ids = self._expand_plan(
                                planner_request=planning_request,
                                current_plan=plan,
                                specs=specs,
                                work_units=work_units,
                                dependencies=dependencies,
                                outputs=outputs,
                                output_refs=output_refs,
                                request=request,
                                planner_feedback=replan_feedback,
                            )
                            if balanced:
                                for uid in new_ids:
                                    edge = PlannedDependency(uid, eq.REVIEW)
                                    if edge not in plan.dependencies:
                                        dependencies.append(self._instantiate_dependency(edge))
                                        plan = replace(plan, dependencies=(*plan.dependencies, edge))
                            candidate_edges = {
                                (
                                    dependency.source_id,
                                    dependency.target_id,
                                    dependency.required,
                                )
                                for dependency in dependencies
                            } - old_edges
                            recovery_progress = any(
                                required and target_id in recovery_before
                                for _, target_id, required in candidate_edges
                            )
                            if recovery_before and not recovery_progress:
                                raise RecoveryPlanTopologyError(
                                    "Recovery replan made no material structural "
                                    "progress for RECOVERY_REQUIRED work. The next "
                                    "attempt must add a valid required prerequisite "
                                    "into the recovery Work Unit, or the strategist "
                                    "must choose a materially different disposition."
                                )
                            self._validate_replanned_edges(
                                old_edges=old_edges,
                                dependencies=dependencies,
                                work_units=work_units,
                            )
                            self._validate_graph(
                                request,
                                work_units,
                                dependencies,
                            )
                        except RecoveryPlanTopologyError as exc:
                            rollback_replan_additions()
                            replan_count += 1
                            replan_feedback = str(exc)
                            observability.emit(
                                "recovery_plan_rejected",
                                orchestration_id=orchestration_id,
                                replan_count=replan_count,
                                reason=replan_feedback,
                            )
                            if persistent_recovery_active:
                                per_epoch_limit = max(1, request.max_replans)
                                for work_unit_id in recovery_before:
                                    recovery_replans_in_epoch[work_unit_id] += 1
                                retry_planner = any(
                                    recovery_replans_in_epoch[work_unit_id]
                                    < per_epoch_limit
                                    for work_unit_id in recovery_before
                                    if (
                                        work_units[work_unit_id].state
                                        is WorkUnitState.RECOVERY_REQUIRED
                                    )
                                )
                                if retry_planner:
                                    pending_replan = True
                                    persist()
                                    continue
                                for work_unit_id in sorted(recovery_before):
                                    if (
                                        work_units[work_unit_id].state
                                        is WorkUnitState.RECOVERY_REQUIRED
                                    ):
                                        _retry_or_suspend_recovery(
                                            work_unit_id,
                                            reason="replan-no-structural-progress",
                                            guidance=replan_feedback,
                                        )
                                pending_replan = any(
                                    item.state is WorkUnitState.RECOVERY_REQUIRED
                                    for item in work_units.values()
                                )
                            else:
                                pending_replan = (
                                    request.max_replans > 0
                                    and replan_count < request.max_replans
                                )
                            persist()
                            continue
                        except (
                            ProjectPlanningError,
                            RunOrchestrationError,
                            ProjectOrchestrationError,
                        ) as exc:
                            rollback_replan_additions()
                            replan_feedback = (
                                f"{type(exc).__name__}: "
                                + " ".join(str(exc).split())[:500]
                            )
                            observability.emit(
                                "recovery_plan_rejected",
                                orchestration_id=orchestration_id,
                                replan_count=replan_count,
                                reason=replan_feedback,
                            )
                            if persistent_recovery_active:
                                for work_unit_id in sorted(recovery_before):
                                    if (
                                        work_units[work_unit_id].state
                                        is WorkUnitState.RECOVERY_REQUIRED
                                    ):
                                        _retry_or_suspend_recovery(
                                            work_unit_id,
                                            reason="planner-transient-failure",
                                            guidance=replan_feedback,
                                        )
                                pending_replan = any(
                                    item.state is WorkUnitState.RECOVERY_REQUIRED
                                    for item in work_units.values()
                                )
                            else:
                                pending_replan = False
                            persist()
                            continue

                        replan_count += 1
                        for work_unit_id in recovery_before:
                            recovery_replans_in_epoch[work_unit_id] += 1
                        replan_feedback = ""
                        new_edges = candidate_edges
                        recovery_resumed: set[str] = set()
                        for work_unit_id in recovery_before:
                            has_new_required_prerequisite = any(
                                required and target_id == work_unit_id
                                for _, target_id, required in new_edges
                            )
                            if not has_new_required_prerequisite:
                                continue
                            work_units[work_unit_id].resume_after_recovery()
                            attempts[work_unit_id] = 0
                            strategy_generations[work_unit_id] = 1
                            revision_feedback[work_unit_id] = (
                                "Recovery Strategist and planner added prerequisite "
                                "work. Preserve current WIP and prior evidence; after "
                                "the prerequisite is accepted, retry the original "
                                "objective with a fresh strategy cycle.\n"
                                + recovery_guidance.get(work_unit_id, "")
                            )
                            recovery_replans_in_epoch[work_unit_id] = 0
                            recovery_no_progress_counts[work_unit_id] = 0
                            recovery_guidance.pop(work_unit_id, None)
                            recovery_resumed.add(work_unit_id)
                        for work_unit_id in new_ids:
                            attempts[work_unit_id] = 0
                            strategy_generations[work_unit_id] = 1
                            recovery_epoch_counts[work_unit_id] = 0
                            recovery_replans_in_epoch[work_unit_id] = 0
                            recovery_no_progress_counts[work_unit_id] = 0
                        unresolved_recovery = recovery_before - recovery_resumed
                        pending_replan = (
                            bool(unresolved_recovery)
                            if persistent_recovery_active
                            else bool(unresolved_recovery)
                            and replan_count < request.max_replans
                        )
                        if new_ids:
                            (
                                refreshed_skill_sets,
                                refreshed_skill_failures,
                            ) = self._preflight_skill_sets_progressive(
                                specs, request.agent
                            )
                            skill_sets = refreshed_skill_sets
                            for failed_id, failure_reason in (
                                refreshed_skill_failures.items()
                            ):
                                if failed_id not in new_ids:
                                    continue
                                if work_units[failed_id].state in {
                                    WorkUnitState.COMPLETED,
                                    WorkUnitState.CANCELLED,
                                    WorkUnitState.BLOCKED,
                                }:
                                    continue
                                work_units[failed_id].mark_blocked()
                                records.append(
                                    WorkUnitExecutionRecord(
                                        work_unit_id=failed_id,
                                        role=specs[failed_id].role,
                                        wave=dispatch_generation + 1,
                                        attempt=attempts[failed_id],
                                        status=WorkUnitState.BLOCKED.value,
                                        skills=(),
                                        verdict=EvaluationVerdict.BLOCKED.value,
                                        reason=(
                                            "skill-resolution:"
                                            + failure_reason
                                        ),
                                        strategy=strategy_generations[failed_id],
                                    )
                                )
                        persist()
                        continue

                if not unfinished and not active:
                    break

                ready_ids = self._ready_ids(unfinished, dependencies)
                if balanced and any(uid != eq.REVIEW and unit.state is not WorkUnitState.COMPLETED
                                    for uid, unit in work_units.items()):
                    ready_ids = [uid for uid in ready_ids if uid != eq.REVIEW]
                human_ready = [
                    work_unit_id
                    for work_unit_id in ready_ids
                    if work_units[work_unit_id].kind is WorkUnitKind.HUMAN_ACTION
                ]
                for work_unit_id in human_ready:
                    work_units[work_unit_id].mark_blocked()
                    records.append(
                        WorkUnitExecutionRecord(
                            work_unit_id=work_unit_id,
                            role=specs[work_unit_id].role,
                            wave=dispatch_generation + 1,
                            attempt=attempts[work_unit_id],
                            status=WorkUnitState.BLOCKED.value,
                            skills=skill_sets[work_unit_id],
                            reason="human-action-work-unit",
                        )
                    )
                ready_ids = [item for item in ready_ids if item not in human_ready]
                held = {item for item in ready_ids if engineering_blocked(item)}
                if held:
                    ready_ids = [item for item in ready_ids if item not in held]
                if human_ready or held:
                    persist()

                now = time.time()
                soft_stalled_ids = {
                    work_unit_id
                    for work_unit_id in active_by_id
                    if (
                        now - active_started_at.get(work_unit_id, now)
                        >= request.worker_soft_stall_seconds
                    )
                }
                newly_stalled = soft_stalled_ids - stall_notified_ids
                for work_unit_id in sorted(newly_stalled):
                    outcome = active_by_id[work_unit_id]
                    observability.emit(
                        "worker_soft_stall_observed",
                        orchestration_id=orchestration_id,
                        work_unit_id=work_unit_id,
                        execution_id=(
                            outcome.execution.id
                            if outcome.execution is not None
                            else None
                        ),
                        external_id=(
                            outcome.execution.external_id
                            if outcome.execution is not None
                            else None
                        ),
                        elapsed_seconds=round(
                            max(
                                0.0,
                                now - active_started_at.get(work_unit_id, now),
                            ),
                            3,
                        ),
                        status="RUNNING",
                    )
                stall_notified_ids.update(newly_stalled)

                effective_concurrency_limit = self._effective_concurrency_limit(
                    request,
                    ready_count=len(ready_ids),
                    active_count=len(active),
                    soft_stalled_count=len(soft_stalled_ids),
                )
                if effective_concurrency_limit != last_effective_concurrency_limit:
                    observability.emit(
                        "orchestration_concurrency_adjusted",
                        orchestration_id=orchestration_id,
                        concurrency_mode=request.concurrency_mode.value,
                        configured_max_concurrency=request.max_concurrency,
                        effective_concurrency_limit=effective_concurrency_limit,
                        ready_work_unit_count=len(ready_ids),
                        active_execution_count=len(active),
                        soft_stalled_worker_count=len(soft_stalled_ids),
                    )
                    last_effective_concurrency_limit = effective_concurrency_limit

                available_slots = (
                    0
                    if pause_requested
                    else effective_concurrency_limit - len(active)
                )
                if (
                    available_slots > 0
                    and ready_ids
                    and dispatch_generation
                    < self._effective_wave_budget(request, len(work_units))
                ):
                    if balanced and takeovers is not None:
                        def recovering(uid):
                            return eq.specialist(takeovers.current(orchestration_id, uid))
                        busy = any(recovering(uid) for uid in active_by_id)
                        allowed = []
                        for uid in ready_ids:
                            if recovering(uid):
                                if busy:
                                    continue
                                busy = True
                            allowed.append(uid)
                        ready_ids = allowed
                    selected_ids, conflict_deferred_ids = self._select_continuous_frontier(
                        ready_ids=ready_ids,
                        specs=specs,
                        active_ids=tuple(active_by_id),
                        max_new_workers=available_slots,
                    )
                    if selected_ids:
                        for work_unit_id in selected_ids:
                            observability.emit(
                                "work_unit_ready", orchestration_id=orchestration_id,
                                work_unit_id=work_unit_id, status="READY",
                            )
                        dispatch_generation += 1
                        generation = dispatch_generation
                        dispatch_records.append(
                            ParallelWaveRecord(
                                wave=generation,
                                ready_work_unit_ids=tuple(ready_ids),
                                selected_work_unit_ids=tuple(selected_ids),
                                conflict_deferred_ids=tuple(conflict_deferred_ids),
                            )
                        )
                        assignments = tuple(
                            self._build_continuous_assignment(
                                orchestration_id=orchestration_id,
                                wave=generation,
                                attempt=attempts[work_unit_id] + 1,
                                strategy_generation=strategy_generations[work_unit_id],
                                spec=specs[work_unit_id],
                                work_unit=work_units[work_unit_id],
                                skills=skill_sets[work_unit_id],
                                dependencies=dependencies,
                                outputs=outputs,
                                output_refs=output_refs,
                                revision_feedback=revision_feedback.get(work_unit_id, ""),
                                request=request,
                            )
                            for work_unit_id in selected_ids
                        )
                        if takeovers is not None:
                            governed_assignments: list[WorkAssignment] = []
                            direct_profile = bool(
                                isinstance(request.execution_profile_snapshot, dict)
                                and request.execution_profile_snapshot.get("direct_owner_mode")
                            )
                            for assignment in assignments:
                                takeover = takeovers.current(
                                    orchestration_id, assignment.work_unit.id.value
                                )
                                if balanced:
                                    direct = bool(takeover and takeover["mode"] == "direct"
                                                  and takeover["state"] == "APPLIED")
                                    assignment = eq.assign_role(assignment, eq.specialist(takeover), direct)
                                if (
                                    direct_profile
                                    or (
                                        takeover is not None
                                        and takeover.get("state") == "APPLIED"
                                        and takeover.get("mode") == "direct"
                                    )
                                ):
                                    owner = (
                                        str(takeover["owner_agent"])
                                        if takeover is not None
                                        and takeover.get("state") == "APPLIED"
                                        and takeover.get("mode") == "direct"
                                        else str(request.planner_agent or request.agent)
                                    )
                                    direct_configuration = replace(
                                        assignment.configuration, agent=owner,
                                    )
                                    governed_assignments.append(replace(
                                        assignment, configuration=direct_configuration,
                                        task_package=replace(
                                            assignment.task_package,
                                            configuration=direct_configuration,
                                            context=(
                                                *assignment.task_package.context,
                                                "GOVERNED DIRECT OWNER TAKEOVER: execute "
                                                "the authorized Work Unit yourself. "
                                                "Do not delegate, call the Adaptive "
                                                "Bridge or start a nested orchestration. "
                                                "Inspect existing WIP and preserve "
                                                "accepted results.",
                                            ),
                                        ),
                                    ))
                                else:
                                    governed_assignments.append(assignment)
                            assignments = tuple(governed_assignments)
                        assignment_by_id = {
                            assignment.work_unit.id.value: assignment
                            for assignment in assignments
                        }
                        dispatch = ExecutionCoordinator(
                            runtime=self._runtime,
                            claim_registry=self._claims,
                        ).dispatch_frontier(
                            DispatchFrontierRequest(
                                assignments=assignments,
                                dependencies=dependencies,
                                claimant_id=(
                                    f"project:{orchestration_id}:dispatch:{generation}"
                                ),
                                concurrency_limit=effective_concurrency_limit,
                                active_execution_count=len(active),
                                human_approved_work_unit_ids=(
                                    tuple(selected_ids) if request.human_approved else ()
                                ),
                            )
                        )

                        for outcome in dispatch.outcomes:
                            if outcome.status is DispatchStatus.DISPATCHED:
                                attempts[outcome.work_unit_id] += 1
                                assert outcome.execution is not None
                                future = executor.submit(
                                    self._runtime.retrieve_result,
                                    outcome.execution,
                                )
                                active[future] = (outcome, generation)
                                active_by_id[outcome.work_unit_id] = outcome
                                active_started_at[outcome.work_unit_id] = time.time()
                                last_productive_activity_at = time.monotonic()
                                soft_stalled_ids.discard(outcome.work_unit_id)
                                stall_notified_ids.discard(outcome.work_unit_id)
                                spec = specs[outcome.work_unit_id]
                                configuration = assignment_by_id[outcome.work_unit_id].configuration
                                observability.emit(
                                    "worker_dispatched", orchestration_id=orchestration_id,
                                    work_unit_id=outcome.work_unit_id,
                                    execution_id=outcome.execution.id,
                                    external_id=outcome.execution.external_id,
                                    role=spec.role,
                                    skills=list(skill_sets[outcome.work_unit_id]),
                                    model=configuration.model, provider=configuration.provider,
                                    attempt=attempts[outcome.work_unit_id],
                                    strategy=strategy_generations[outcome.work_unit_id],
                                    wave=generation,
                                    status="DISPATCHED",
                                )
                                continue
                            if balanced and eq.infrastructure_failure(outcome.reason):
                                infrastructure_halted = True
                                outcome = replace(outcome, reason="INFRASTRUCTURE_UNAVAILABLE")
                            self._record_dispatch_failure(
                                outcome=outcome,
                                wave=generation,
                                specs=specs,
                                work_units=work_units,
                                skill_sets=skill_sets,
                                attempts=attempts,
                                records=records,
                                max_attempts=attempt_limit(outcome.work_unit_id),
                            )

                        max_parallelism_observed = max(
                            max_parallelism_observed,
                            len(active),
                        )
                        # Persist external execution identities before waiting so a
                        # replacement controller can reconcile the same workers.
                        persist()

                if active:
                    completed, _ = wait(
                        tuple(active),
                        timeout=request.worker_observation_interval_seconds,
                        return_when=FIRST_COMPLETED,
                    )
                    if not completed:
                        # Observation ticks are intentionally non-terminal. They
                        # return control to the scheduler so READY independent
                        # work can consume capacity or a soft-stall overflow slot.
                        continue
                    for future in completed:
                        outcome, generation = active.pop(future)
                        active_by_id.pop(outcome.work_unit_id, None)
                        active_started_at.pop(outcome.work_unit_id, None)
                        soft_stalled_ids.discard(outcome.work_unit_id)
                        stall_notified_ids.discard(outcome.work_unit_id)
                        work_unit_id = outcome.work_unit_id
                        try:
                            runtime_result = future.result()
                        except Exception as exc:  # adapter exception families vary
                            if "PROFILE_MODEL_CAPACITY_EXHAUSTED" in str(exc):
                                quota_halted = True
                            elif balanced and eq.infrastructure_failure(exc):
                                infrastructure_halted = True
                                exc = RuntimeError("INFRASTRUCTURE_UNAVAILABLE")
                            runtime_recovery_signal = self._handle_runtime_result_error(
                                outcome=outcome,
                                error=exc,
                                generation=generation,
                                specs=specs,
                                work_units=work_units,
                                skill_sets=skill_sets,
                                attempts=attempts,
                                strategy_generations=strategy_generations,
                                records=records,
                                revision_feedback=revision_feedback,
                                max_attempts=attempt_limit(work_unit_id),
                                max_strategies=request.max_strategies_per_work_unit,
                            )
                            if (
                                request.recovery_loop_mode
                                is RecoveryLoopMode.DISABLED
                                and work_units[work_unit_id].state
                                in {
                                    WorkUnitState.REVISION_REQUIRED,
                                    WorkUnitState.RECOVERY_REQUIRED,
                                }
                            ):
                                work_units[work_unit_id].mark_blocked()
                                records.append(
                                    WorkUnitExecutionRecord(
                                        work_unit_id=work_unit_id,
                                        role=specs[work_unit_id].role,
                                        wave=generation,
                                        attempt=attempts[work_unit_id],
                                        status=WorkUnitState.BLOCKED.value,
                                        skills=skill_sets[work_unit_id],
                                        verdict=EvaluationVerdict.BLOCKED.value,
                                        reason=(
                                            "recovery-loop-disabled:"
                                            "runtime-result-error"
                                        ),
                                        strategy=strategy_generations[
                                            work_unit_id
                                        ],
                                    )
                                )
                                observability.emit(
                                    "work_unit_recovery_skipped",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    status="BLOCKED",
                                    reason="runtime-result-error",
                                )
                                runtime_recovery_signal = False
                            pending_replan = (
                                pending_replan or runtime_recovery_signal
                            )
                            if runtime_recovery_signal:
                                _maybe_request_auto_owner_takeover(work_unit_id)
                            last_productive_activity_at = time.monotonic()
                            persist()
                            continue

                        if engineering_blocked(work_unit_id):
                            self._claims.release(outcome.claim)
                            persist()
                            continue
                        if balanced and work_unit_id == eq.REVIEW:
                            lines = self._extract_output(runtime_result.raw_result).splitlines()
                            if [line for line in lines if line.startswith("ADAPTIVE_FINAL_REVIEW:")] != [eq.APPROVAL]:
                                runtime_result = replace(runtime_result, execution=replace(
                                    runtime_result.execution, status=AgentRuntimeStatus.FAILED))
                        record, replan_signal = self._finalize_result(
                            outcome=outcome,
                            runtime_result=runtime_result,
                            wave=generation,
                            spec=specs[work_unit_id],
                            work_unit=work_units[work_unit_id],
                            skills=skill_sets[work_unit_id],
                            dependencies=dependencies,
                            orchestration_id=orchestration_id,
                            attempts=attempts[work_unit_id],
                            max_attempts=attempt_limit(work_unit_id),
                            enforce_attempt_circuit_breaker=False,
                            pragmatic_low_criticality_acceptance=(
                                not balanced and request.pragmatic_low_criticality_acceptance
                                and not request.execution_policy.require_independent_review
                            ),
                            practical_test_acceptance=(
                                not balanced and self._practical_test_acceptance_enabled(
                                    request, specs[work_unit_id]
                                )
                            ),
                            local_delivery_acceptance=(
                                not balanced and request.acceptance_mode
                                is AcceptanceMode.LOCAL_DELIVERY
                            ),
                            requires_release_delivery=work_unit_id in release_unit_ids,
                        )
                        if (
                            request.recovery_loop_mode
                            is RecoveryLoopMode.DISABLED
                            and record.verdict
                            != EvaluationVerdict.ACCEPTED.value
                            and work_units[work_unit_id].state
                            in {
                                WorkUnitState.REVISION_REQUIRED,
                                WorkUnitState.RECOVERY_REQUIRED,
                            }
                        ):
                            work_units[work_unit_id].mark_blocked()
                            record = replace(
                                record,
                                status=WorkUnitState.BLOCKED.value,
                                verdict=EvaluationVerdict.BLOCKED.value,
                                reason=(
                                    "recovery-loop-disabled:"
                                    + (record.reason or "returned")
                                ),
                            )
                            recovery_signal = False
                            # A planning/recovery return must not keep the control
                            # plane pending when recovery is explicitly disabled.
                            replan_signal = False
                            observability.emit(
                                "work_unit_recovery_skipped",
                                orchestration_id=orchestration_id,
                                work_unit_id=work_unit_id,
                                status="BLOCKED",
                                reason=record.reason,
                            )
                        else:
                            record, recovery_signal = self._apply_strategy_exhaustion(
                                record=record,
                                work_unit=work_units[work_unit_id],
                                attempts=attempts,
                                strategy_generations=strategy_generations,
                                work_unit_id=work_unit_id,
                                max_attempts=attempt_limit(work_unit_id),
                                max_strategies=request.max_strategies_per_work_unit,
                            )
                        if recovery_signal:
                            _maybe_request_auto_owner_takeover(work_unit_id)
                        records.append(record)
                        if takeovers is not None:
                            takeover = takeovers.current(orchestration_id, work_unit_id)
                            if takeover is not None and takeover.get("state") == "APPLIED":
                                if record.verdict == EvaluationVerdict.ACCEPTED.value:
                                    takeovers.transition(
                                        orchestration_id, takeover["id"],
                                        state="COMPLETED",
                                        detail="Accepted by standard Work Unit evaluator",
                                    )
                                    observability.emit(
                                        "governed_takeover_completed",
                                        orchestration_id=orchestration_id,
                                        work_unit_id=work_unit_id,
                                        mode=takeover["mode"], actor=takeover["actor"],
                                        status="COMPLETED",
                                    )
                                elif work_units[work_unit_id].state is WorkUnitState.BLOCKED:
                                    takeovers.transition(
                                        orchestration_id, takeover["id"],
                                        state="FAILED",
                                        detail="Owner execution blocked by normal acceptance policy",
                                    )
                        last_productive_activity_at = time.monotonic()
                        if record.reason == "local-delivery-complete":
                            observability.emit(
                                "work_unit_local_delivery_accepted",
                                orchestration_id=orchestration_id,
                                work_unit_id=record.work_unit_id,
                                execution_id=record.execution_id,
                                wave=record.wave,
                                status=record.status,
                                verdict=record.verdict,
                            )
                        if record.reason == "practical-test-ready":
                            observability.emit(
                                "work_unit_practical_test_ready",
                                orchestration_id=orchestration_id,
                                work_unit_id=record.work_unit_id,
                                execution_id=record.execution_id,
                                wave=record.wave,
                                status=record.status,
                                verdict=record.verdict,
                            )
                        observability.emit(
                            "work_unit_status_changed", orchestration_id=orchestration_id,
                            work_unit_id=record.work_unit_id, execution_id=record.execution_id,
                            external_id=record.external_id, role=record.role,
                            skills=list(record.skills), attempt=record.attempt,
                            strategy=record.strategy,
                            wave=record.wave, status=record.status,
                            runtime_status=record.runtime_status, verdict=record.verdict,
                        )
                        if record.output:
                            outputs[work_unit_id] = record.output
                        if (
                            record.verdict == EvaluationVerdict.ACCEPTED.value
                            and record.result_authoritative
                            and record.result_ref
                        ):
                            output_refs[work_unit_id] = record.result_ref
                        if record.verdict != EvaluationVerdict.ACCEPTED.value:
                            feedback = (
                                record.output
                                or record.reason
                                or "Previous result was not accepted."
                            )
                            if record.reason.startswith("strategy-exhausted:"):
                                feedback = (
                                    "The previous worker strategy exhausted its "
                                    "bounded attempts. Use a materially different "
                                    "approach, inspect the current WIP first, preserve "
                                    "valid prior work, and address the evaluator's "
                                    "unmet criteria instead of repeating the same "
                                    "method.\n" + feedback
                                )
                            # Read-only authoritative artifact audit on the
                            # FIRST returned release result, before the next
                            # worker strategy can repeat packaging and tests.
                            # A valid ZIP does NOT override a failed evaluator.
                            if work_unit_id in release_unit_ids:
                                audit = validate_release_delivery(
                                    raw_result=(
                                        {"release_manifest": record.release_manifest_path}
                                        if record.release_manifest_path else {}
                                    ),
                                    output=record.output or "",
                                )
                                observability.emit(
                                    "work_unit_returned_audit",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    wave=record.wave,
                                    verdict=record.verdict,
                                    reason=record.reason,
                                    release_valid=audit.valid,
                                    release_reason=audit.reason,
                                )
                                if audit.valid:
                                    if record.result_authoritative and record.result_ref:
                                        # Surface an independently verified artifact
                                        # to project-status even while acceptance is
                                        # RETURNED. The verdict stays unchanged:
                                        # metadata is not permission to publish.
                                        record = replace(
                                            record,
                                            release_manifest_path=audit.manifest_path,
                                            release_artifact_path=audit.artifact_path,
                                            release_report_path=audit.report_path,
                                            release_version=audit.version,
                                            release_size_bytes=audit.size_bytes,
                                            release_sha256=audit.sha256,
                                        )
                                        records[-1] = record
                                    feedback = (
                                        "AUTHORITATIVE READ-ONLY AUDIT: existing release "
                                        "manifest/ZIP/report are valid. Reuse the "
                                        "canonical artifact and investigate remaining "
                                        "acceptance criteria; do not rebuild or bump "
                                        "version merely because this Work Unit RETURNED. "
                                        f"Manifest: {audit.manifest_path}. "
                                        f"Evaluator reason: {record.reason}.\n"
                                        + feedback
                                    )
                                else:
                                    feedback = (
                                        "AUTHORITATIVE READ-ONLY RELEASE AUDIT failed: "
                                        f"{audit.reason}. Diagnose this exact gate "
                                        "before rebuilding or repeating the full "
                                        "test suite.\n" + feedback
                                    )
                            else:
                                observability.emit(
                                    "work_unit_returned_audit",
                                    orchestration_id=orchestration_id,
                                    work_unit_id=work_unit_id,
                                    wave=record.wave,
                                    verdict=record.verdict,
                                    reason=record.reason,
                                    release_required=False,
                                )
                            revision_feedback[work_unit_id] = feedback
                        else:
                            revision_feedback.pop(work_unit_id, None)
                            reconciliation_target = specs[
                                work_unit_id
                            ].reconciles_work_unit_id
                            if reconciliation_target:
                                target = work_units[reconciliation_target]
                                if target.state in {
                                    WorkUnitState.REVISION_REQUIRED,
                                    WorkUnitState.RECOVERY_REQUIRED,
                                }:
                                    target.complete_by_reconciliation()
                                    for dependency in dependencies:
                                        if dependency.source_id == reconciliation_target:
                                            dependency.satisfy()
                                    revision_feedback.pop(
                                        reconciliation_target, None
                                    )
                                    recovery_guidance.pop(
                                        reconciliation_target, None
                                    )
                                    recovery_replans_in_epoch[
                                        reconciliation_target
                                    ] = 0
                                    outputs[reconciliation_target] = (
                                        "Formally reconciled by accepted corrective "
                                        f"Work Unit {work_unit_id}."
                                    )
                                    if (
                                        record.result_authoritative
                                        and record.result_ref
                                    ):
                                        output_refs[
                                            reconciliation_target
                                        ] = record.result_ref
                                    reconciled_record = WorkUnitExecutionRecord(
                                        work_unit_id=reconciliation_target,
                                        role=specs[reconciliation_target].role,
                                        wave=generation,
                                        attempt=attempts[reconciliation_target],
                                        status=WorkUnitState.COMPLETED.value,
                                        skills=skill_sets[reconciliation_target],
                                        execution_id=None,
                                        external_id=None,
                                        runtime_status=None,
                                        verdict=EvaluationVerdict.ACCEPTED.value,
                                        output=outputs[reconciliation_target],
                                        result_ref=record.result_ref,
                                        result_authoritative=(
                                            record.result_authoritative
                                        ),
                                        reason=f"reconciled-by:{work_unit_id}",
                                        strategy=strategy_generations[
                                            reconciliation_target
                                        ],
                                    )
                                    records.append(reconciled_record)
                                    observability.emit(
                                        "work_unit_reconciled",
                                        orchestration_id=orchestration_id,
                                        work_unit_id=reconciliation_target,
                                        reconciled_by_work_unit_id=work_unit_id,
                                        status="COMPLETED",
                                        verdict="ACCEPTED",
                                        reason="accepted-corrective-reconciliation",
                                    )
                                    if (
                                        request.learning_after_successful_retest
                                        and self._persistent_recovery is not None
                                    ):
                                        reconciliation_refs = [
                                            (
                                                "work-unit:"
                                                f"{reconciliation_target}:"
                                                f"reconciled-by:{work_unit_id}"
                                            ),
                                            (
                                                "corrective-execution:"
                                                f"{record.execution_id or 'unknown'}"
                                            ),
                                        ]
                                        if record.result_ref:
                                            reconciliation_refs.append(
                                                record.result_ref
                                            )
                                        try:
                                            reconciled_learning = (
                                                self._persistent_recovery.successful_retest(
                                                    orchestration_id=orchestration_id,
                                                    work_unit_id=reconciliation_target,
                                                    validation_refs=reconciliation_refs,
                                                    project_objective=request.objective,
                                                    project_id=request.project_id,
                                                    work_unit_objective=specs[
                                                        reconciliation_target
                                                    ].objective,
                                                    previous_attempts=tuple(
                                                        (
                                                            f"attempt={item.attempt}; "
                                                            f"strategy={item.strategy}; "
                                                            f"status={item.status}; "
                                                            f"verdict={item.verdict or ''}; "
                                                            f"reason={item.reason}; "
                                                            f"output={(item.output or '')[:1200]}"
                                                        )
                                                        for item in records
                                                        if (
                                                            item.work_unit_id
                                                            == reconciliation_target
                                                            and not item.reason.startswith(
                                                                "reconciled-by:"
                                                            )
                                                            and item.verdict
                                                            != EvaluationVerdict.ACCEPTED.value
                                                        )
                                                    ),
                                                    accepted_result_summary=(
                                                        record.output
                                                        or (
                                                            "Accepted corrective Work Unit "
                                                            f"{work_unit_id} reconciled "
                                                            f"{reconciliation_target}."
                                                        )
                                                    ),
                                                    agent=(
                                                        request.recovery_strategist_agent
                                                        or request.planner_agent
                                                        or request.agent
                                                    ),
                                                )
                                            )
                                        except Exception as exc:
                                            observability.emit(
                                                "automatic_learning_failed",
                                                orchestration_id=orchestration_id,
                                                work_unit_id=reconciliation_target,
                                                failure_category=type(exc).__name__,
                                            )
                                        else:
                                            if reconciled_learning is not None:
                                                observability.emit(
                                                    "automatic_learning_triggered",
                                                    orchestration_id=orchestration_id,
                                                    work_unit_id=reconciliation_target,
                                                    incident_id=(
                                                        reconciled_learning.incident_id
                                                    ),
                                                    scope=(
                                                        reconciled_learning.scope.value
                                                    ),
                                                    targets=list(
                                                        reconciled_learning.targets
                                                    ),
                                                    runtime_candidate_recorded=(
                                                        reconciled_learning.runtime_candidate_recorded
                                                    ),
                                                    closed=reconciled_learning.closed,
                                                )
                            if (
                                request.learning_after_successful_retest
                                and self._persistent_recovery is not None
                            ):
                                validation_refs = [
                                    f"work-unit:{work_unit_id}:accepted",
                                    f"execution:{record.execution_id or 'unknown'}",
                                ]
                                if record.result_ref:
                                    validation_refs.append(record.result_ref)
                                try:
                                    learning_report = (
                                        self._persistent_recovery.successful_retest(
                                            orchestration_id=orchestration_id,
                                            work_unit_id=work_unit_id,
                                            validation_refs=validation_refs,
                                            project_objective=request.objective,
                                            project_id=request.project_id,
                                            work_unit_objective=specs[
                                                work_unit_id
                                            ].objective,
                                            previous_attempts=tuple(
                                                (
                                                    f"attempt={item.attempt}; "
                                                    f"strategy={item.strategy}; "
                                                    f"status={item.status}; "
                                                    f"verdict={item.verdict or ''}; "
                                                    f"reason={item.reason}; "
                                                    f"output={(item.output or '')[:1200]}"
                                                )
                                                for item in records[:-1]
                                                if (
                                                    item.work_unit_id
                                                    == work_unit_id
                                                    and item.verdict
                                                    != EvaluationVerdict.ACCEPTED.value
                                                )
                                            ),
                                            accepted_result_summary=(
                                                record.output or "Accepted retest."
                                            ),
                                            agent=(
                                                request.recovery_strategist_agent
                                                or request.planner_agent
                                                or request.agent
                                            ),
                                        )
                                    )
                                except Exception as exc:
                                    observability.emit(
                                        "automatic_learning_failed",
                                        orchestration_id=orchestration_id,
                                        work_unit_id=work_unit_id,
                                        failure_category=type(exc).__name__,
                                    )
                                else:
                                    if learning_report is not None:
                                        observability.emit(
                                            "automatic_learning_triggered",
                                            orchestration_id=orchestration_id,
                                            work_unit_id=work_unit_id,
                                            incident_id=learning_report.incident_id,
                                            scope=learning_report.scope.value,
                                            targets=list(learning_report.targets),
                                            runtime_candidate_recorded=(
                                                learning_report.runtime_candidate_recorded
                                            ),
                                            closed=learning_report.closed,
                                        )
                        pending_replan = (
                            pending_replan
                            or replan_signal
                            or recovery_signal
                        )
                        persist()
                    continue

                # Nothing is active. If the scheduler cannot dispatch another
                # eligible Work Unit, the graph has reached a governed stop.
                if (
                    not ready_ids
                    or dispatch_generation
                    >= self._effective_wave_budget(request, len(work_units))
                ):
                    break

                selected_ids, _ = self._select_continuous_frontier(
                    ready_ids=ready_ids,
                    specs=specs,
                    active_ids=(),
                    max_new_workers=self._effective_concurrency_limit(
                        request,
                        ready_count=len(ready_ids),
                        active_count=0,
                        soft_stalled_count=0,
                    ),
                )
                if not selected_ids:
                    break

        completed_ids = tuple(
            sorted(
                work_unit_id
                for work_unit_id, work_unit in work_units.items()
                if work_unit.state is WorkUnitState.COMPLETED
            )
        )
        blocked_ids = tuple(
            sorted(
                work_unit_id
                for work_unit_id, work_unit in work_units.items()
                if work_unit.state is WorkUnitState.BLOCKED
            )
        )
        recovery_required_ids = tuple(
            sorted(
                work_unit_id
                for work_unit_id, work_unit in work_units.items()
                if work_unit.state is WorkUnitState.RECOVERY_REQUIRED
            )
        )
        unfinished_ids = tuple(
            sorted(
                work_unit_id
                for work_unit_id, work_unit in work_units.items()
                if work_unit.state not in {
                    WorkUnitState.COMPLETED,
                    WorkUnitState.CANCELLED,
                    WorkUnitState.BLOCKED,
                }
            )
        )

        if len(completed_ids) == len(work_units):
            status = ProjectRunStatus.COMPLETED
        elif infrastructure_halted or self._pause_requested(orchestration_id):
            status = ProjectRunStatus.PAUSED
        elif recovery_required_ids and not blocked_ids:
            status = ProjectRunStatus.RECOVERY_REQUIRED
        elif completed_ids:
            status = ProjectRunStatus.PARTIAL
        else:
            status = ProjectRunStatus.BLOCKED

        result = ProjectOrchestrationResult(
            orchestration_id=orchestration_id,
            status=status,
            plan_summary=plan.summary,
            work_unit_count=len(work_units),
            completed_work_unit_ids=completed_ids,
            blocked_work_unit_ids=blocked_ids,
            unfinished_work_unit_ids=unfinished_ids,
            records=tuple(records),
            waves=tuple(dispatch_records),
            max_parallelism_observed=max_parallelism_observed,
            replan_count=replan_count,
            recovery_required_work_unit_ids=recovery_required_ids,
        )
        persistent_recovery_pending = bool(
            result.status is ProjectRunStatus.RECOVERY_REQUIRED
            and request.persistent_recovery
            and pending_replan
        )
        persist(
            terminal=(
                result.status is not ProjectRunStatus.PAUSED
                and not persistent_recovery_pending
            )
        )
        if (
            result.status is not ProjectRunStatus.PAUSED
            and not persistent_recovery_pending
            and self._on_terminalized is not None
        ):
            # The terminal checkpoint is durable before the control-plane
            # callback runs. The callback must only release mutation authority
            # after this no-active-execution snapshot has been persisted.
            self._on_terminalized(orchestration_id)
        if persistent_recovery_pending:
            observability.emit(
                "orchestration_recovery_yielded",
                orchestration_id=orchestration_id,
                status=result.status.value,
                terminal=False,
                reason=(
                    recovery_yield_reason
                    or "persistent-recovery:pending-replan"
                ),
                replan_count=replan_count,
            )
        else:
            observability.emit(
                "orchestration_completed", orchestration_id=orchestration_id,
                status=result.status.value, summary=plan.summary[:500], mode="project",
            )
        return result

    def _pause_requested(self, orchestration_id: str) -> bool:
        if self._checkpoint_store is None:
            return False
        checkpoint = self._checkpoint_store.load(orchestration_id)
        return bool(
            isinstance(checkpoint, dict)
            and checkpoint.get("desired_state") == "PAUSED"
        )

    def _save_admission_checkpoint(
        self,
        *,
        orchestration_id: str,
        request: ProjectOrchestrationRequest,
    ) -> None:
        """Persist durable project admission before planner/runtime side effects.

        The admission checkpoint intentionally contains no project plan yet.
        If the controller or planner fails after admission, resume-project can
        safely reconstruct the request and rerun planning under the same
        orchestration identity instead of creating a duplicate orchestration.
        """
        if self._checkpoint_store is None:
            return
        self._checkpoint_store.save(
            orchestration_id,
            {
                "orchestration_id": orchestration_id,
                "phase": "ADMITTED",
                "request": self._request_to_payload(request),
                "desired_state": "RUNNING",
                "terminal": False,
                # New admissions explicitly opt into the guarded global
                # recovery policy. Historical checkpoints have no such marker
                # and therefore remain detect-and-hold under global startup
                # supervision until a targeted guardian or human reviews them.
                "checkpoint_administration": {
                    "schema_version": 1,
                    "global_auto_resume": True,
                    "reports": [],
                },
            },
        )

    def _save_checkpoint(
        self,
        *,
        orchestration_id: str,
        request: ProjectOrchestrationRequest,
        plan: ProjectExecutionPlan,
        work_units: dict[str, WorkUnit],
        dependencies: Sequence[Dependency],
        attempts: dict[str, int],
        strategy_generations: dict[str, int],
        outputs: dict[str, str],
        output_refs: dict[str, str],
        revision_feedback: dict[str, str],
        records: Sequence[WorkUnitExecutionRecord],
        dispatch_records: Sequence[ParallelWaveRecord],
        max_parallelism_observed: int,
        replan_count: int,
        dispatch_generation: int,
        pending_replan: bool,
        replan_feedback: str,
        recovery_epoch_counts: dict[str, int],
        recovery_replans_in_epoch: dict[str, int],
        recovery_no_progress_counts: dict[str, int],
        recovery_guidance: dict[str, str],
        active: Sequence[tuple[DispatchOutcome, int]],
        active_started_at: dict[str, float],
        terminal: bool,
        engineering_status: dict | None = None,
        force_pause: bool = False,
    ) -> None:
        if self._checkpoint_store is None:
            return
        active_rows = []
        for outcome, generation in active:
            if outcome.execution is None:
                continue
            active_rows.append(
                {
                    "work_unit_id": outcome.work_unit_id,
                    "generation": generation,
                    "execution_id": outcome.execution.id,
                    "external_id": outcome.execution.external_id,
                    "runtime": outcome.execution.runtime,
                    "started_at": active_started_at.get(
                        outcome.work_unit_id,
                        time.time(),
                    ),
                }
            )
        existing_checkpoint = (
            self._checkpoint_store.load(orchestration_id)
            if self._checkpoint_store is not None
            else None
        )
        desired_state = (
            str(existing_checkpoint.get("desired_state") or "RUNNING")
            if isinstance(existing_checkpoint, dict)
            else "RUNNING"
        )
        payload = {
            "orchestration_id": orchestration_id,
            "phase": "EXECUTION",
            **({"engineering": engineering_status} if engineering_status else {}),
            "desired_state": ("PAUSED" if force_pause else desired_state),
            "request": self._request_to_payload(request),
            "plan": self._plan_to_payload(plan),
            "work_unit_states": {
                key: value.state.value for key, value in work_units.items()
            },
            "dependency_states": [
                {
                    "source_id": item.source_id,
                    "target_id": item.target_id,
                    "required": item.required,
                    "status": item.status.value,
                }
                for item in dependencies
            ],
            "attempts": dict(attempts),
            "strategy_generations": dict(strategy_generations),
            "outputs": dict(outputs),
            "output_refs": dict(output_refs),
            "revision_feedback": dict(revision_feedback),
            "records": [self._record_to_payload(item) for item in records],
            "dispatch_records": [
                self._wave_to_payload(item) for item in dispatch_records
            ],
            "max_parallelism_observed": max_parallelism_observed,
            "replan_count": replan_count,
            "dispatch_generation": dispatch_generation,
            "pending_replan": pending_replan,
            "replan_feedback": replan_feedback,
            "recovery_epoch_counts": dict(recovery_epoch_counts),
            "recovery_replans_in_epoch": dict(recovery_replans_in_epoch),
            "recovery_no_progress_counts": dict(recovery_no_progress_counts),
            "recovery_guidance": dict(recovery_guidance),
            "active_executions": active_rows,
            "terminal": terminal,
        }
        # Work Graph migration metadata is an append-only audit overlay. Runtime
        # checkpoint refreshes must preserve it exactly; otherwise the first
        # post-migration resume would erase evidence lineage and migration history.
        if isinstance(existing_checkpoint, dict):
            for key in (
                "graph_migrations",
                "work_unit_evidence_lineage",
                "reconciliation_decisions",
                "checkpoint_administration",
                "execution_profile_history",
            ):
                if key in existing_checkpoint:
                    payload[key] = deepcopy(existing_checkpoint[key])
        self._checkpoint_store.save(orchestration_id, payload)

    @staticmethod
    def _request_to_payload(request: ProjectOrchestrationRequest) -> dict:
        policy = request.execution_policy
        return {
            "objective": request.objective,
            "agent": request.agent,
            "planner_agent": request.planner_agent,
            "execution_profile_snapshot": request.execution_profile_snapshot,
            "scope": request.scope,
            "project_id": request.project_id,
            "context": list(request.context),
            "constraints": list(request.constraints),
            "concurrency_mode": request.concurrency_mode.value,
            "max_concurrency": request.max_concurrency,
            "worker_observation_interval_seconds": (
                request.worker_observation_interval_seconds
            ),
            "worker_soft_stall_seconds": request.worker_soft_stall_seconds,
            "worker_stall_overflow_slots": request.worker_stall_overflow_slots,
            "max_work_units": request.max_work_units,
            "max_waves": request.max_waves,
            "max_attempts_per_work_unit": request.max_attempts_per_work_unit,
            "max_strategies_per_work_unit": request.max_strategies_per_work_unit,
            "max_replans": request.max_replans,
            "persistent_recovery": request.persistent_recovery,
            "recovery_loop_mode": request.recovery_loop_mode.value,
            "acceptance_mode": request.acceptance_mode.value,
            "max_idle_without_worker_seconds": (
                request.max_idle_without_worker_seconds
            ),
            "recovery_human_consultation": request.recovery_human_consultation,
            "max_recovery_epochs": request.max_recovery_epochs,
            "max_stalled_recovery_cycles": request.max_stalled_recovery_cycles,
            "pragmatic_low_criticality_acceptance": (
                request.pragmatic_low_criticality_acceptance
            ),
            "recovery_strategist_agent": request.recovery_strategist_agent,
            "learning_after_successful_retest": request.learning_after_successful_retest,
            "dependency_context_chars": request.dependency_context_chars,
            "human_approved": request.human_approved,
            "execution_policy": {
                "autonomy": policy.autonomy.value,
                "allowed_side_effects": list(policy.allowed_side_effects),
                "denied_tools": list(policy.denied_tools),
                "require_independent_review": policy.require_independent_review,
            },
        }

    @classmethod
    def _request_from_checkpoint(
        cls,
        checkpoint: dict,
    ) -> ProjectOrchestrationRequest:
        orchestration_id = cls._require_str(checkpoint, "orchestration_id")
        raw = checkpoint.get("request")
        if not isinstance(raw, dict):
            raise ProjectOrchestrationError(
                "Checkpoint is missing the orchestration request."
            )
        policy_raw = raw.get("execution_policy")
        if not isinstance(policy_raw, dict):
            raise ProjectOrchestrationError(
                "Checkpoint is missing the execution policy."
            )
        try:
            policy = ExecutionPolicy(
                autonomy=AutonomyClass(
                    cls._require_str(policy_raw, "autonomy")
                ),
                allowed_side_effects=tuple(
                    cls._require_string_list(
                        policy_raw, "allowed_side_effects"
                    )
                ),
                denied_tools=tuple(
                    cls._require_string_list(policy_raw, "denied_tools")
                ),
                require_independent_review=bool(
                    policy_raw.get("require_independent_review", False)
                ),
            )
            plan_raw = checkpoint.get("plan")
            phase = str(checkpoint.get("phase") or "")
            if isinstance(plan_raw, dict):
                plan = cls._plan_from_payload(plan_raw)
            elif phase == "ADMITTED":
                plan = None
            else:
                raise ProjectOrchestrationError(
                    "Checkpoint is missing the project plan."
                )
            planner_agent = raw.get("planner_agent")
            if planner_agent is not None and not isinstance(planner_agent, str):
                raise ProjectOrchestrationError(
                    "Checkpoint planner_agent is invalid."
                )

            # Concurrency provenance was introduced after early project
            # checkpoints had already persisted a bare integer. Those legacy
            # values are treated as AUTO hints, not permanent operator locks.
            # This preserves forward progress for old serial orchestrations
            # while every new FIXED constraint is explicit and durable.
            concurrency_mode_raw = raw.get("concurrency_mode")
            if concurrency_mode_raw is None:
                concurrency_mode = ConcurrencyMode.AUTO
                max_concurrency = max(
                    4,
                    cls._require_nonnegative_int(raw, "max_concurrency"),
                )
            else:
                concurrency_mode = ConcurrencyMode(str(concurrency_mode_raw))
                max_concurrency = cls._require_nonnegative_int(
                    raw, "max_concurrency"
                )

            return ProjectOrchestrationRequest(
                objective=cls._require_str(raw, "objective"),
                orchestration_id=orchestration_id,
                agent=cls._require_str(raw, "agent"),
                planner_agent=planner_agent,
                execution_profile_snapshot=(
                    raw.get("execution_profile_snapshot")
                    if isinstance(raw.get("execution_profile_snapshot"), dict)
                    else None
                ),
                scope=str(raw.get("scope") or ""),
                project_id=str(raw.get("project_id") or ""),
                context=tuple(cls._require_string_list(raw, "context")),
                constraints=tuple(
                    cls._require_string_list(raw, "constraints")
                ),
                concurrency_mode=concurrency_mode,
                max_concurrency=max_concurrency,
                worker_observation_interval_seconds=(
                    cls._require_nonnegative_int(
                        raw, "worker_observation_interval_seconds"
                    )
                    if "worker_observation_interval_seconds" in raw
                    else 5
                ),
                worker_soft_stall_seconds=(
                    cls._require_nonnegative_int(
                        raw, "worker_soft_stall_seconds"
                    )
                    if "worker_soft_stall_seconds" in raw
                    else 90
                ),
                worker_stall_overflow_slots=(
                    cls._require_nonnegative_int(
                        raw, "worker_stall_overflow_slots"
                    )
                    if "worker_stall_overflow_slots" in raw
                    else 1
                ),
                max_work_units=cls._require_nonnegative_int(
                    raw, "max_work_units"
                ),
                max_waves=cls._require_nonnegative_int(raw, "max_waves"),
                max_attempts_per_work_unit=cls._require_nonnegative_int(
                    raw, "max_attempts_per_work_unit"
                ),
                max_strategies_per_work_unit=(
                    cls._require_nonnegative_int(
                        raw, "max_strategies_per_work_unit"
                    )
                    if "max_strategies_per_work_unit" in raw
                    else 2
                ),
                max_replans=cls._require_nonnegative_int(raw, "max_replans"),
                persistent_recovery=bool(raw.get("persistent_recovery", False)),
                recovery_loop_mode=RecoveryLoopMode(
                    str(raw.get("recovery_loop_mode") or RecoveryLoopMode.ENABLED.value)
                ),
                acceptance_mode=AcceptanceMode(
                    str(raw.get("acceptance_mode") or AcceptanceMode.AUTO.value)
                ),
                max_idle_without_worker_seconds=(
                    cls._require_nonnegative_int(
                        raw, "max_idle_without_worker_seconds"
                    )
                    if "max_idle_without_worker_seconds" in raw
                    else 30
                ),
                recovery_human_consultation=bool(
                    raw.get("recovery_human_consultation", True)
                ),
                max_recovery_epochs=(
                    cls._require_nonnegative_int(raw, "max_recovery_epochs")
                    if "max_recovery_epochs" in raw
                    else 0
                ),
                max_stalled_recovery_cycles=(
                    cls._require_nonnegative_int(
                        raw, "max_stalled_recovery_cycles"
                    )
                    if "max_stalled_recovery_cycles" in raw
                    else 3
                ),
                pragmatic_low_criticality_acceptance=bool(
                    raw.get("pragmatic_low_criticality_acceptance", True)
                ),
                recovery_strategist_agent=(
                    str(raw.get("recovery_strategist_agent"))
                    if raw.get("recovery_strategist_agent") is not None
                    else None
                ),
                learning_after_successful_retest=bool(
                    raw.get("learning_after_successful_retest", True)
                ),
                dependency_context_chars=cls._require_nonnegative_int(
                    raw, "dependency_context_chars"
                ),
                execution_policy=policy,
                human_approved=bool(raw.get("human_approved", False)),
                plan=plan,
            )
        except (ValueError, TypeError) as exc:
            if isinstance(exc, ProjectOrchestrationError):
                raise
            raise ProjectOrchestrationError(
                "Checkpoint orchestration request is invalid."
            ) from exc

    @staticmethod
    def _plan_to_payload(plan: ProjectExecutionPlan) -> dict:
        return {
            "summary": plan.summary,
            "work_units": [
                {
                    "id": item.id,
                    "objective": item.objective,
                    "role": item.role,
                    "scope": item.scope,
                    "kind": item.kind.value,
                    "required_capabilities": list(item.required_capabilities),
                    "requested_skills": list(item.requested_skills),
                    "tools": list(item.tools),
                    "inputs": list(item.inputs),
                    "expected_output": list(item.expected_output),
                    "acceptance_criteria": list(item.acceptance_criteria),
                    "requested_side_effects": list(item.requested_side_effects),
                    "write_paths": list(item.write_paths),
                    "priority": item.priority,
                    "criticality": item.criticality,
                    "parallel_safe": item.parallel_safe,
                    "release_delivery": item.release_delivery,
                    "reconciles_work_unit_id": item.reconciles_work_unit_id,
                }
                for item in plan.work_units
            ],
            "dependencies": [
                {
                    "source_id": item.source_id,
                    "target_id": item.target_id,
                    "required": item.required,
                    "condition": item.condition,
                }
                for item in plan.dependencies
            ],
        }

    @classmethod
    def _plan_from_payload(cls, payload: dict) -> ProjectExecutionPlan:
        raw_units = cls._require_list(payload, "work_units")
        raw_dependencies = cls._require_list(payload, "dependencies")
        try:
            units = []
            for raw in raw_units:
                units.append(
                    PlannedWorkUnit(
                        id=cls._require_str(raw, "id"),
                        objective=cls._require_str(raw, "objective"),
                        role=cls._require_str(raw, "role"),
                        scope=str(raw.get("scope") or ""),
                        kind=WorkUnitKind(cls._require_str(raw, "kind")),
                        required_capabilities=tuple(
                            cls._require_string_list(
                                raw, "required_capabilities"
                            )
                        ),
                        requested_skills=tuple(
                            cls._require_string_list(raw, "requested_skills")
                        ),
                        tools=tuple(cls._require_string_list(raw, "tools")),
                        inputs=tuple(cls._require_string_list(raw, "inputs")),
                        expected_output=tuple(
                            cls._require_string_list(raw, "expected_output")
                        ),
                        acceptance_criteria=tuple(
                            cls._require_string_list(
                                raw, "acceptance_criteria"
                            )
                        ),
                        requested_side_effects=tuple(
                            cls._require_string_list(
                                raw, "requested_side_effects"
                            )
                        ),
                        write_paths=tuple(
                            cls._require_string_list(raw, "write_paths")
                        ),
                        priority=cls._require_nonnegative_int(raw, "priority"),
                        criticality=cls._require_nonnegative_int(
                            raw, "criticality"
                        ),
                        parallel_safe=bool(raw.get("parallel_safe", False)),
                        release_delivery=bool(raw.get("release_delivery", False)),
                        reconciles_work_unit_id=(
                            str(raw.get("reconciles_work_unit_id")).strip()
                            if raw.get("reconciles_work_unit_id") is not None
                            else None
                        ),
                    )
                )
            dependencies = []
            for raw in raw_dependencies:
                condition = raw.get("condition")
                if condition is not None and not isinstance(condition, str):
                    raise ProjectOrchestrationError(
                        "Checkpoint dependency condition is invalid."
                    )
                dependencies.append(
                    PlannedDependency(
                        source_id=cls._require_str(raw, "source_id"),
                        target_id=cls._require_str(raw, "target_id"),
                        required=bool(raw.get("required", True)),
                        condition=condition,
                    )
                )
            return ProjectExecutionPlan(
                summary=cls._require_str(payload, "summary"),
                work_units=tuple(units),
                dependencies=tuple(dependencies),
            )
        except (ValueError, TypeError) as exc:
            if isinstance(exc, ProjectOrchestrationError):
                raise
            raise ProjectOrchestrationError(
                "Checkpoint project plan is invalid."
            ) from exc

    @classmethod
    def _restore_work_unit_states(
        cls,
        work_units: dict[str, WorkUnit],
        checkpoint: dict,
    ) -> None:
        raw = checkpoint.get("work_unit_states")
        if not isinstance(raw, dict) or set(raw) != set(work_units):
            raise ProjectOrchestrationError(
                "Checkpoint Work Unit state set does not match the project plan."
            )
        try:
            for work_unit_id, value in raw.items():
                work_units[work_unit_id].state = WorkUnitState(value)
        except (ValueError, TypeError) as exc:
            raise ProjectOrchestrationError(
                "Checkpoint contains an invalid Work Unit state."
            ) from exc

    @classmethod
    def _restore_dependency_states(
        cls,
        dependencies: Sequence[Dependency],
        checkpoint: dict,
    ) -> None:
        rows = cls._require_list(checkpoint, "dependency_states")
        state_by_edge = {}
        for row in rows:
            key = (
                cls._require_str(row, "source_id"),
                cls._require_str(row, "target_id"),
                bool(row.get("required", True)),
            )
            if key in state_by_edge:
                raise ProjectOrchestrationError(
                    "Checkpoint contains duplicate dependency state."
                )
            state_by_edge[key] = cls._require_str(row, "status")
        expected = {
            (item.source_id, item.target_id, item.required) for item in dependencies
        }
        if set(state_by_edge) != expected:
            raise ProjectOrchestrationError(
                "Checkpoint dependency state set does not match the project plan."
            )
        try:
            for item in dependencies:
                item.status = DependencyStatus(
                    state_by_edge[
                        (item.source_id, item.target_id, item.required)
                    ]
                )
        except ValueError as exc:
            raise ProjectOrchestrationError(
                "Checkpoint contains an invalid dependency state."
            ) from exc

    @staticmethod
    def _record_to_payload(item: WorkUnitExecutionRecord) -> dict:
        return {
            "work_unit_id": item.work_unit_id,
            "role": item.role,
            "wave": item.wave,
            "attempt": item.attempt,
            "status": item.status,
            "skills": list(item.skills),
            "execution_id": item.execution_id,
            "external_id": item.external_id,
            "runtime_status": item.runtime_status,
            "verdict": item.verdict,
            "output": item.output,
            "result_ref": item.result_ref,
            "result_authoritative": item.result_authoritative,
            "release_manifest_path": item.release_manifest_path,
            "release_artifact_path": item.release_artifact_path,
            "release_report_path": item.release_report_path,
            "release_version": item.release_version,
            "release_size_bytes": item.release_size_bytes,
            "release_sha256": item.release_sha256,
            "reason": item.reason,
            "strategy": item.strategy,
        }

    @classmethod
    def _record_from_payload(cls, raw: dict) -> WorkUnitExecutionRecord:
        def optional(name: str) -> str | None:
            value = raw.get(name)
            if value is None:
                return None
            if not isinstance(value, str):
                raise ProjectOrchestrationError(
                    f"Checkpoint record field '{name}' is invalid."
                )
            return value

        return WorkUnitExecutionRecord(
            work_unit_id=cls._require_str(raw, "work_unit_id"),
            role=cls._require_str(raw, "role"),
            wave=cls._require_nonnegative_int(raw, "wave"),
            attempt=cls._require_nonnegative_int(raw, "attempt"),
            status=cls._require_str(raw, "status"),
            skills=tuple(cls._require_string_list(raw, "skills")),
            execution_id=optional("execution_id"),
            external_id=optional("external_id"),
            runtime_status=optional("runtime_status"),
            verdict=optional("verdict"),
            output=str(raw.get("output") or ""),
            result_ref=optional("result_ref"),
            result_authoritative=bool(
                raw.get("result_authoritative", False)
            ),
            release_manifest_path=optional("release_manifest_path"),
            release_artifact_path=optional("release_artifact_path"),
            release_report_path=optional("release_report_path"),
            release_version=optional("release_version"),
            release_size_bytes=(
                int(raw["release_size_bytes"])
                if raw.get("release_size_bytes") is not None
                else None
            ),
            release_sha256=optional("release_sha256"),
            reason=str(raw.get("reason") or ""),
            strategy=(
                cls._require_nonnegative_int(raw, "strategy")
                if "strategy" in raw
                else 1
            ),
        )

    @staticmethod
    def _wave_to_payload(item: ParallelWaveRecord) -> dict:
        return {
            "wave": item.wave,
            "ready_work_unit_ids": list(item.ready_work_unit_ids),
            "selected_work_unit_ids": list(item.selected_work_unit_ids),
            "conflict_deferred_ids": list(item.conflict_deferred_ids),
        }

    @classmethod
    def _wave_from_payload(cls, raw: dict) -> ParallelWaveRecord:
        return ParallelWaveRecord(
            wave=cls._require_nonnegative_int(raw, "wave"),
            ready_work_unit_ids=tuple(
                cls._require_string_list(raw, "ready_work_unit_ids")
            ),
            selected_work_unit_ids=tuple(
                cls._require_string_list(raw, "selected_work_unit_ids")
            ),
            conflict_deferred_ids=tuple(
                cls._require_string_list(raw, "conflict_deferred_ids")
            ),
        )

    @classmethod
    def _restore_int_map(
        cls,
        checkpoint: dict,
        name: str,
        expected_keys: Sequence[str],
    ) -> dict[str, int]:
        raw = checkpoint.get(name)
        if not isinstance(raw, dict) or set(raw) != set(expected_keys):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' does not match Work Units."
            )
        result = {}
        for key, value in raw.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ProjectOrchestrationError(
                    f"Checkpoint field '{name}' contains an invalid count."
                )
            result[str(key)] = value
        return result

    @classmethod
    def _restore_strategy_generations(
        cls,
        checkpoint: dict,
        expected_keys: Sequence[str],
    ) -> dict[str, int]:
        raw = checkpoint.get("strategy_generations")
        if raw is None:
            # Backward compatibility for checkpoints produced by recovery #47
            # before strategy generations were persisted.
            return {str(key): 1 for key in expected_keys}
        restored = cls._restore_int_map(
            {"strategy_generations": raw},
            "strategy_generations",
            expected_keys,
        )
        if any(value < 1 for value in restored.values()):
            raise ProjectOrchestrationError(
                "Checkpoint strategy generations must be at least 1."
            )
        return restored

    @classmethod
    def _restore_optional_int_map(
        cls,
        checkpoint: dict,
        name: str,
        expected_keys: Sequence[str],
        *,
        default: int,
    ) -> dict[str, int]:
        raw = checkpoint.get(name)
        if raw is None:
            return {str(key): default for key in expected_keys}
        return cls._restore_int_map({name: raw}, name, expected_keys)

    @staticmethod
    def _restore_str_map_optional(checkpoint: dict, name: str) -> dict[str, str]:
        raw = checkpoint.get(name)
        if raw is None:
            return {}
        if not isinstance(raw, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in raw.items()
        ):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' contains invalid values."
            )
        return dict(raw)

    @staticmethod
    def _restore_str_map(checkpoint: dict, name: str) -> dict[str, str]:
        raw = checkpoint.get(name)
        if not isinstance(raw, dict):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' must be an object."
            )
        if any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in raw.items()
        ):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' contains invalid values."
            )
        return dict(raw)

    @staticmethod
    def _require_list(payload: dict, name: str) -> list[dict]:
        value = payload.get(name)
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' must be a list of objects."
            )
        return value

    @staticmethod
    def _require_string_list(payload: dict, name: str) -> list[str]:
        value = payload.get(name)
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' must be a list of strings."
            )
        return value

    @staticmethod
    def _require_str(payload: dict, name: str) -> str:
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' must be a non-empty string."
            )
        return value

    @staticmethod
    def _require_nonnegative_int(payload: dict, name: str) -> int:
        value = payload.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ProjectOrchestrationError(
                f"Checkpoint field '{name}' must be a non-negative integer."
            )
        return value

    @staticmethod
    def _result_from_state(
        *,
        orchestration_id: str,
        plan: ProjectExecutionPlan,
        work_units: dict[str, WorkUnit],
        records: Sequence[WorkUnitExecutionRecord],
        dispatch_records: Sequence[ParallelWaveRecord],
        max_parallelism_observed: int,
        replan_count: int,
    ) -> ProjectOrchestrationResult:
        completed_ids = tuple(
            sorted(
                key
                for key, item in work_units.items()
                if item.state is WorkUnitState.COMPLETED
            )
        )
        blocked_ids = tuple(
            sorted(
                key
                for key, item in work_units.items()
                if item.state is WorkUnitState.BLOCKED
            )
        )
        recovery_required_ids = tuple(
            sorted(
                key
                for key, item in work_units.items()
                if item.state is WorkUnitState.RECOVERY_REQUIRED
            )
        )
        unfinished_ids = tuple(
            sorted(
                key
                for key, item in work_units.items()
                if item.state
                not in {
                    WorkUnitState.COMPLETED,
                    WorkUnitState.CANCELLED,
                    WorkUnitState.BLOCKED,
                }
            )
        )
        if len(completed_ids) == len(work_units):
            status = ProjectRunStatus.COMPLETED
        elif recovery_required_ids and not blocked_ids:
            status = ProjectRunStatus.RECOVERY_REQUIRED
        elif completed_ids:
            status = ProjectRunStatus.PARTIAL
        else:
            status = ProjectRunStatus.BLOCKED
        return ProjectOrchestrationResult(
            orchestration_id=orchestration_id,
            status=status,
            plan_summary=plan.summary,
            work_unit_count=len(work_units),
            completed_work_unit_ids=completed_ids,
            blocked_work_unit_ids=blocked_ids,
            unfinished_work_unit_ids=unfinished_ids,
            records=tuple(records),
            waves=tuple(dispatch_records),
            max_parallelism_observed=max_parallelism_observed,
            replan_count=replan_count,
            recovery_required_work_unit_ids=recovery_required_ids,
        )

    def _build_continuous_assignment(
        self,
        *,
        attempt: int,
        strategy_generation: int,
        **kwargs,
    ) -> WorkAssignment:
        assignment = super()._build_assignment(**kwargs)
        task = assignment.task_package
        strategy_context = (
            f"Adaptive strategy generation: {strategy_generation}. "
            "Generation 1 is the initial strategy."
        )
        if strategy_generation > 1:
            strategy_context += (
                " A previous strategy exhausted its bounded attempts. This is "
                "a replacement strategy: inspect current WIP and prior feedback "
                "first, preserve valid work, and use a materially different "
                "problem-solving approach rather than repeating the exhausted one."
            )
        unique_task = replace(
            task,
            task_id=(
                f"{task.task_id}:strategy:{strategy_generation}:"
                f"attempt-number:{attempt}"
            ),
            context=(*task.context, strategy_context),
        )
        return WorkAssignment(
            work_unit=assignment.work_unit,
            configuration=assignment.configuration,
            task_package=unique_task,
        )

    @classmethod
    def _select_continuous_frontier(
        cls,
        *,
        ready_ids: Sequence[str],
        specs: dict[str, PlannedWorkUnit],
        active_ids: Sequence[str],
        max_new_workers: int,
    ) -> tuple[list[str], list[str]]:
        selected: list[str] = []
        deferred: list[str] = []
        active_specs = tuple(specs[work_unit_id] for work_unit_id in active_ids)

        for work_unit_id in ready_ids:
            if len(selected) >= max_new_workers:
                deferred.append(work_unit_id)
                continue
            candidate = specs[work_unit_id]
            compatible_with_active = all(
                cls._can_share_wave(candidate, active_spec)
                for active_spec in active_specs
            )
            compatible_with_new = all(
                cls._can_share_wave(candidate, specs[selected_id])
                for selected_id in selected
            )
            if compatible_with_active and compatible_with_new:
                selected.append(work_unit_id)
            else:
                deferred.append(work_unit_id)

        return selected, deferred

    def _preflight_skill_sets_progressive(
        self,
        specs: dict[str, PlannedWorkUnit],
        agent_id: str,
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
        """Resolve skills per Work Unit so one bad declaration cannot stop the project."""
        resolved: dict[str, tuple[str, ...]] = {}
        failures: dict[str, str] = {}
        for work_unit_id, spec in specs.items():
            try:
                resolved[work_unit_id] = self._preflight_skill_sets(
                    {work_unit_id: spec},
                    agent_id,
                )[work_unit_id]
            except SkillResolutionError as exc:
                resolved[work_unit_id] = ()
                failures[work_unit_id] = " ".join(str(exc).split())[:500]
        return resolved, failures

    @staticmethod
    def _executor_capacity(request: ProjectOrchestrationRequest) -> int:
        """Return the controller thread capacity for the configured policy.

        AUTO keeps a small overflow reserve so a soft-stalled worker cannot
        monopolize all execution capacity. FIXED is an explicit hard ceiling.
        """
        if request.concurrency_mode is ConcurrencyMode.FIXED:
            return request.max_concurrency
        return min(
            32,
            request.max_concurrency + request.worker_stall_overflow_slots,
        )

    @staticmethod
    def _effective_concurrency_limit(
        request: ProjectOrchestrationRequest,
        *,
        ready_count: int,
        active_count: int,
        soft_stalled_count: int,
    ) -> int:
        """Choose useful concurrency without requiring operator micromanagement.

        AUTO treats max_concurrency as the normal ceiling. When a worker has
        crossed the soft-stall window and independent READY work exists, a
        bounded overflow slot keeps throughput moving without cancelling or
        duplicating the stalled execution. FIXED never exceeds the explicit
        operator limit.
        """
        if request.concurrency_mode is ConcurrencyMode.FIXED:
            return request.max_concurrency

        useful = min(
            request.max_concurrency,
            max(1, ready_count + active_count),
        )
        if (
            ready_count > 0
            and soft_stalled_count > 0
            and active_count >= useful
            and request.worker_stall_overflow_slots > 0
        ):
            useful = min(
                32,
                request.max_concurrency
                + min(
                    request.worker_stall_overflow_slots,
                    soft_stalled_count,
                ),
            )
        return useful

    @staticmethod
    def _effective_wave_budget(
        request: ProjectOrchestrationRequest,
        work_unit_count: int,
    ) -> int:
        """Scale the dispatch budget with graph size and bounded retry policy.

        max_waves remains a floor/operator hint. Large serial graphs should not
        become impossible merely because their valid Work Unit count exceeds an
        old small default.
        """
        retry_factor = max(
            1,
            request.max_attempts_per_work_unit
            * request.max_strategies_per_work_unit,
        )
        projected = max(1, work_unit_count) * retry_factor
        return min(256, max(request.max_waves, projected))

    def _handle_runtime_result_error(
        self,
        *,
        outcome: DispatchOutcome,
        error: Exception,
        generation: int,
        specs: dict[str, PlannedWorkUnit],
        work_units: dict[str, WorkUnit],
        skill_sets: dict[str, tuple[str, ...]],
        attempts: dict[str, int],
        strategy_generations: dict[str, int],
        records: list[WorkUnitExecutionRecord],
        revision_feedback: dict[str, str],
        max_attempts: int,
        max_strategies: int,
    ) -> bool:
        assert outcome.claim is not None
        work_unit_id = outcome.work_unit_id
        # A timeout is only evidence that an observer stopped. Never free a
        # lease and create a competing writer unless the actual executor is
        # verified terminal after the abort attempt.
        if isinstance(error, ExecutionLivenessTimeout):
            confirmed = False
            if outcome.execution is not None:
                try:
                    actual = self._runtime.get_status(outcome.execution)
                    confirmed = actual in {
                        AgentRuntimeStatus.CANCELLED, AgentRuntimeStatus.FAILED,
                    }
                except Exception:
                    confirmed = False
            if not confirmed:
                work_unit = work_units[work_unit_id]
                work_unit.mark_blocked()
                records.append(WorkUnitExecutionRecord(
                    work_unit_id=work_unit_id,
                    role=specs[work_unit_id].role,
                    wave=generation,
                    attempt=attempts[work_unit_id],
                    status=WorkUnitState.BLOCKED.value,
                    skills=skill_sets[work_unit_id],
                    execution_id=(outcome.execution.id if outcome.execution else None),
                    external_id=(
                        outcome.execution.external_id if outcome.execution else None
                    ),
                    verdict=EvaluationVerdict.BLOCKED.value,
                    reason="executor-termination-unconfirmed:no-unsafe-redispatch",
                    strategy=strategy_generations[work_unit_id],
                ))
                return False
        self._claims.release(outcome.claim)
        work_unit = work_units[work_unit_id]
        if work_unit.state is WorkUnitState.RUNNING:
            work_unit.start_evaluation()
            work_unit.require_revision()
        infra = str(error) == "INFRASTRUCTURE_UNAVAILABLE"
        if infra or "PROFILE_MODEL_CAPACITY_EXHAUSTED" in str(error):
            # No silent retries on the same depleted model and no direct
            # coordinator escalation to evade profile quota constraints.
            work_unit.mark_blocked()
            records.append(WorkUnitExecutionRecord(
                work_unit_id=work_unit_id,
                role=specs[work_unit_id].role,
                wave=generation,
                attempt=attempts[work_unit_id],
                status=WorkUnitState.BLOCKED.value,
                skills=skill_sets[work_unit_id],
                execution_id=(outcome.execution.id if outcome.execution else None),
                external_id=(outcome.execution.external_id if outcome.execution else None),
                verdict="RETURNED",
                reason="INFRASTRUCTURE_UNAVAILABLE" if infra else "PROFILE_MODEL_CAPACITY_EXHAUSTED: primary and authorized secondary unavailable",
                strategy=strategy_generations[work_unit_id],
            ))
            revision_feedback[work_unit_id] = (
                "INFRASTRUCTURE_UNAVAILABLE: verify connectivity before resume" if infra else
                "PROFILE_MODEL_CAPACITY_EXHAUSTED: no permitted language model "
                "capacity. Resume only after the provider budget is restored, "
                "with explicit governed authorization."
            )
            return False
        reason = f"runtime-result-error:{error}"
        record = WorkUnitExecutionRecord(
            work_unit_id=work_unit_id,
            role=specs[work_unit_id].role,
            wave=generation,
            attempt=attempts[work_unit_id],
            status=work_unit.state.value,
            skills=skill_sets[work_unit_id],
            execution_id=(outcome.execution.id if outcome.execution else None),
            external_id=(
                outcome.execution.external_id if outcome.execution else None
            ),
            reason=reason,
            strategy=strategy_generations[work_unit_id],
        )
        record, _ = self._apply_strategy_exhaustion(
            record=record,
            work_unit=work_unit,
            attempts=attempts,
            strategy_generations=strategy_generations,
            work_unit_id=work_unit_id,
            max_attempts=max_attempts,
            max_strategies=max_strategies,
        )
        feedback = record.reason
        if record.reason.startswith("strategy-exhausted:"):
            feedback = (
                "The previous runtime strategy exhausted its bounded attempts. "
                "Use a different recovery approach while preserving current WIP. "
                + feedback
            )
        revision_feedback[work_unit_id] = feedback
        records.append(record)
        return work_unit.state is WorkUnitState.RECOVERY_REQUIRED

    @staticmethod
    def _apply_strategy_exhaustion(
        *,
        record: WorkUnitExecutionRecord,
        work_unit: WorkUnit,
        attempts: dict[str, int],
        strategy_generations: dict[str, int],
        work_unit_id: str,
        max_attempts: int,
        max_strategies: int,
    ) -> tuple[WorkUnitExecutionRecord, bool]:
        current_strategy = strategy_generations[work_unit_id]
        record = replace(record, strategy=current_strategy)
        if (
            work_unit.state is not WorkUnitState.REVISION_REQUIRED
            or attempts[work_unit_id] < max_attempts
        ):
            return record, False

        if current_strategy < max_strategies:
            next_strategy = current_strategy + 1
            strategy_generations[work_unit_id] = next_strategy
            attempts[work_unit_id] = 0
            return (
                replace(
                    record,
                    reason=(
                        f"strategy-exhausted:{current_strategy}:"
                        f"replacement:{next_strategy}:{record.reason}"
                    ),
                ),
                False,
            )

        work_unit.mark_recovery_required()
        return (
            replace(
                record,
                status=WorkUnitState.RECOVERY_REQUIRED.value,
                reason=(
                    "recovery-required:strategies-exhausted:"
                    f"{current_strategy}:{record.reason}"
                ),
            ),
            True,
        )

    @staticmethod
    def _validate_replanned_edges(
        *,
        old_edges: set[tuple[str, str, bool]],
        dependencies: Sequence[Dependency],
        work_units: dict[str, WorkUnit],
    ) -> None:
        for dependency in dependencies:
            edge = (
                dependency.source_id,
                dependency.target_id,
                dependency.required,
            )
            if edge in old_edges or not dependency.required or dependency.is_satisfied:
                continue
            target = work_units[dependency.target_id]
            if target.state in {
                WorkUnitState.RUNNING,
                WorkUnitState.EVALUATING,
                WorkUnitState.COMPLETED,
            }:
                raise ProjectOrchestrationError(
                    "Replanning cannot add an unsatisfied required prerequisite "
                    f"to already-started Work Unit '{dependency.target_id}'."
                )
