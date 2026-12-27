from __future__ import annotations

import argparse
from adaptive_orchestrator.local_gateway import gateway_token
import json
import os
import subprocess
import sys
import time
from uuid import uuid4
from application.observability import JsonlObservabilitySink, NullObservabilitySink, ObservabilitySink, canonical_observability_path
from pathlib import Path
from typing import Sequence

from adaptive_orchestrator.resilient_project_orchestration import (
    RunResilientProjectOrchestration as RunContinuousProjectOrchestration,
)
from application.execution_liveness import (
    ExecutionLiveness,
    ExecutionLivenessMonitor,
    ExecutionLivenessState,
    ExecutionLivenessTimeout,
)
from application.run_orchestration import (
    RunOrchestration,
    RunOrchestrationError,
    RunOrchestrationRequest,
)
from application.engineering import Baseline
from application.governed_takeover import GovernedTakeoverStore, GovernedTakeoverError
from application.investigation_strategy import RuntimeRecoveryStrategist
from application.persistent_recovery import PersistentRecoveryCoordinator
from application.learning_analysis import RuntimeSuccessfulRetestLearningAnalyst
from application.orchestration_supervisor import ProjectOrchestrationSupervisor
from application.new_project_admission_guard import (
    govern_prior_projects, project_admission_lock,
    PriorProjectNotQuiescentError, ProjectAdmissionBusyError,
)
from application.checkpoint_administration import (
    CheckpointAdministrationError,
    CheckpointAdministrationAction,
    CheckpointAdministrator,
)
from application.run_project_orchestration import (
    AcceptanceMode,
    ConcurrencyMode,
    RecoveryLoopMode,
    ProjectOrchestrationError,
    ProjectOrchestrationRequest,
    ProjectRunStatus,
)
from application.runtime_project_planner import (
    ProjectPlanningError,
    ProjectPlanningRequest,
    RuntimeProjectPlanner,
)
from application.skill_resolution import SkillResolutionError
from application.work_graph_migration import (
    WorkGraphMigrationError,
    WorkGraphMigrationService,
    parse_work_graph_migration,
)
from application.reconcile_historical_work_unit import (
    HistoricalWorkUnitReconciliationError,
    ReconcileHistoricalWorkUnit,
    ReconciliationDecision,
)
from application.project_continuation import (
    CreateProjectSuccessor,
    ProjectContinuationError,
)
from domain.evaluation import EvaluationVerdict
from domain.execution_policy import AutonomyClass, ExecutionPolicy
from infrastructure.claim_registry import InMemoryClaimRegistry
from infrastructure.execution_liveness_store import (
    ExecutionLivenessStoreError,
    FileExecutionLivenessStore,
)
from infrastructure.openclaw_adapter import OpenClawAdapter
from infrastructure.project_orchestration_checkpoint import (
    FileProjectOrchestrationCheckpointStore,
    ProjectOrchestrationCheckpointError,
)
from infrastructure.openclaw_gateway_client import (
    GatewayConfig,
    OpenClawGatewayClient,
    OpenClawGatewayError,
)
from infrastructure.result_store import FileResultStore, ResultStoreError
from infrastructure.work_graph_migration_store import FileWorkGraphMigrationStore
from infrastructure.orchestration_control_plane import (
    FileOrchestrationControlPlane,
    OrchestrationControlPlaneError,
)
from infrastructure.skill_registry_loader import (
    SkillRegistryError,
    load_skill_profiles,
)

from adaptive_orchestrator import __version__
from application.execution_profiles import (
    ExecutionProfile, ExecutionProfileError, get_profile,
    list_profiles, save_profile, delete_profile,
    load_selection_policy, set_default_execution_profile, select_new_project_profile,
    load_agent_role_policy, set_default_agent_roles,
    eligible_openclaw_agents, resolve_project_agents,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adaptive-orchestrator",
        description="Run the Adaptive AI Orchestrator through a runtime adapter.",
    )
    parser.add_argument("--version", action="version", version=__version__)

    commands = parser.add_subparsers(dest="command", required=True)

    profile_cmd = commands.add_parser(
        "execution-profile", help="List, inspect and manage run-scoped profiles."
    )
    profile_actions = profile_cmd.add_subparsers(dest="profile_action", required=True)
    profile_actions.add_parser("list")
    profile_actions.add_parser("default")
    set_default_profile = profile_actions.add_parser("set-default")
    set_default_profile.add_argument("name")
    set_default_profile.add_argument("--authorize", action="store_true")
    set_default_profile.add_argument("--actor", required=True)
    set_default_profile.add_argument("--reason", required=True)
    show_profile = profile_actions.add_parser("show")
    show_profile.add_argument("name")
    save = profile_actions.add_parser("save")
    save.add_argument("--file", required=True, help="UTF-8 JSON profile snapshot.")
    delete = profile_actions.add_parser("delete")
    delete.add_argument("name")

    roles_cmd = commands.add_parser(
        "agent-roles", help="Inspect or configure persistent planner/worker defaults."
    )
    roles_actions = roles_cmd.add_subparsers(dest="roles_action", required=True)
    roles_actions.add_parser("default")
    set_roles = roles_actions.add_parser("set-default")
    set_roles.add_argument("--planner", required=True)
    set_roles.add_argument("--worker", required=True)
    set_roles.add_argument("--authorize", action="store_true")
    set_roles.add_argument("--actor", required=True)
    set_roles.add_argument("--reason", required=True)

    run = commands.add_parser(
        "run",
        help="Execute one governed Work Unit through the Adaptive core.",
    )
    _add_single_work_unit_arguments(run)
    dispatch = commands.add_parser("dispatch", help="Dispatch one Work Unit without waiting for its result.")
    _add_single_work_unit_arguments(dispatch)
    wait = commands.add_parser("wait", help="Recover and observe a previously dispatched execution.")
    wait.add_argument("--external-id", required=True)
    wait.add_argument(
        "--heartbeat-interval-seconds",
        type=float,
        default=float(os.environ.get("ADAPTIVE_HEARTBEAT_INTERVAL_SECONDS", "30")),
        help="Seconds between runtime-confirmed liveness observations.",
    )
    wait.add_argument(
        "--liveness-timeout-seconds",
        type=float,
        default=float(os.environ.get("ADAPTIVE_LIVENESS_TIMEOUT_SECONDS", "90")),
        help="Silence window before an execution is marked SUSPECT; it is not cancelled.",
    )
    wait.add_argument(
        "--hard-deadline-seconds",
        type=float,
        default=float(os.environ.get("ADAPTIVE_EXECUTION_HARD_DEADLINE_SECONDS", "600")),
        help="Maximum observer lifetime. Reaching it never redispatches or cancels the run.",
    )
    _add_gateway_arguments(wait)

    orchestrate = commands.add_parser(
        "orchestrate",
        help=(
            "Plan and continuously execute a synchronized multi-Work-Unit project "
            "graph with bounded parallel workers."
        ),
    )
    _add_project_arguments(orchestrate)

    project_status = commands.add_parser(
        "project-status",
        help=(
            "Read the authoritative durable checkpoint for one project "
            "orchestration without dispatching or resuming work."
        ),
    )
    project_status.add_argument("--orchestration-id", required=True)
    project_status.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
    )

    resume_project = commands.add_parser(
        "resume-project",
        help=(
            "Resume a durably checkpointed multi-Work-Unit project without "
            "redispatching already active workers."
        ),
    )
    resume_project.add_argument("--orchestration-id", required=True)
    resume_project.add_argument(
        "--session-id",
        default=os.environ.get("ADAPTIVE_SESSION_ID"),
    )
    resume_project.add_argument("--skill-registry")
    resume_project.add_argument(
        "--recovery-loop-mode",
        choices=[item.value for item in RecoveryLoopMode],
        help="Governed override persisted for this resumed orchestration.",
    )
    resume_project.add_argument(
        "--acceptance-mode",
        choices=[item.value for item in AcceptanceMode],
        help=(
            "Governed override persisted for this resumed orchestration; "
            "LOCAL_DELIVERY accepts only authoritative COMPLETE with local "
            "verification PASS/NOT_RUN evidence and zero blockers."
        ),
    )
    _add_gateway_arguments(resume_project)

    continue_project = commands.add_parser(
        "continue-project",
        help="Create an idempotent successor for a terminal project after a governed clarification.",
    )
    continue_project.add_argument("--predecessor-orchestration-id", required=True)
    continue_project.add_argument("--clarification", required=True)
    continue_project.add_argument("--actor", default="adaptive-cli")
    continue_project.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
    )

    takeover = commands.add_parser(
        "takeover-work-unit",
        help="Request a governed owner/direct or replacement takeover of one existing Work Unit.",
    )
    takeover.add_argument("--orchestration-id", required=True)
    takeover.add_argument("--work-unit-id", required=True)
    takeover.add_argument("--mode", required=True, choices=("direct", "replacement"))
    takeover.add_argument("--owner-agent", help="OpenClaw coordinator agent ID for direct takeover.")
    takeover.add_argument("--reason", required=True)
    takeover.add_argument("--actor", required=True)
    takeover.add_argument(
        "--authorize", action="store_true",
        help="Explicitly authorize ending the current executor and changing ownership.",
    )
    takeover.add_argument(
        "--project-root", default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd()
    )

    switch_profile = commands.add_parser(
        "switch-execution-profile",
        help="Explicitly change a paused/quiescent project's execution profile.",
    )
    switch_profile.add_argument("--orchestration-id", required=True)
    switch_profile.add_argument("--execution-profile", required=True)
    switch_profile.add_argument("--reason", required=True)
    switch_profile.add_argument("--actor", required=True)
    switch_profile.add_argument("--authorize", action="store_true")
    switch_profile.add_argument(
        "--project-root", default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd()
    )

    fallback_direto = commands.add_parser(
        "fallback-direto",
        help="Ask the Adaptive controller to transfer one or all pending Work Units to the coordinator.",
    )
    fallback_direto.add_argument("--orchestration-id", required=True)
    fallback_scope = fallback_direto.add_mutually_exclusive_group(required=True)
    fallback_scope.add_argument("--work-unit-id")
    fallback_scope.add_argument("--all-pending", action="store_true")
    fallback_direto.add_argument("--owner-agent", required=True)
    fallback_direto.add_argument("--reason", required=True)
    fallback_direto.add_argument("--actor", required=True)
    fallback_direto.add_argument("--authorize", action="store_true")
    fallback_direto.add_argument(
        "--project-root", default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd()
    )

    pause_project = commands.add_parser(
        "pause-project",
        help=(
            "Request a graceful pause for a durably checkpointed project. "
            "No new workers are dispatched; active work is allowed to settle."
        ),
    )
    pause_project.add_argument("--orchestration-id", required=True)
    pause_project.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
    )

    reconcile_work_unit = commands.add_parser(
        "reconcile-work-unit",
        help=(
            "Append an evidence-gated ACCEPTED or PRACTICAL_TEST_READY decision "
            "to a historical RETURNED Work Unit while paused and quiescent."
        ),
    )
    reconcile_work_unit.add_argument("--orchestration-id", required=True)
    reconcile_work_unit.add_argument("--work-unit-id", required=True)
    reconcile_work_unit.add_argument(
        "--decision",
        required=True,
        choices=[item.value.lower().replace("_", "-") for item in ReconciliationDecision],
    )
    reconcile_work_unit.add_argument("--reason", required=True)
    reconcile_work_unit.add_argument("--actor", default="adaptive-cli")
    reconcile_work_unit.add_argument(
        "--policy", default="evidence-gated-historical-reconciliation-v1"
    )
    reconcile_work_unit.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
    )

    migrate_graph = commands.add_parser(
        "migrate-work-graph",
        help=(
            "Dry-run or apply one additive, versioned Work Graph migration to a "
            "durably checkpointed non-terminal project."
        ),
    )
    migrate_graph.add_argument("--orchestration-id", required=True)
    migrate_graph.add_argument("--plan", required=True)
    migrate_graph.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Apply the validated migration. Without this flag the command is a "
            "read-only dry-run."
        ),
    )
    migrate_graph.add_argument(
        "--expected-checkpoint-digest",
        help=(
            "Checkpoint digest emitted by the immediately preceding dry-run. "
            "Required with --apply to fail closed on state drift."
        ),
    )
    migrate_graph.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
    )

    supervise_projects = commands.add_parser(
        "supervise-projects",
        help=(
            "Reconcile non-terminal checkpointed projects and resume only those "
            "whose controller heartbeat is missing/stale. Use --watch for an "
            "active persistence loop."
        ),
    )
    supervise_projects.add_argument("--watch", action="store_true")
    supervise_projects.add_argument(
        "--orchestration-id",
        help=(
            "Optionally supervise only one orchestration. This is used by the "
            "detached per-orchestration recovery guardian."
        ),
    )
    supervise_projects.add_argument(
        "--exit-when-terminal",
        action="store_true",
        help="Exit watch mode once the targeted orchestration becomes terminal.",
    )
    supervise_projects.add_argument(
        "--startup-grace-seconds",
        type=float,
        default=90.0,
        help=(
            "How long a targeted watcher may wait for durable admission before "
            "exiting when no checkpoint ever materializes."
        ),
    )
    supervise_projects.add_argument("--interval-seconds", type=float, default=15.0)
    supervise_projects.add_argument("--stale-after-seconds", type=float, default=45.0)
    supervise_projects.add_argument(
        "--session-id",
        default=os.environ.get("ADAPTIVE_SESSION_ID"),
    )
    supervise_projects.add_argument("--skill-registry")
    _add_gateway_arguments(supervise_projects)

    doctor = commands.add_parser(
        "doctor",
        help="Report inbound bridge prerequisites without revealing secrets.",
    )
    doctor.add_argument("--check-gateway", action="store_true",
                        help="Authenticate and query Gateway health without dispatching work.")
    doctor.add_argument(
        "--gateway-url",
        default=os.environ.get("OPENCLAW_GATEWAY_URL", "ws://127.0.0.1:18789"),
    )

    return parser


