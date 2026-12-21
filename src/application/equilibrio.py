"""Equilíbrio v1. The scheduler owns role assignment and the review barrier."""
from dataclasses import replace

from domain.project_execution_plan import PlannedDependency, PlannedWorkUnit

REVIEW = "adaptive-final-review"
SPECIALIST = "adaptive-equilibrio-recovery"
MEDIUM = "adaptive-equilibrio-medium"
MODEL = "openai/gpt-6.3-astra"
APPROVAL = "ADAPTIVE_FINAL_REVIEW: APPROVED"


def with_review(plan):
    review = PlannedWorkUnit(
        id=REVIEW, role="final-review", parallel_safe=False,
        objective=(
            "Independently inspect the delivered changes, requirements and test "
            "evidence. Do not edit or delegate. Report concrete findings. Only "
            "if all criteria pass, include this exact standalone line: " + APPROVAL
            + ". Otherwise report ADAPTIVE_WORK_STATUS: BLOCKED."
        ),
    )
    existing = next((u for u in plan.work_units if u.id == REVIEW), None)
    if existing is not None:
        if existing != review:
            raise ValueError("Reserved Equilibrio review id")
        return plan
    return replace(
        plan, work_units=(*plan.work_units, review),
        dependencies=plan.dependencies + tuple(
            PlannedDependency(unit.id, REVIEW) for unit in plan.work_units
        ),
    )


def specialist(intent):
    return bool(intent and intent["mode"] == "replacement"
                and intent["actor"] == SPECIALIST and intent["state"] == "APPLIED")


def assign_role(assignment, recovery, direct=False):
    review = assignment.work_unit.id.value == REVIEW
    medium = review or recovery or direct
    role = "worker"
    if review:
        role = "final-review"
    elif recovery:
        role = "recovery"
    elif direct:
        role = "direct"
    config = replace(
        assignment.configuration, model=MODEL, thinking="medium" if medium else "low",
        policy_constraints=(*assignment.configuration.policy_constraints,
                            "adaptive-role:" + role, *((MEDIUM,) if medium else ())),
    )
    task = assignment.task_package
    if recovery:
        task = replace(task, context=(*task.context,
            "Recovery specialist. Inspect prior failure evidence, preserve accepted "
            "work, diagnose, fix and retest this unit only. Do not delegate. "
            "Report remaining blockers and tests performed."))
    return replace(assignment, configuration=config,
                   task_package=replace(task, configuration=config))