def _add_single_work_unit_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--objective", required=True)
    parser.add_argument("--session-id", default=os.environ.get("ADAPTIVE_SESSION_ID"))
    parser.add_argument("--agent", default="main")
    parser.add_argument("--skill", action="append", default=[])
    parser.add_argument("--model")
    parser.add_argument("--provider")
    parser.add_argument("--tool", action="append", default=[])
    parser.add_argument("--scope", default="")
    parser.add_argument("--context", action="append", default=[])
    parser.add_argument("--input", action="append", default=[])
    parser.add_argument("--constraint", action="append", default=[])
    parser.add_argument("--expected-output", action="append", default=[])
    parser.add_argument("--accept", action="append", default=[])
    parser.add_argument("--side-effect", action="append", default=[])
    _add_policy_arguments(parser)
    _add_gateway_arguments(parser)


def _add_project_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--objective", required=True)
    parser.add_argument(
        "--orchestration-id",
        help=(
            "Optional caller-allocated project orchestration id. Fresh orchestrate "
            "refuses to reuse an id that already has a durable checkpoint."
        ),
    )
    parser.add_argument("--session-id", default=os.environ.get("ADAPTIVE_SESSION_ID"))
    parser.add_argument(
        "--agent", default=None,
        help="Executor agent; otherwise use the persistent role default for quality profiles.",
    )
    parser.add_argument("--planner-agent")
    parser.add_argument(
        "--execution-profile", default=None,
        help="Named execution profile (default from operator policy; original if unconfigured).",
    )
    parser.add_argument(
        "--authorize-profile-override", action="store_true",
        help="Attest that a human explicitly approved a nondefault execution profile.",
    )
    parser.add_argument("--profile-override-actor")
    parser.add_argument("--profile-override-reason")
    parser.add_argument("--scope", default="")
    parser.add_argument("--project-id", default=os.environ.get("ADAPTIVE_PROJECT_ID"))
    parser.add_argument("--context", action="append", default=[])
    parser.add_argument("--constraint", action="append", default=[])
    parser.add_argument("--skill-registry")
    parser.add_argument("--plan-file")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument(
        "--auto-supervisor",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Start a detached per-orchestration Adaptive supervisor so recovery "
            "continues if the launching controller/session disappears."
        ),
    )
    parser.add_argument(
        "--concurrency-mode",
        choices=[item.value for item in ConcurrencyMode],
        default=ConcurrencyMode.AUTO.value,
        help=(
            "AUTO lets Adaptive choose useful worker parallelism up to the "
            "configured ceiling; FIXED treats --max-concurrency as a hard "
            "operator constraint."
        ),
    )
    parser.add_argument("--max-concurrency", type=int, default=4)
    parser.add_argument(
        "--worker-observation-interval-seconds",
        type=int,
        default=5,
        help=(
            "How often the controller returns from result waiting to reevaluate "
            "ready work and worker progress."
        ),
    )
    parser.add_argument(
        "--worker-soft-stall-seconds",
        type=int,
        default=90,
        help=(
            "After this much time without completion, AUTO mode may use a "
            "bounded overflow slot for independent work without cancelling the "
            "original worker."
        ),
    )
    parser.add_argument(
        "--worker-stall-overflow-slots",
        type=int,
        default=1,
        help=(
            "Maximum temporary AUTO-mode worker slots above max concurrency "
            "while soft-stalled executions are still being observed."
        ),
    )
    parser.add_argument("--max-work-units", type=int, default=64)
    parser.add_argument("--max-waves", type=int, default=24)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument(
        "--max-strategies",
        type=int,
        default=2,
        help=(
            "Maximum distinct worker strategies per Work Unit before "
            "project-level recovery is required."
        ),
    )
    parser.add_argument("--max-replans", type=int, default=2)
    parser.add_argument(
        "--recovery-loop-mode",
        choices=("AUTO", RecoveryLoopMode.ENABLED.value, RecoveryLoopMode.DISABLED.value),
        default="AUTO",
        help=(
            "AUTO recognizes plain-language directives such as 'sem recovery loop' "
            "or 'com recovery loop' inside the project objective/constraints. "
            "ENABLED/DISABLED force the policy explicitly."
        ),
    )
    parser.add_argument(
        "--acceptance-mode",
        choices=[item.value for item in AcceptanceMode],
        default=AcceptanceMode.AUTO.value,
        help=(
            "AUTO releases ordinary low-criticality frontend/UI work for practical "
            "testing when runtime/result integrity is sound; STRICT requires normal "
            "criterion acceptance; PRACTICAL_TEST applies the practical gate to all "
            "low-criticality work; LOCAL_DELIVERY requires authoritative "
            "COMPLETE and explicit local verification with no blockers, while "
            "permitting unavailable external checks to be reported NOT_RUN."
        ),
    )
    parser.add_argument(
        "--max-idle-without-worker-seconds",
        type=int,
        default=30,
        help=(
            "Watchdog ceiling for RUNNING orchestration with actionable work but "
            "no active worker/progress. Heartbeat alone is not progress."
        ),
    )
    parser.add_argument(
        "--recovery-human-consultation",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Allow Recovery Strategist to formulate a concise user question when "
            "human context could materially improve the next recovery attempt."
        ),
    )
    parser.add_argument(
        "--persistent-recovery",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Keep strategy-exhausted technical work in strategist-guided recovery "
            "epochs until success, a governed human/external stop, or developer pause."
        ),
    )
    parser.add_argument(
        "--max-recovery-epochs",
        type=int,
        default=0,
        help="Optional recovery epoch cap; 0 means no fixed cap.",
    )
    parser.add_argument("--recovery-strategist-agent")
    parser.add_argument(
        "--learning-after-successful-retest",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Automatically trigger incident learning/dissemination after a recovery "
            "retest reaches ACCEPTED."
        ),
    )
    parser.add_argument("--dependency-context-chars", type=int, default=6000)
    _add_policy_arguments(parser)
    _add_gateway_arguments(parser)


def _resolve_recovery_loop_mode(args: argparse.Namespace) -> RecoveryLoopMode:
    explicit = str(getattr(args, "recovery_loop_mode", "AUTO") or "AUTO").upper()
    if explicit != "AUTO":
        return RecoveryLoopMode(explicit)

    text = " ".join(
        (
            str(getattr(args, "objective", "") or ""),
            *(str(item) for item in getattr(args, "constraint", ()) or ()),
        )
    ).casefold()
    disabled_phrases = (
        "sem recovery loop",
        "sem o recovery loop",
        "recovery loop desativado",
        "recovery loop desligado",
        "without recovery loop",
        "disable recovery loop",
    )
    enabled_phrases = (
        "com recovery loop",
        "com o recovery loop",
        "recovery loop ativado",
        "recovery loop ligado",
        "with recovery loop",
        "enable recovery loop",
    )
    disabled_at = max((text.rfind(item) for item in disabled_phrases), default=-1)
    enabled_at = max((text.rfind(item) for item in enabled_phrases), default=-1)
    if disabled_at >= 0 or enabled_at >= 0:
        return (
            RecoveryLoopMode.DISABLED
            if disabled_at > enabled_at
            else RecoveryLoopMode.ENABLED
        )
    return RecoveryLoopMode.ENABLED


def _add_policy_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--allow-side-effect", action="append", default=[])
    parser.add_argument("--deny-tool", action="append", default=[])
    parser.add_argument(
        "--autonomy",
        choices=[item.value for item in AutonomyClass],
        default=AutonomyClass.AUTONOMOUS.value,
    )
    parser.add_argument("--human-approved", action="store_true")


def _add_gateway_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("OPENCLAW_GATEWAY_URL", "ws://127.0.0.1:18789"),
    )
    parser.add_argument(
        "--wait-timeout-ms",
        type=int,
        default=int(os.environ.get("ADAPTIVE_GATEWAY_WAIT_TIMEOUT_MS", "120000")),
    )
    parser.add_argument(
        "--project-root",
        default=os.environ.get("ADAPTIVE_PROJECT_ROOT") or os.getcwd(),
        help=(
            "Project root that owns .adaptive/runs. Defaults to ADAPTIVE_PROJECT_ROOT "
            "or the current working directory."
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "execution-profile":
        return _manage_execution_profile(args)
    if args.command == "agent-roles":
        return _manage_agent_roles(args)

    if args.command == "doctor":
        return _doctor(args.gateway_url, args.check_gateway)
    if args.command == "run":
        return _run(args)
    if args.command == "dispatch":
        return _dispatch(args)
    if args.command == "wait":
        return _wait(args)
    if args.command == "orchestrate":
        return _orchestrate(args)
    if args.command == "project-status":
        return _project_status(args)
    if args.command == "resume-project":
        return _resume_project(args)
    if args.command == "continue-project":
        return _continue_project(args)
    if args.command == "pause-project":
        return _pause_project(args)
    if args.command == "takeover-work-unit":
        return _takeover_work_unit(args)
    if args.command == "fallback-direto":
        return _request_direct_fallback(args)
    if args.command == "switch-execution-profile":
        return _switch_execution_profile(args)
    if args.command == "reconcile-work-unit":
        return _reconcile_work_unit(args)
    if args.command == "migrate-work-graph":
        return _migrate_work_graph(args)
    if args.command == "supervise-projects":
        return _supervise_projects(args)

    parser.error(f"Unsupported command: {args.command}")
    return 2


def _doctor(gateway_url: str, check: bool = False) -> int:
    try:
        token = gateway_token(gateway_url)
    except ValueError:
        print(json.dumps({"ok": False, "gateway_token_available": False,
                          "gateway_authenticated": False}))
        return 1
    registry = _find_skill_registry(required=False)
    payload = {
        "ok": True,
        "adaptive_version": __version__,
        "gateway_url": gateway_url,
        "gateway_token_available": bool(token),
        "gateway_password_available": bool(
            os.environ.get("OPENCLAW_GATEWAY_PASSWORD")
        ),
        "skill_registry_available": registry is not None,
        "skill_registry_path": str(registry) if registry is not None else None,
        "auth_note": (
            "Managed mode uses a private local file. Otherwise use OPENCLAW_GATEWAY_TOKEN or "
            "OPENCLAW_GATEWAY_PASSWORD. Credentials are never printed."
        ),
    }
    if check:
        config = GatewayConfig(url=gateway_url, token=token,
                               password=os.getenv("OPENCLAW_GATEWAY_PASSWORD"),
                               timeout_seconds=8)
        try:
            authenticated = bool(token or config.password) and OpenClawGatewayClient(config).check_health()
        except Exception:
            # Never echo server error payloads, which may contain credentials.
            authenticated = False
        payload.update(ok=authenticated, gateway_authenticated=authenticated)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["ok"] else 1


def _run(args: argparse.Namespace) -> int:
    policy = _execution_policy(args)
    observability = JsonlObservabilitySink(canonical_observability_path(), args.session_id)

    try:
        runtime = _runtime(args)
        result = RunOrchestration(
            runtime=runtime,
            claim_registry=InMemoryClaimRegistry(),
            observability=observability,
        ).execute(
            RunOrchestrationRequest(
                objective=args.objective,
                agent=args.agent,
                skills=tuple(args.skill),
                model=args.model,
                provider=args.provider,
                tools=tuple(args.tool),
                scope=args.scope,
                context=tuple(args.context),
                inputs=tuple(args.input),
                constraints=tuple(args.constraint),
                expected_output=tuple(args.expected_output) or ("agent response",),
                acceptance_criteria=_single_work_unit_acceptance_criteria(args),
                execution_policy=policy,
                requested_side_effects=tuple(args.side_effect),
                human_approved=args.human_approved,
            )
        )
    except (
        RunOrchestrationError,
        OpenClawGatewayError,
        ValueError,
        ResultStoreError,
    ) as exc:
        return _print_error(exc)

    accepted = result.verdict is EvaluationVerdict.ACCEPTED
    observability.emit(
        "work_unit_status_changed",
        orchestration_id=result.task_id.removeprefix("task:"),
        work_unit_id=result.work_unit_id,
        execution_id=result.execution_id,
        external_id=result.external_id,
        skills=list(args.skill),
        model=args.model,
        provider=args.provider,
        attempt=1,
        status=result.work_unit_state.value,
        runtime_status=result.runtime_status.value,
        verdict=result.verdict.value,
        usage=RunOrchestration._extract_usage(result.raw_result),
    )
    print(
        json.dumps(
            {
                "ok": accepted,
                "task_id": result.task_id,
                "work_unit_id": result.work_unit_id,
                "execution_id": result.execution_id,
                "external_id": result.external_id,
                "runtime_status": result.runtime_status.value,
                "work_unit_state": result.work_unit_state.value,
                "verdict": result.verdict.value,
                "output": result.output,
                "evidence": list(result.evidence),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if accepted else 3

def _single_work_unit_acceptance_criteria(args: argparse.Namespace) -> tuple[str, ...]:
    """Require a semantic acceptance contract for one-off work.

    ``runtime-completed`` is telemetry, not an acceptance criterion.  Allowing
    it as the implicit default was enough to turn a worker's stopped runtime
    into a false success, bypassing the durable project/recovery path.
    """
    criteria = tuple(item.strip() for item in args.accept if item.strip())
    if not criteria:
        raise ValueError(
            "SINGLE_WORK_UNIT_ACCEPTANCE_REQUIRED: pass one or more literal "
            "--accept criteria, or use orchestrate for project work."
        )
    if "runtime-completed" in criteria:
        raise ValueError(
            "INVALID_ACCEPTANCE_CRITERION: runtime-completed is runtime "
            "telemetry, not semantic acceptance evidence."
        )
    return criteria


def _request_from_args(args: argparse.Namespace) -> RunOrchestrationRequest:
    return RunOrchestrationRequest(objective=args.objective, agent=args.agent, skills=tuple(args.skill), model=args.model, provider=args.provider, tools=tuple(args.tool), scope=args.scope, context=tuple(args.context), inputs=tuple(args.input), constraints=tuple(args.constraint), expected_output=tuple(args.expected_output) or ("agent response",), acceptance_criteria=_single_work_unit_acceptance_criteria(args), execution_policy=_execution_policy(args), requested_side_effects=tuple(args.side_effect), human_approved=args.human_approved)

def _dispatch(args: argparse.Namespace) -> int:
    try:
        result = RunOrchestration(
            runtime=_runtime(args),
            claim_registry=InMemoryClaimRegistry(),
        ).dispatch(_request_from_args(args))
        execution = result.execution
    except (
        RunOrchestrationError,
        OpenClawGatewayError,
        ValueError,
        ResultStoreError,
    ) as exc:
        return _print_error(exc)

    # Liveness persistence happens after the runtime has already accepted the
    # work. Never turn a liveness-file failure into an apparent dispatch
    # failure, because a caller could otherwise redispatch the same task.
    liveness_persisted = True
    liveness_warning = None
    now = time.time()
    try:
        FileExecutionLivenessStore(
            project_root=Path(args.project_root).expanduser().resolve()
        ).write(
            ExecutionLiveness(
                external_id=execution.external_id,
                execution_id=execution.id,
                runtime=execution.runtime,
                state=ExecutionLivenessState.SUBMITTED,
                heartbeat_sequence=0,
                started_at=now,
                last_heartbeat_at=now,
                last_progress_at=now,
                source="dispatch",
            )
        )
    except (ExecutionLivenessStoreError, OSError, ValueError) as exc:
        liveness_persisted = False
        liveness_warning = type(exc).__name__

    print(
        json.dumps(
            {
                "ok": True,
                "task_id": result.task_id,
                "work_unit_id": result.work_unit_id,
                "execution_id": execution.id,
                "external_id": execution.external_id,
                "runtime": execution.runtime,
                "runtime_status": execution.status.value,
                "liveness_persisted": liveness_persisted,
                "liveness_warning": liveness_warning,
            },
            sort_keys=True,
        )
    )
    return 0


def _wait(args: argparse.Namespace) -> int:
    try:
        runtime = _runtime(args)
        execution = runtime.recover_execution(args.external_id)
        liveness_store = FileExecutionLivenessStore(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        monitor = ExecutionLivenessMonitor(
            runtime=runtime,
            store=liveness_store,
            heartbeat_interval_seconds=args.heartbeat_interval_seconds,
            liveness_timeout_seconds=args.liveness_timeout_seconds,
            hard_deadline_seconds=args.hard_deadline_seconds,
        )

        def emit_heartbeat(snapshot: ExecutionLiveness) -> None:
            print(
                json.dumps(
                    {
                        "event": "execution-heartbeat",
                        "external_id": snapshot.external_id,
                        "execution_id": snapshot.execution_id,
                        "state": snapshot.state.value,
                        "sequence": snapshot.heartbeat_sequence,
                        "last_heartbeat_at": snapshot.last_heartbeat_at,
                        "last_progress_at": snapshot.last_progress_at,
                        "source": snapshot.source,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                file=sys.stderr,
                flush=True,
            )

        def emit_observer_pulse(
            observed_execution,
            silence_seconds: float,
        ) -> None:
            print(
                json.dumps(
                    {
                        "event": "execution-observer-pulse",
                        "external_id": observed_execution.external_id,
                        "execution_id": observed_execution.id,
                        "state": "OBSERVATION_UNAVAILABLE",
                        "silence_seconds": round(max(0.0, silence_seconds), 3),
                        "action": "CONTINUE_SAME_RUN",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                file=sys.stderr,
                flush=True,
            )

        result = monitor.wait(
            execution,
            on_heartbeat=emit_heartbeat,
            on_observer_pulse=emit_observer_pulse,
        )
        final_liveness = liveness_store.read(execution.external_id)
        print(
            json.dumps(
                {
                    "ok": True,
                    "external_id": execution.external_id,
                    "execution_id": execution.id,
                    "runtime": execution.runtime,
                    "runtime_status": result.execution.status.value,
                    "liveness": (
                        {
                            "state": final_liveness.state.value,
                            "sequence": final_liveness.heartbeat_sequence,
                            "last_heartbeat_at": final_liveness.last_heartbeat_at,
                            "last_progress_at": final_liveness.last_progress_at,
                            "source": final_liveness.source,
                        }
                        if final_liveness is not None
                        else None
                    ),
                    "result": result.raw_result,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except (
        ExecutionLivenessStoreError,
        ExecutionLivenessTimeout,
        OpenClawGatewayError,
        ValueError,
        ResultStoreError,
    ) as exc:
        return _print_error(exc)


def _start_orchestration_guardian(
    args: argparse.Namespace,
    *,
    orchestration_id: str,
    observability: JsonlObservabilitySink,
) -> None:
    """Start one detached Adaptive watcher for the orchestration lifecycle.

    The guardian does not retry or plan work itself. It invokes Adaptive's
    deterministic ProjectOrchestrationSupervisor, which observes the durable
    checkpoint/controller heartbeat and resumes the same orchestration id only
    after the controller is missing or stale.
    """
    if not getattr(args, "auto_supervisor", True):
        return
    if os.environ.get("ADAPTIVE_SUPERVISOR_GUARDIAN") == "1":
        return

    project_root = Path(args.project_root).expanduser().resolve()
    if not project_root.is_dir():
        raise ValueError(
            f"Adaptive project root does not exist or is not a directory: {project_root}"
        )

    command = [
        sys.executable,
        "-m",
        "adaptive_orchestrator",
        "supervise-projects",
        "--watch",
        "--orchestration-id",
        orchestration_id,
        "--exit-when-terminal",
        "--project-root",
        str(project_root),
        "--gateway-url",
        str(args.gateway_url),
        "--wait-timeout-ms",
        str(args.wait_timeout_ms),
    ]
    if getattr(args, "session_id", None):
        command.extend(("--session-id", str(args.session_id)))
    if getattr(args, "skill_registry", None):
        command.extend(("--skill-registry", str(args.skill_registry)))

    environment = os.environ.copy()
    environment["ADAPTIVE_SUPERVISOR_GUARDIAN"] = "1"
    try:
        subprocess.Popen(
            command,
            cwd=str(project_root),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise ProjectOrchestrationError(
            "Unable to start the persistent Adaptive recovery supervisor."
        ) from exc

    observability.emit(
        "orchestration_supervisor_started",
        orchestration_id=orchestration_id,
        status="WATCHING",
        mode="detached-per-orchestration",
    )


def _manage_execution_profile(args: argparse.Namespace) -> int:
    """Configuration changes are explicit and never mutate installed defaults."""
    try:
        if args.profile_action == "list":
            result = {"profiles": sorted(list_profiles()), "default": load_selection_policy().default_profile}
        elif args.profile_action == "default":
            policy = load_selection_policy()
            result = {
                "default": policy.default_profile,
                "require_authorized_override": policy.require_authorized_override,
                "actor": policy.actor, "reason": policy.reason,
            }
        elif args.profile_action == "set-default":
            policy = set_default_execution_profile(
                args.name, authorized=args.authorize, actor=args.actor,
                reason=args.reason,
            )
            result = {
                "default": policy.default_profile,
                "require_authorized_override": policy.require_authorized_override,
                "actor": policy.actor, "reason": policy.reason,
            }
        elif args.profile_action == "show":
            result = get_profile(args.name).to_dict()
        elif args.profile_action == "save":
            payload = json.loads(
                Path(args.file).expanduser().read_text(encoding="utf-8")
            )
            profile = ExecutionProfile.from_dict(payload)
            save_profile(profile)
            result = {"saved": profile.name, "profile": profile.to_dict()}
        elif args.profile_action == "delete":
            delete_profile(args.name)
            result = {"deleted": args.name}
        else:
            raise ExecutionProfileError("Unsupported profile operation.")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError) as exc:
        return _print_error(exc)


def _manage_agent_roles(args: argparse.Namespace) -> int:
    try:
        if args.roles_action == "default":
            policy = load_agent_role_policy()
            result = {
                "planner": policy.planner_agent,
                "worker": policy.worker_agent,
                "actor": policy.actor,
                "reason": policy.reason,
                "eligible_agents": sorted(eligible_openclaw_agents()),
            }
        elif args.roles_action == "set-default":
            policy = set_default_agent_roles(
                args.planner, args.worker, authorized=args.authorize,
                actor=args.actor, reason=args.reason,
            )
            result = {
                "planner": policy.planner_agent,
                "worker": policy.worker_agent,
                "actor": policy.actor,
                "reason": policy.reason,
            }
        else:
            raise ExecutionProfileError("Unsupported agent role operation.")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError) as exc:
        return _print_error(exc)


def _orchestrate(args: argparse.Namespace) -> int:
    try:
        profile = select_new_project_profile(
            args.execution_profile,
            override_authorized=args.authorize_profile_override,
            override_actor=args.profile_override_actor,
            override_reason=args.profile_override_reason,
        )
        # Fail before admission/guardian startup if a requested model or
        # authentication route is unavailable or disabled.
        profile.routing_policy("planner")
        profile.routing_policy("worker")
        args.agent, args.planner_agent = resolve_project_agents(
            profile, requested_worker=args.agent,
            requested_planner=args.planner_agent,
        )
        if (
            profile.max_concurrency is not None
            and args.max_concurrency not in (4, profile.max_concurrency)
            and not (profile.name == "equilibrio" and args.max_concurrency == 1)
        ):
            raise ExecutionProfileError(
                "Explicit concurrency conflicts with execution profile."
            )
        if (
            profile.concurrency_mode is not None
            and args.concurrency_mode not in ("AUTO", profile.concurrency_mode)
        ):
            raise ExecutionProfileError(
                "Explicit concurrency mode conflicts with execution profile."
            )
    except ExecutionProfileError as exc:
        return _print_error(exc)
    profile_concurrency_mode = profile.concurrency_mode or args.concurrency_mode
    profile_max_concurrency = profile.max_concurrency or args.max_concurrency
    if profile.name == "equilibrio" and args.max_concurrency == 1:
        profile_max_concurrency = 1
    profile_overflow_slots = (
        0 if profile_concurrency_mode == "FIXED"
        else (
            profile.worker_stall_overflow_slots
            if profile.worker_stall_overflow_slots is not None
            else args.worker_stall_overflow_slots
        )
    )
    orchestration_id = _normalize_orchestration_id(
        getattr(args, "orchestration_id", None)
    ) or uuid4().hex
    observability = JsonlObservabilitySink(canonical_observability_path(), args.session_id)
    try:
        registry_path = (
            Path(args.skill_registry).expanduser().resolve()
            if args.skill_registry
            else _find_skill_registry(required=True)
        )
        assert registry_path is not None
        profiles = load_skill_profiles(registry_path)

        runtime = _runtime(
            args, execution_profile=profile, profile_role="worker",
            owner_agent=args.planner_agent,
        )
        claims = InMemoryClaimRegistry()
        planner_runtime = _runtime(
            args, observability=NullObservabilitySink(),
            execution_profile=profile, profile_role="planner",
        )
        planner_runner = RunOrchestration(
            runtime=planner_runtime,
            claim_registry=claims,
        )
        planner = RuntimeProjectPlanner(
            runner=planner_runner,
            skill_profiles=profiles,
        )
        persistent_recovery = PersistentRecoveryCoordinator(
            strategist=RuntimeRecoveryStrategist(runner=planner_runner),
            learning_analyst=RuntimeSuccessfulRetestLearningAnalyst(
                runner=planner_runner
            ),
        )

        # Reject invalid opt-in state before reserving a new controller.
        engineering = Baseline.load(Path(args.project_root).expanduser())
        if args.plan_only:
            planning_request = ProjectPlanningRequest(
                objective=args.objective,
                scope=args.scope,
                context=tuple(args.context) + ((engineering.instruction,) if engineering else ()),
                constraints=tuple(args.constraint),
                agent=args.planner_agent or args.agent,
                max_work_units=args.max_work_units,
                max_concurrency=profile_max_concurrency,
            )
            plan = planner.plan(planning_request)
            if profile.name == "equilibrio":
                from application.equilibrio import with_review
                plan = with_review(plan)
            if engineering:
                for unit in plan.work_units:
                    engineering.check(unit, planning_request.constraints)
            observability.emit(
                "orchestration_completed", orchestration_id=orchestration_id,
                status="PLANNED", mode="plan-only",
                work_unit_count=len(plan.work_units),
            )
            print(json.dumps({
                "ok": True,
                "mode": "plan-only",
                "execution_profile": profile.name,
                "orchestration_id": orchestration_id,
                "plan_summary": plan.summary,
                "work_unit_count": len(plan.work_units),
                "work_units": [
                    {"id": unit.id, "objective": unit.objective, "role": unit.role,
                     "scope": unit.scope, "kind": unit.kind.value}
                    for unit in plan.work_units
                ],
                "dependencies": [
                    {"source_id": item.source_id, "target_id": item.target_id,
                     "required": item.required, "condition": item.condition}
                    for item in plan.dependencies
                ],
            }, sort_keys=True))
            return 0

        plan = None
        if args.plan_file:
            plan_path = Path(args.plan_file).expanduser().resolve()
            plan = RuntimeProjectPlanner.parse(
                plan_path.read_text(encoding="utf-8"),
                max_work_units=args.max_work_units,
            )

        checkpoint_store = FileProjectOrchestrationCheckpointStore(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        control_plane = FileOrchestrationControlPlane(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        def mark_controller_quiescent(orchestration_id: str) -> None:
            checkpoint = checkpoint_store.load(orchestration_id)
            if checkpoint is None:
                raise OrchestrationControlPlaneError(
                    "Project checkpoint disappeared before quiescence."
                )
            control_plane.mark_quiescent(
                orchestration_id=orchestration_id,
                checkpoint=checkpoint,
                reason="controller-observed-pause:no-active-executions",
            )

        def mark_controller_terminalized(orchestration_id: str) -> None:
            checkpoint = checkpoint_store.load(orchestration_id)
            if checkpoint is None:
                raise OrchestrationControlPlaneError(
                    "Project checkpoint disappeared before controller terminalization."
                )
            control_plane.mark_terminal(
                orchestration_id=orchestration_id,
                checkpoint=checkpoint,
                reason="controller-observed-terminal:no-active-executions",
            )

        runner = RunContinuousProjectOrchestration(
            runtime=runtime,
            claim_registry=claims,
            planner=planner,
            skill_profiles=profiles,
            checkpoint_store=checkpoint_store,
            persistent_recovery=persistent_recovery,
            on_quiescent=mark_controller_quiescent,
            on_terminalized=mark_controller_terminalized,
        )
        request = ProjectOrchestrationRequest(
                objective=args.objective,
                orchestration_id=orchestration_id,
                agent=args.agent,
                planner_agent=args.planner_agent,
                scope=args.scope,
                project_id=(
                    args.project_id
                    or Path(args.project_root).expanduser().resolve().name
                ),
                context=tuple(args.context),
                constraints=tuple(args.constraint),
                concurrency_mode=ConcurrencyMode(profile_concurrency_mode),
                max_concurrency=profile_max_concurrency,
                worker_observation_interval_seconds=(
                    args.worker_observation_interval_seconds
                ),
                worker_soft_stall_seconds=args.worker_soft_stall_seconds,
                worker_stall_overflow_slots=profile_overflow_slots,
                max_work_units=args.max_work_units,
                max_waves=args.max_waves,
                max_attempts_per_work_unit=args.max_attempts,
                max_strategies_per_work_unit=args.max_strategies,
                max_replans=args.max_replans,
                persistent_recovery=args.persistent_recovery,
                recovery_loop_mode=_resolve_recovery_loop_mode(args),
                acceptance_mode=AcceptanceMode(args.acceptance_mode),
                max_idle_without_worker_seconds=(
                    args.max_idle_without_worker_seconds
                ),
                recovery_human_consultation=args.recovery_human_consultation,
                max_recovery_epochs=args.max_recovery_epochs,
                recovery_strategist_agent=args.recovery_strategist_agent,
                learning_after_successful_retest=args.learning_after_successful_retest,
                dependency_context_chars=args.dependency_context_chars,
                execution_policy=_execution_policy(args),
                human_approved=args.human_approved,
                plan=plan,
                execution_profile_snapshot=profile.to_dict(),
        )
        # Atomically reserve the new controller's admission within the same
        # project-scoped lock as inspection of historical work. The reservation
        # prevents concurrent new commands from both passing a clean scan.
        with project_admission_lock(checkpoint_store.project_root):
            if checkpoint_store.load(orchestration_id) is not None:
                raise ProjectOrchestrationError(
                    "Fresh orchestrate refused an existing orchestration id; "
                    "use resume-project for the durable project instead."
                )
            govern_prior_projects(
                project_root=checkpoint_store.project_root,
                incoming_orchestration_id=orchestration_id,
            )
            checkpoint_store.save(orchestration_id, {
                "orchestration_id": orchestration_id,
                "phase": "ADMITTED",
                **({"engineering": {"phase": engineering.phase, "revision": engineering.revision}}
                   if engineering else {}),
                "request": runner._request_to_payload(request),
                "desired_state": "RUNNING",
                "terminal": False,
                "active_executions": [],
                "checkpoint_administration": {
                    "schema_version": 1,
                    "global_auto_resume": True,
                    "reports": [],
                },
            })
            control_plane.activate(
                orchestration_id=orchestration_id,
                reason="new-project:reserved-admission",
            )
        observability.emit(
            "orchestration_admitted",
            orchestration_id=orchestration_id,
            phase="ADMITTED",
            mode="project",
        )
        _start_orchestration_guardian(
            args,
            orchestration_id=orchestration_id,
            observability=observability,
        )
        result = runner.execute_reserved(request, observability=observability)
    except (
        OSError,
        ProjectOrchestrationError,
        ProjectPlanningError,
        RunOrchestrationError,
        SkillRegistryError,
        SkillResolutionError,
        OpenClawGatewayError,
        ResultStoreError,
        ProjectOrchestrationCheckpointError,
        OrchestrationControlPlaneError,
        PriorProjectNotQuiescentError,
        ProjectAdmissionBusyError,
        ValueError,
    ) as exc:
        observability.emit(
            "orchestration_completed",
            orchestration_id=orchestration_id,
            status="FAILED",
            failure_category=_safe_failure_category(exc),
            failure_code=_safe_failure_code(exc),
        )
        return _print_error(exc)

    completed = result.status is ProjectRunStatus.COMPLETED
    incident_reports = [
        persistent_recovery.stop_report(incident.id)
        for incident in persistent_recovery.registry.list_all()
        if incident.orchestration_id == result.orchestration_id
    ]
    stop_reasons = sorted(
        {
            record.reason
            for record in result.records
            if record.status == "BLOCKED" and record.reason
        }
    )
    requires_human_decision = any(
        reason.startswith("circuit-breaker:")
        or reason.startswith("worker-blocked:HUMAN_DECISION")
        or reason.startswith("worker-blocked:AUTHORITY")
        for reason in stop_reasons
    )
    print(
        json.dumps(
            {
                "ok": completed,
                "orchestration_id": result.orchestration_id,
                "execution_profile": profile.name,
                "status": result.status.value,
                "plan_summary": result.plan_summary,
                "work_unit_count": result.work_unit_count,
                "completed_work_unit_ids": list(result.completed_work_unit_ids),
                "blocked_work_unit_ids": list(result.blocked_work_unit_ids),
                "recovery_required_work_unit_ids": list(
                    result.recovery_required_work_unit_ids
                ),
                "unfinished_work_unit_ids": list(result.unfinished_work_unit_ids),
                "max_parallelism_observed": result.max_parallelism_observed,
                "replan_count": result.replan_count,
                "recovery_loop_mode": _resolve_recovery_loop_mode(args).value,
                "acceptance_mode": AcceptanceMode(args.acceptance_mode).value,
                "max_idle_without_worker_seconds": (
                    args.max_idle_without_worker_seconds
                ),
                "stop_reasons": stop_reasons,
                "requires_human_decision": requires_human_decision,
                "incident_reports": incident_reports,
                "dispatch_generations": [
                    {
                        "generation": wave.wave,
                        "ready_work_unit_ids": list(wave.ready_work_unit_ids),
                        "selected_work_unit_ids": list(wave.selected_work_unit_ids),
                        "conflict_deferred_ids": list(wave.conflict_deferred_ids),
                    }
                    for wave in result.waves
                ],
                # Compatibility alias for callers that consumed v0.4 pre-merge
                # project-mode output while dispatch generations were named waves.
                "waves": [
                    {
                        "wave": wave.wave,
                        "ready_work_unit_ids": list(wave.ready_work_unit_ids),
                        "selected_work_unit_ids": list(wave.selected_work_unit_ids),
                        "conflict_deferred_ids": list(wave.conflict_deferred_ids),
                    }
                    for wave in result.waves
                ],
                "records": [
                    {
                        "work_unit_id": record.work_unit_id,
                        "role": record.role,
                        "wave": record.wave,
                        "attempt": record.attempt,
                        "status": record.status,
                        "skills": list(record.skills),
                        "execution_id": record.execution_id,
                        "external_id": record.external_id,
                        "runtime_status": record.runtime_status,
                        "verdict": record.verdict,
                        "output": record.output,
                        "result_ref": record.result_ref,
                        "result_authoritative": record.result_authoritative,
                        "release_manifest_path": record.release_manifest_path,
                        "release_artifact_path": record.release_artifact_path,
                        "release_report_path": record.release_report_path,
                        "release_version": record.release_version,
                        "release_size_bytes": record.release_size_bytes,
                        "release_sha256": record.release_sha256,
                        "reason": record.reason,
                        "strategy": record.strategy,
                    }
                    for record in result.records
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if completed else 3


def _normalize_orchestration_id(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    if not normalized:
        raise ValueError("orchestration_id must not be empty.")
    if len(normalized) > 128:
        raise ValueError("orchestration_id must be at most 128 characters.")
    if any(character.isspace() for character in normalized):
        raise ValueError("orchestration_id must not contain whitespace.")
    return normalized


def _project_checkpoint_status_payload(
    orchestration_id: str,
    checkpoint: dict,
) -> dict[str, object]:
    raw_states = checkpoint.get("work_unit_states")
    states = raw_states if isinstance(raw_states, dict) else {}
    completed = sorted(
        key for key, value in states.items() if value == "COMPLETED"
    )
    blocked = sorted(
        key for key, value in states.items() if value == "BLOCKED"
    )
    recovery_required = sorted(
        key for key, value in states.items() if value == "RECOVERY_REQUIRED"
    )
    unfinished = sorted(
        key
        for key, value in states.items()
        if value not in {"COMPLETED", "CANCELLED", "BLOCKED"}
    )
    terminal = checkpoint.get("terminal") is True
    desired_state = str(checkpoint.get("desired_state") or "RUNNING")

    if not terminal:
        status = "PAUSED" if desired_state == "PAUSED" else "RUNNING"
    elif states and len(completed) == len(states):
        status = ProjectRunStatus.COMPLETED.value
    elif recovery_required and not blocked:
        status = ProjectRunStatus.RECOVERY_REQUIRED.value
    elif completed:
        status = ProjectRunStatus.PARTIAL.value
    else:
        status = ProjectRunStatus.BLOCKED.value

    active = checkpoint.get("active_executions")
    records = checkpoint.get("records")
    graph_migrations = checkpoint.get("graph_migrations")
    migration_ids = (
        [
            str(item.get("migration_id"))
            for item in graph_migrations
            if isinstance(item, dict) and item.get("migration_id")
        ]
        if isinstance(graph_migrations, list)
        else []
    )
    evidence_lineage = checkpoint.get("work_unit_evidence_lineage")
    reconciliation_decisions = checkpoint.get("reconciliation_decisions")
    practical_test_ready = sorted(
        {
            str(item.get("work_unit_id"))
            for item in reconciliation_decisions
            if isinstance(item, dict)
            and item.get("decision") == ReconciliationDecision.PRACTICAL_TEST_READY.value
            and isinstance(item.get("work_unit_id"), str)
        }
    ) if isinstance(reconciliation_decisions, list) else []
    release_deliveries = [
        {
            "work_unit_id": item.get("work_unit_id"),
            "manifest_path": item.get("release_manifest_path"),
            "artifact_path": item.get("release_artifact_path"),
            "report_path": item.get("release_report_path"),
            "version": item.get("release_version"),
            "size_bytes": item.get("release_size_bytes"),
            "sha256": item.get("release_sha256"),
            "validated": item.get("verdict") == "ACCEPTED"
            and all(
                item.get(field) not in (None, "")
                for field in (
                    "release_manifest_path",
                    "release_artifact_path",
                    "release_report_path",
                    "release_version",
                    "release_size_bytes",
                    "release_sha256",
                )
            ),
        }
        for item in (records if isinstance(records, list) else [])
        if isinstance(item, dict) and item.get("release_manifest_path")
    ]
    decisions = checkpoint.get("reconciliation_decisions")
    if isinstance(decisions, list):
        release_deliveries.extend(
            {
                "work_unit_id": item.get("work_unit_id"),
                "manifest_path": item.get("release_manifest_path"),
                "artifact_path": item.get("release_artifact_path"),
                "report_path": item.get("release_report_path"),
                "version": item.get("release_version"),
                "size_bytes": item.get("release_size_bytes"),
                "sha256": item.get("release_sha256"),
                "validated": item.get("release_validated") is True,
            }
            for item in decisions
            if isinstance(item, dict)
            and item.get("release_manifest_path")
            and item.get("release_validated") is True
        )
    payload = {
        "ok": True,
        "mode": "project-status",
        "orchestration_id": orchestration_id,
        "status": status,
        "terminal": terminal,
        "desired_state": desired_state,
        "phase": checkpoint.get("phase"),
        # The persisted phase is the last controller execution phase. A
        # terminal checkpoint retains phase=EXECUTION for recovery/audit
        # compatibility, but must also expose an unambiguous lifecycle phase.
        "lifecycle_phase": "TERMINAL" if terminal else checkpoint.get("phase"),
        "work_unit_count": len(states),
        "completed_work_unit_ids": completed,
        "blocked_work_unit_ids": blocked,
        "recovery_required_work_unit_ids": recovery_required,
        "unfinished_work_unit_ids": unfinished,
        "active_execution_count": len(active) if isinstance(active, list) else 0,
        "pending_replan": bool(checkpoint.get("pending_replan", False)),
        "replan_count": checkpoint.get("replan_count", 0),
    }
    if isinstance(checkpoint.get("engineering"), dict):
        payload["engineering"] = {
            **checkpoint["engineering"],
            "blocks": [
                {"unit": r.get("work_unit_id"), "reason": r["reason"]}
                for r in (records or []) if isinstance(r, dict)
                and str(r.get("reason")).startswith("engineering-gate:")
            ],
        }
    if isinstance(reconciliation_decisions, list):
        payload["practical_test_ready_work_unit_ids"] = practical_test_ready
        payload["reconciliation_decision_count"] = len(reconciliation_decisions)
    if release_deliveries:
        payload["release_deliveries"] = release_deliveries
    # Keep the legacy project-status surface byte-for-byte compatible for
    # checkpoints that predate Work Graph migration metadata.
    if migration_ids or isinstance(evidence_lineage, dict):
        payload["graph_migration_count"] = len(migration_ids)
        payload["graph_migration_ids"] = migration_ids
        payload["evidence_lineage_work_unit_count"] = (
            len(evidence_lineage) if isinstance(evidence_lineage, dict) else 0
        )
    return payload


def _project_status(args: argparse.Namespace) -> int:
    try:
        orchestration_id = _normalize_orchestration_id(args.orchestration_id)
        assert orchestration_id is not None
        store = FileProjectOrchestrationCheckpointStore(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        checkpoint = store.load(orchestration_id)
        if checkpoint is None:
            raise ProjectOrchestrationError(
                f"No project checkpoint exists for orchestration '{orchestration_id}'."
            )
        payload = _project_checkpoint_status_payload(orchestration_id, checkpoint)
        pending_takeovers = GovernedTakeoverStore(
            project_root=Path(args.project_root).expanduser().resolve()
        ).load(orchestration_id)
        if isinstance(pending_takeovers, dict):
            payload["governed_takeovers"] = pending_takeovers.get("requests", [])
        control = FileOrchestrationControlPlane(
            project_root=Path(args.project_root).expanduser().resolve()
        ).load(orchestration_id)
        if isinstance(control, dict):
            payload["controller_control_plane_state"] = control.get("state")
            payload["mutation_authority_released"] = bool(
                control.get("mutation_authority_released", False)
            )
        print(
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except (
        OSError,
        ProjectOrchestrationError,
        ProjectOrchestrationCheckpointError,
        ValueError,
    ) as exc:
        return _print_error(exc)


def _continue_project(args: argparse.Namespace) -> int:
    """Persist a successor; dispatch remains an explicit subsequent operation."""
    try:
        predecessor = _normalize_orchestration_id(args.predecessor_orchestration_id)
        assert predecessor is not None
        store = FileProjectOrchestrationCheckpointStore(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        result = CreateProjectSuccessor(checkpoint_store=store).execute(
            predecessor_orchestration_id=predecessor,
            clarification=args.clarification,
            actor=args.actor,
        )
        print(json.dumps({
            "ok": True,
            "mode": "continue-project",
            "predecessor_orchestration_id": result.predecessor_orchestration_id,
            "orchestration_id": result.successor_orchestration_id,
            "reused_work_unit_ids": list(result.reused_work_unit_ids),
            "pending_work_unit_ids": list(result.pending_work_unit_ids),
            "already_exists": result.already_exists,
            "next_command": "resume-project --orchestration-id %s --project-root %s" % (
                result.successor_orchestration_id, Path(args.project_root).expanduser().resolve(),
            ),
        }, ensure_ascii=False, sort_keys=True))
        return 0
    except (
        OSError,
        ProjectContinuationError,
        ProjectOrchestrationCheckpointError,
        ValueError,
    ) as exc:
        return _print_error(exc)


def _migrate_work_graph(args: argparse.Namespace) -> int:
    try:
        orchestration_id = _normalize_orchestration_id(args.orchestration_id)
        assert orchestration_id is not None
        project_root = Path(args.project_root).expanduser().resolve()
        plan_path = Path(args.plan).expanduser().resolve()
        migration_text = plan_path.read_text(encoding="utf-8")

        checkpoint_store = FileProjectOrchestrationCheckpointStore(
            project_root=project_root
        )
        checkpoint = checkpoint_store.load(orchestration_id)
        if checkpoint is None:
            raise WorkGraphMigrationError(
                f"No project checkpoint exists for orchestration '{orchestration_id}'."
            )
        request_raw = checkpoint.get("request")
        if not isinstance(request_raw, dict):
            raise WorkGraphMigrationError(
                "Checkpoint is missing the orchestration request."
            )
        max_work_units = request_raw.get("max_work_units")
        if isinstance(max_work_units, bool) or not isinstance(max_work_units, int):
            raise WorkGraphMigrationError("Checkpoint max_work_units is invalid.")

        spec = parse_work_graph_migration(
            migration_text,
            max_new_work_units=max_work_units,
        )
        service = WorkGraphMigrationService()
        migration_store = FileWorkGraphMigrationStore(project_root=project_root)
        preview = service.preview(
            orchestration_id=orchestration_id,
            checkpoint=checkpoint,
            spec=spec,
        )
        controller_quiescent, controller_reason = (
            migration_store.controller_quiescence(orchestration_id)
        )
        effective_blockers = list(preview.apply_blockers)
        if not controller_quiescent:
            effective_blockers.append(controller_reason)

        if not args.apply:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "mode": "migrate-work-graph",
                        "operation": "dry-run",
                        "orchestration_id": orchestration_id,
                        **preview.as_dict(),
                        "controller_quiescent": controller_quiescent,
                        "controller_quiescence_reason": controller_reason,
                        "apply_ready": (
                            preview.apply_ready and controller_quiescent
                        ),
                        "apply_blockers": effective_blockers,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0

        if not args.expected_checkpoint_digest:
            raise WorkGraphMigrationError(
                "--expected-checkpoint-digest is required with --apply. "
                "Run the command once without --apply and use its checkpoint_digest."
            )

        artifact_ref = migration_store.artifact_ref(
            orchestration_id=orchestration_id,
            migration_id=spec.migration_id,
            spec_digest=spec.digest,
        )

        with migration_store.apply_lock(orchestration_id):
            controller_quiescent, controller_reason = (
                migration_store.controller_quiescence(orchestration_id)
            )
            if not controller_quiescent:
                raise WorkGraphMigrationError(
                    "Migration apply requires the orchestration controller to be "
                    f"quiescent: {controller_reason}"
                )
            current = checkpoint_store.load(orchestration_id)
            if current is None:
                raise WorkGraphMigrationError(
                    "Project checkpoint disappeared before migration apply."
                )
            migrated, receipt, already_applied = service.apply(
                orchestration_id=orchestration_id,
                checkpoint=current,
                spec=spec,
                expected_checkpoint_digest=args.expected_checkpoint_digest,
                artifact_ref=artifact_ref,
            )
            if not already_applied:
                checkpoint_store.save(orchestration_id, migrated)
            written_ref = migration_store.write_receipt(
                orchestration_id=orchestration_id,
                migration_id=spec.migration_id,
                spec_digest=spec.digest,
                receipt=receipt,
            )

        final_checkpoint = checkpoint_store.load(orchestration_id)
        if final_checkpoint is None:
            raise WorkGraphMigrationError(
                "Project checkpoint is unavailable after migration apply."
            )
        final_preview = service.preview(
            orchestration_id=orchestration_id,
            checkpoint=final_checkpoint,
            spec=spec,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "migrate-work-graph",
                    "operation": "apply",
                    "orchestration_id": orchestration_id,
                    "migration_id": spec.migration_id,
                    "spec_digest": spec.digest,
                    "already_applied": already_applied,
                    "artifact_ref": written_ref,
                    "work_unit_count": len(
                        final_checkpoint.get("work_unit_states", {})
                    ),
                    "pending_replan": bool(
                        final_checkpoint.get("pending_replan", False)
                    ),
                    "desired_state": final_checkpoint.get("desired_state"),
                    "preview": final_preview.as_dict(),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except (
        OSError,
        WorkGraphMigrationError,
        ProjectOrchestrationCheckpointError,
        ValueError,
    ) as exc:
        return _print_error(exc)


def _resume_project(args: argparse.Namespace) -> int:
    observability = JsonlObservabilitySink(
        canonical_observability_path(),
        args.session_id,
    )
    try:
        project_root = Path(args.project_root).expanduser().resolve()
        control_plane = FileOrchestrationControlPlane(project_root=project_root)
        registry_path = (
            Path(args.skill_registry).expanduser().resolve()
            if args.skill_registry
            else _find_skill_registry(required=True)
        )
        assert registry_path is not None
        profiles = load_skill_profiles(registry_path)
        # A resumed run uses the immutable profile snapshot recorded at
        # admission, even if the named custom profile was edited or deleted.
        existing_checkpoint = FileProjectOrchestrationCheckpointStore(
            project_root=project_root
        ).load(args.orchestration_id)
        if existing_checkpoint is None:
            raise ProjectOrchestrationError("Orchestration checkpoint not found.")
        saved_request = existing_checkpoint.get("request")
        snapshot = (
            saved_request.get("execution_profile_snapshot")
            if isinstance(saved_request, dict) else None
        )
        profile = (
            ExecutionProfile.from_dict(snapshot)
            if snapshot is not None else get_profile("original")
        )
        runtime = _runtime(
            args, execution_profile=profile, profile_role="worker",
            owner_agent=(
                saved_request.get("planner_agent")
                if isinstance(saved_request, dict) else None
            ),
        )
        claims = InMemoryClaimRegistry()
        recovery_runtime = _runtime(
            args, observability=NullObservabilitySink(),
            execution_profile=profile, profile_role="planner",
        )
        recovery_runner = RunOrchestration(
            runtime=recovery_runtime,
            claim_registry=claims,
        )
        planner = RuntimeProjectPlanner(
            runner=recovery_runner,
            skill_profiles=profiles,
        )
        persistent_recovery = PersistentRecoveryCoordinator(
            strategist=RuntimeRecoveryStrategist(runner=recovery_runner),
            learning_analyst=RuntimeSuccessfulRetestLearningAnalyst(
                runner=recovery_runner
            ),
        )
        checkpoint_store = FileProjectOrchestrationCheckpointStore(
            project_root=project_root
        )
        # Preserve the quiescent audit event, then explicitly transfer the
        # control-plane fence to the new governed controller immediately before
        # it can transition desired_state back to RUNNING.
        control_plane.activate(
            orchestration_id=args.orchestration_id,
            reason="resume-project:governed-controller-start",
        )

        def mark_controller_quiescent(orchestration_id: str) -> None:
            checkpoint = checkpoint_store.load(orchestration_id)
            if checkpoint is None:
                raise OrchestrationControlPlaneError(
                    "Project checkpoint disappeared before controller quiescence."
                )
            control_plane.mark_quiescent(
                orchestration_id=orchestration_id,
                checkpoint=checkpoint,
                reason="controller-observed-pause:no-active-executions",
            )

        def mark_controller_terminalized(orchestration_id: str) -> None:
            checkpoint = checkpoint_store.load(orchestration_id)
            if checkpoint is None:
                raise OrchestrationControlPlaneError(
                    "Project checkpoint disappeared before controller terminalization."
                )
            control_plane.mark_terminal(
                orchestration_id=orchestration_id,
                checkpoint=checkpoint,
                reason="controller-observed-terminal:no-active-executions",
            )

        result = RunContinuousProjectOrchestration(
            runtime=runtime,
            claim_registry=claims,
            planner=planner,
            skill_profiles=profiles,
            checkpoint_store=checkpoint_store,
            persistent_recovery=persistent_recovery,
            on_quiescent=mark_controller_quiescent,
            on_terminalized=mark_controller_terminalized,
        ).resume(
            args.orchestration_id,
            observability=observability,
            recovery_loop_mode=(
                RecoveryLoopMode(getattr(args, "recovery_loop_mode", None))
                if getattr(args, "recovery_loop_mode", None)
                else None
            ),
            acceptance_mode=(
                AcceptanceMode(getattr(args, "acceptance_mode", None))
                if getattr(args, "acceptance_mode", None)
                else None
            ),
        )
    except (
        OSError,
        ProjectOrchestrationError,
        ProjectPlanningError,
        RunOrchestrationError,
        SkillRegistryError,
        SkillResolutionError,
        OpenClawGatewayError,
        ResultStoreError,
        ProjectOrchestrationCheckpointError,
        OrchestrationControlPlaneError,
        ValueError,
    ) as exc:
        observability.emit(
            "orchestration_completed",
            orchestration_id=args.orchestration_id,
            status="FAILED",
            failure_category=_safe_failure_category(exc),
            failure_code=_safe_failure_code(exc),
        )
        return _print_error(exc)

    completed = result.status is ProjectRunStatus.COMPLETED
    incident_reports = [
        persistent_recovery.stop_report(incident.id)
        for incident in persistent_recovery.registry.list_all()
        if incident.orchestration_id == result.orchestration_id
    ]
    print(
        json.dumps(
            {
                "ok": completed,
                "mode": "resume-project",
                "orchestration_id": result.orchestration_id,
                "status": result.status.value,
                "plan_summary": result.plan_summary,
                "work_unit_count": result.work_unit_count,
                "incident_reports": incident_reports,
                "completed_work_unit_ids": list(result.completed_work_unit_ids),
                "blocked_work_unit_ids": list(result.blocked_work_unit_ids),
                "recovery_required_work_unit_ids": list(
                    result.recovery_required_work_unit_ids
                ),
                "unfinished_work_unit_ids": list(result.unfinished_work_unit_ids),
                "max_parallelism_observed": result.max_parallelism_observed,
                "replan_count": result.replan_count,
                "dispatch_generations": [
                    {
                        "generation": wave.wave,
                        "ready_work_unit_ids": list(wave.ready_work_unit_ids),
                        "selected_work_unit_ids": list(wave.selected_work_unit_ids),
                        "conflict_deferred_ids": list(wave.conflict_deferred_ids),
                    }
                    for wave in result.waves
                ],
                "records": [
                    {
                        "work_unit_id": record.work_unit_id,
                        "role": record.role,
                        "wave": record.wave,
                        "attempt": record.attempt,
                        "status": record.status,
                        "skills": list(record.skills),
                        "execution_id": record.execution_id,
                        "external_id": record.external_id,
                        "runtime_status": record.runtime_status,
                        "verdict": record.verdict,
                        "output": record.output,
                        "result_ref": record.result_ref,
                        "result_authoritative": record.result_authoritative,
                        "release_manifest_path": record.release_manifest_path,
                        "release_artifact_path": record.release_artifact_path,
                        "release_report_path": record.release_report_path,
                        "release_version": record.release_version,
                        "release_size_bytes": record.release_size_bytes,
                        "release_sha256": record.release_sha256,
                        "reason": record.reason,
                        "strategy": record.strategy,
                    }
                    for record in result.records
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if completed else 3


def _supervise_projects(args: argparse.Namespace) -> int:
    if args.interval_seconds <= 0:
        return _print_error(ValueError("interval-seconds must be positive"))
    if args.stale_after_seconds <= 0:
        return _print_error(ValueError("stale-after-seconds must be positive"))
    if args.startup_grace_seconds <= 0:
        return _print_error(ValueError("startup-grace-seconds must be positive"))
    if args.exit_when_terminal and not args.orchestration_id:
        return _print_error(
            ValueError("exit-when-terminal requires orchestration-id")
        )

    project_root = Path(args.project_root).expanduser().resolve()
    target_orchestration_id = (
        str(args.orchestration_id).strip()
        if args.orchestration_id
        else None
    )
    started_at = time.monotonic()
    try:
        supervisor = ProjectOrchestrationSupervisor(
            project_root=project_root,
            stale_after_seconds=args.stale_after_seconds,
        )
        administrator = CheckpointAdministrator(
            project_root=project_root,
            stale_after_seconds=args.stale_after_seconds,
        )
    except (OSError, ValueError, ProjectOrchestrationCheckpointError) as exc:
        return _print_error(exc)

    def resume_one(orchestration_id: str) -> None:
        child = argparse.Namespace(**vars(args))
        child.command = "resume-project"
        child.orchestration_id = orchestration_id
        code = _resume_project(child)
        if code not in {0, 3}:
            raise ProjectOrchestrationError(
                f"Automatic resume failed for {orchestration_id} with exit code {code}."
            )

    while True:
        if target_orchestration_id and args.exit_when_terminal:
            try:
                target_state = supervisor.checkpoints.load(target_orchestration_id)
            except ProjectOrchestrationCheckpointError as exc:
                return _print_error(exc)
            if isinstance(target_state, dict) and target_state.get("terminal") is True:
                return 0
            if (
                target_state is None
                and time.monotonic() - started_at >= args.startup_grace_seconds
            ):
                # No durable admission ever materialized. The launching bridge
                # owns its pre-admission retry; this guardian must not invent a
                # new orchestration.
                return 0

        try:
            administration = administrator.reconcile(
                orchestration_id=target_orchestration_id,
                allow_resume=target_orchestration_id is not None,
            )
            observability = JsonlObservabilitySink(
                canonical_observability_path(),
                getattr(args, "session_id", None),
            )
            for item in administration:
                observability.emit(
                    "checkpoint_reconciliation_detected",
                    orchestration_id=item.orchestration_id,
                    checkpoint_digest=item.checkpoint_digest,
                )
                observability.emit(
                    "checkpoint_reconciliation_classified",
                    orchestration_id=item.orchestration_id,
                    classification=item.classification.value,
                    action=item.action.value,
                    reason=item.reason,
                    checkpoint_digest=item.checkpoint_digest,
                )
                if item.persisted:
                    observability.emit(
                        "checkpoint_reconciliation_persisted",
                        orchestration_id=item.orchestration_id,
                        classification=item.classification.value,
                        action=item.action.value,
                        reason=item.reason,
                        report_id=item.report_id,
                        checkpoint_digest=item.checkpoint_digest,
                    )
                    if item.action is CheckpointAdministrationAction.PAUSE:
                        observability.emit(
                            "orchestration_paused",
                            orchestration_id=item.orchestration_id,
                            status="PAUSED",
                            terminal=False,
                            reason="checkpoint-administration",
                        )
            directives = supervisor.directives(
                orchestration_id=target_orchestration_id
            )
            resumed = supervisor.run_once(
                resume_one,
                orchestration_id=target_orchestration_id,
                continue_on_error=bool(args.watch),
                eligible_orchestration_ids=frozenset(
                    item.orchestration_id
                    for item in administration
                    if item.action is CheckpointAdministrationAction.RESUME
                ),
            )
        except (
            OSError,
            ProjectOrchestrationError,
            ProjectOrchestrationCheckpointError,
            CheckpointAdministrationError,
            ValueError,
        ) as exc:
            return _print_error(exc)

        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "supervise-projects",
                    "watch": bool(args.watch),
                    "target_orchestration_id": target_orchestration_id,
                    "resumed_orchestration_ids": list(resumed),
                    "resume_failures": [
                        {
                            "orchestration_id": item.orchestration_id,
                            "error_type": item.error_type,
                            "message": item.message,
                            "retry_after_seconds": item.retry_after_seconds,
                        }
                        for item in supervisor.last_resume_failures
                    ],
                    "directives": [
                        {
                            "orchestration_id": item.orchestration_id,
                            "action": item.action,
                            "reason": item.reason,
                            "desired_state": item.desired_state,
                            "active_execution_count": item.active_execution_count,
                            "last_controller_heartbeat_at": item.last_controller_heartbeat_at,
                        }
                        for item in directives
                    ],
                    "administration": [
                        {
                            "orchestration_id": item.orchestration_id,
                            "classification": item.classification.value,
                            "action": item.action.value,
                            "reason": item.reason,
                            "checkpoint_digest": item.checkpoint_digest,
                            "report_id": item.report_id,
                            "persisted": item.persisted,
                        }
                        for item in administration
                    ],
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            flush=True,
        )
        if not args.watch:
            return 0

        if target_orchestration_id and args.exit_when_terminal:
            try:
                target_state = supervisor.checkpoints.load(target_orchestration_id)
            except ProjectOrchestrationCheckpointError as exc:
                return _print_error(exc)
            if isinstance(target_state, dict) and target_state.get("terminal") is True:
                return 0

        time.sleep(args.interval_seconds)


def _switch_execution_profile(args: argparse.Namespace) -> int:
    """Authorized, durable profile change at a controller-quiescent boundary."""
    try:
        if not args.authorize:
            raise ExecutionProfileError("Explicit --authorize is required.")
        if not args.reason.strip() or not args.actor.strip():
            raise ExecutionProfileError("Actor and reason are required.")
        selected = get_profile(args.execution_profile)
        selected.routing_policy("planner")
        selected.routing_policy("worker")
        root = Path(args.project_root).expanduser().resolve()
        control = FileOrchestrationControlPlane(project_root=root)
        checkpoint_store = FileProjectOrchestrationCheckpointStore(
            project_root=root
        )
        with control.mutation_lock(args.orchestration_id):
            state = checkpoint_store.load(args.orchestration_id)
            if state is None:
                raise ExecutionProfileError("Orchestration checkpoint not found.")
            if state.get("terminal") is True:
                raise ExecutionProfileError(
                    "Terminal project requires governed continue-project."
                )
            if (
                state.get("desired_state") != "PAUSED"
                or state.get("active_executions") != []
                or not control.is_quiescent(args.orchestration_id)
            ):
                raise ExecutionProfileError(
                    "Pause and quiesce the project with zero live workers before changing profiles."
                )
            request = state.get("request")
            if not isinstance(request, dict):
                raise ExecutionProfileError("Checkpoint is missing the request.")
            if selected.quality_direct_fallback and (
                not request.get("planner_agent")
                or request.get("planner_agent") == request.get("agent")
            ):
                raise ExecutionProfileError(
                    "Quality fallback direto requires a distinct existing planner-agent."
                )
            previous = request.get("execution_profile_snapshot")
            if ((previous or {}).get("name") == "equilibrio") != (selected.name == "equilibrio"):
                raise ExecutionProfileError(
                    "Equilibrio changes the review graph. Start a new orchestration."
                )
            request["execution_profile_snapshot"] = selected.to_dict()
            request["concurrency_mode"] = selected.concurrency_mode or "AUTO"
            if selected.name != "equilibrio" or request.get("max_concurrency") != 1:
                request["max_concurrency"] = selected.max_concurrency or 4
            request["worker_stall_overflow_slots"] = (
                0 if selected.concurrency_mode == "FIXED"
                else (
                    selected.worker_stall_overflow_slots
                    if selected.worker_stall_overflow_slots is not None else 1
                )
            )
            history = list(state.get("execution_profile_history") or ())
            history.append({
                "actor": args.actor, "reason": args.reason[:1000],
                "from": previous.get("name") if isinstance(previous, dict) else "original",
                "to": selected.name,
                "changed_at": time.time(),
                "controller_quiescent": True,
            })
            state["execution_profile_history"] = history
            checkpoint_store.save(args.orchestration_id, state)
        print(json.dumps({
            "ok": True, "command": "switch-execution-profile",
            "orchestration_id": args.orchestration_id,
            "profile": selected.to_dict(),
            "status": "PAUSED", "resumption_required": True,
        }, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, ProjectOrchestrationCheckpointError, OrchestrationControlPlaneError) as exc:
        return _print_error(exc)


def _request_direct_fallback(args: argparse.Namespace) -> int:
    """Batch or single Work Unit transfer; no direct writes to WU state."""
    try:
        if not args.authorize:
            raise GovernedTakeoverError("Explicit --authorize is required.")
        root = Path(args.project_root).expanduser().resolve()
        checkpoint = FileProjectOrchestrationCheckpointStore(
            project_root=root
        ).load(args.orchestration_id)
        if checkpoint is None:
            raise GovernedTakeoverError("Orchestration checkpoint not found.")
        if checkpoint.get("terminal") is True:
            raise GovernedTakeoverError("Terminal orchestration cannot be taken over.")
        if checkpoint.get("desired_state") == "PAUSED":
            raise GovernedTakeoverError(
                "Orchestration is paused; use resume-project before fallback direto."
            )
        project_request = checkpoint.get("request")
        if not isinstance(project_request, dict):
            raise GovernedTakeoverError("Missing original coordinator identity.")
        authorized_owner = (
            project_request.get("planner_agent") or project_request.get("agent")
        )
        if args.owner_agent != authorized_owner:
            raise GovernedTakeoverError(
                "Fallback direto must use the recorded coordinator agent."
            )
        states = checkpoint.get("work_unit_states")
        if not isinstance(states, dict):
            raise GovernedTakeoverError("Missing Work Unit states.")
        plan = checkpoint.get("plan")
        planned = (
            {str(x.get("id")): x for x in plan.get("work_units", ())
             if isinstance(x, dict) and x.get("id")}
            if isinstance(plan, dict) else {}
        )
        if args.all_pending:
            targets = tuple(
                key for key, value in states.items()
                if value not in {"COMPLETED", "CANCELLED"}
                and planned.get(key, {}).get("kind") != "HUMAN_ACTION"
            )
        else:
            targets = (args.work_unit_id,)
        if not targets:
            raise GovernedTakeoverError("No eligible pending Work Units.")
        for key in targets:
            if key not in states or states[key] in {"COMPLETED", "CANCELLED"}:
                raise GovernedTakeoverError(f"Work Unit is terminal or unknown: {key}")
            if planned.get(key, {}).get("kind") == "HUMAN_ACTION":
                raise GovernedTakeoverError("Cannot take over human-action Work Units.")
        intents = GovernedTakeoverStore(project_root=root).request_many(
            orchestration_id=args.orchestration_id,
            work_unit_ids=targets, mode="direct",
            owner_agent=args.owner_agent, actor=args.actor, reason=args.reason,
        )
        print(json.dumps({
            "ok": True, "command": "fallback-direto",
            "orchestration_id": args.orchestration_id,
            "target_work_unit_ids": list(targets),
            "request_ids": [row["id"] for row in intents],
            "status": "REQUESTED",
            "note": (
                "Controller will independently verify old executor termination "
                "and process requests. No immediate takeover is asserted."
            ),
        }, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, ProjectOrchestrationCheckpointError, GovernedTakeoverError) as exc:
        return _print_error(exc)


def _takeover_work_unit(args: argparse.Namespace) -> int:
    """Request takeover; never forge a terminal worker status from the CLI."""
    try:
        if not args.authorize:
            raise GovernedTakeoverError(
                "Explicit --authorize is required for governed takeover."
            )
        root = Path(args.project_root).expanduser().resolve()
        checkpoint = FileProjectOrchestrationCheckpointStore(
            project_root=root
        ).load(args.orchestration_id)
        if checkpoint is None:
            raise GovernedTakeoverError("Orchestration checkpoint not found.")
        if checkpoint.get("terminal") is True:
            raise GovernedTakeoverError(
                "Terminal orchestration requires continue-project; no automatic rewrites."
            )
        states = checkpoint.get("work_unit_states")
        if not isinstance(states, dict) or args.work_unit_id not in states:
            raise GovernedTakeoverError("Work Unit does not exist in checkpoint.")
        if states[args.work_unit_id] in {"COMPLETED", "CANCELLED"}:
            raise GovernedTakeoverError(
                "Accepted/terminal Work Units cannot be taken over."
            )
        if checkpoint.get("desired_state") == "PAUSED":
            raise GovernedTakeoverError(
                "Orchestration is paused; resume-project is required to process takeover."
            )
        if args.mode == "direct" and not (args.owner_agent or "").strip():
            raise GovernedTakeoverError(
                "Direct takeover requires --owner-agent (coordinator OpenClaw agent ID)."
            )
        row = GovernedTakeoverStore(project_root=root).request(
            orchestration_id=args.orchestration_id,
            work_unit_id=args.work_unit_id,
            mode=args.mode,
            actor=args.actor,
            reason=args.reason,
            owner_agent=args.owner_agent if args.mode == "direct" else None,
        )
        print(json.dumps({
            "ok": True, "mode": "takeover-work-unit",
            "orchestration_id": args.orchestration_id,
            "takeover": row,
            "note": "Requested, not yet executed. Controller must confirm old executor termination.",
        }, ensure_ascii=False, sort_keys=True))
        return 0
    except (
        OSError, ValueError, ProjectOrchestrationCheckpointError, GovernedTakeoverError
    ) as exc:
        return _print_error(exc)


def _pause_project(args: argparse.Namespace) -> int:
    try:
        store = FileProjectOrchestrationCheckpointStore(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        checkpoint = store.load(args.orchestration_id)
        if checkpoint is None:
            raise ProjectOrchestrationError(
                f"No project checkpoint exists for orchestration '{args.orchestration_id}'."
            )
        checkpoint["desired_state"] = "PAUSED"
        store.save(args.orchestration_id, checkpoint)
        control = FileOrchestrationControlPlane(
            project_root=Path(args.project_root).expanduser().resolve()
        )
        active = checkpoint.get("active_executions")
        control_state = "QUIESCING"
        if isinstance(active, list) and not active:
            control.mark_quiescent(
                orchestration_id=args.orchestration_id,
                checkpoint=checkpoint,
                reason="pause-project:no-active-executions",
            )
            control_state = "QUIESCENT"
        records = checkpoint.get("records")
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "pause-project",
                    "orchestration_id": args.orchestration_id,
                    "desired_state": "PAUSED",
                    "controller_control_plane_state": control_state,
                    "mutation_authority_released": control_state == "QUIESCENT",
                    "active_executions": active if isinstance(active, list) else [],
                    "work_unit_states": checkpoint.get("work_unit_states", {}),
                    "attempts": checkpoint.get("attempts", {}),
                    "strategy_generations": checkpoint.get(
                        "strategy_generations", {}
                    ),
                    "recovery_epoch_counts": checkpoint.get(
                        "recovery_epoch_counts", {}
                    ),
                    "recent_records": (
                        records[-10:] if isinstance(records, list) else []
                    ),
                    "note": (
                        "Pause is graceful: no new work is dispatched after the "
                        "controller observes the request; already active work may "
                        "settle before the invocation returns PAUSED."
                    ),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except (
        OSError,
        ProjectOrchestrationError,
        ProjectOrchestrationCheckpointError,
        OrchestrationControlPlaneError,
        ValueError,
    ) as exc:
        return _print_error(exc)


def _reconcile_work_unit(args: argparse.Namespace) -> int:
    try:
        project_root = Path(args.project_root).expanduser().resolve()
        decision = ReconciliationDecision(
            str(args.decision).upper().replace("-", "_")
        )
        checkpoints = FileProjectOrchestrationCheckpointStore(project_root=project_root)
        result = ReconcileHistoricalWorkUnit(
            project_root=project_root,
            checkpoint_store=checkpoints,
            control_plane=FileOrchestrationControlPlane(project_root=project_root),
        ).execute(
            orchestration_id=args.orchestration_id,
            work_unit_id=args.work_unit_id,
            decision=decision,
            reason=args.reason,
            actor=args.actor,
            policy=args.policy,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "reconcile-work-unit",
                    "orchestration_id": result.orchestration_id,
                    "work_unit_id": result.work_unit_id,
                    "decision": result.decision.value,
                    "decision_id": result.decision_id,
                    "already_reconciled": result.already_reconciled,
                    "historical_verdict_preserved": "RETURNED",
                    "source_execution_id": result.source_execution_id,
                    "source_result_ref": result.source_result_ref,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except (
        OSError,
        HistoricalWorkUnitReconciliationError,
        ProjectOrchestrationCheckpointError,
        OrchestrationControlPlaneError,
        ResultStoreError,
        ValueError,
    ) as exc:
        return _print_error(exc)


def _execution_policy(args: argparse.Namespace) -> ExecutionPolicy:
    return ExecutionPolicy(
        autonomy=AutonomyClass(args.autonomy),
        allowed_side_effects=tuple(args.allow_side_effect),
        denied_tools=tuple(args.deny_tool),
    )


def _runtime(
    args: argparse.Namespace,
    *,
    observability: ObservabilitySink | None = None,
    execution_profile: ExecutionProfile | None = None,
    profile_role: str = "worker",
    owner_agent: str | None = None,
) -> OpenClawAdapter:
    runtime_observability = observability or JsonlObservabilitySink(
        canonical_observability_path()
    )
    project_root = Path(args.project_root).expanduser().resolve()
    if not project_root.is_dir():
        raise ValueError(
            f"Adaptive project root does not exist or is not a directory: {project_root}"
        )
    config = GatewayConfig(
        url=args.gateway_url,
        token=gateway_token(args.gateway_url),
        password=os.environ.get("OPENCLAW_GATEWAY_PASSWORD"),
        agent_wait_timeout_ms=args.wait_timeout_ms,
    )
    result_store = FileResultStore(project_root=project_root)
    return OpenClawAdapter(
        OpenClawGatewayClient(config, result_store=result_store),
        observability=runtime_observability,
        **(
            {
                "model_routing_policy": execution_profile.routing_policy(profile_role),
                **({"route_revision": execution_profile.route_revision,
                    "planner": profile_role == "planner"} if execution_profile.route_revision else {}),
                **({"equilibrio": True} if execution_profile.name == "equilibrio"
                   else {}),
                **(
                    {
                        "owner_agent": owner_agent,
                        "owner_model_routing_policy": execution_profile.routing_policy("planner"),
                    }
                    if profile_role == "worker" and owner_agent
                    and execution_profile.name != "original"
                    else {}
                ),
            }
            if execution_profile is not None else {}
        ),
    )


def _find_skill_registry(*, required: bool) -> Path | None:
    explicit_root = os.environ.get("ARIEL_AGENT_SKILLS_ROOT")
    candidates: list[Path] = []
    if explicit_root:
        candidates.append(
            Path(explicit_root).expanduser().resolve() / "registry" / "skills.json"
        )

    repository_root = Path(__file__).resolve().parents[2]
    candidates.append(
        repository_root.parent / "ariel-agent-skills" / "registry" / "skills.json"
    )

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    if required:
        raise SkillRegistryError(
            "Ariel Agent Skills registry not found. Set ARIEL_AGENT_SKILLS_ROOT, "
            "pass --skill-registry, or keep ariel-agent-skills as a sibling repository."
        )
    return None


def _print_error(exc: Exception) -> int:
    print(
        json.dumps(
            {
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    return 1


def _safe_failure_category(exc: Exception) -> str:
    if isinstance(exc, (ProjectPlanningError, ProjectOrchestrationError)):
        return "planning"
    if isinstance(exc, (OpenClawGatewayError, RunOrchestrationError)):
        return "runtime"
    if isinstance(exc, (SkillRegistryError, SkillResolutionError)):
        return "configuration"
    if isinstance(exc, (OSError, ResultStoreError)):
        return "environment"
    if isinstance(exc, ValueError):
        return "validation"
    return "unknown"


def _safe_failure_code(exc: Exception) -> str:
    message = str(exc).lower()
    if isinstance(exc, (ProjectPlanningError, ProjectOrchestrationError)):
        if "json" in message:
            return "planner_invalid_json"
        if "plan" in message:
            return "planner_invalid_plan"
        return "planner_failed"
    if isinstance(exc, OpenClawGatewayError):
        return "openclaw_gateway_failed"
    if isinstance(exc, RunOrchestrationError):
        return "orchestration_runtime_failed"
    if isinstance(exc, SkillRegistryError):
        return "skill_registry_failed"
    if isinstance(exc, SkillResolutionError):
        return "skill_resolution_failed"
    if isinstance(exc, ResultStoreError):
        return "result_store_failed"
    if isinstance(exc, OSError):
        return "environment_io_failed"
    if isinstance(exc, ValueError):
        return "validation_failed"
    return "unknown_failure"


if __name__ == "__main__":
    raise SystemExit(main())
