import json
import os
from dataclasses import replace

import pytest

from adaptive_orchestrator.engineering_cli import main
from application.agent_runtime import AgentRuntimeResult, AgentRuntimeStatus, ExecutionReference
from application.continuous_project_orchestration import RunContinuousProjectOrchestration
from application.engineering import Baseline, MANIFEST, PHASES
from application.run_project_orchestration import ProjectOrchestrationRequest, ProjectOrchestrationError
from domain.execution_policy import ExecutionPolicy
from domain.project_execution_plan import PlannedWorkUnit, ProjectExecutionPlan
from infrastructure.claim_registry import InMemoryClaimRegistry
from infrastructure.project_orchestration_checkpoint import FileProjectOrchestrationCheckpointStore


def invoke(root, *args):
    return main(["--root", str(root), *args])


@pytest.fixture
def root(tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps(dict(profile="full-system/v1", phases=[
        dict(id=i, title=i, exit="review", deliverable="notes", question="why?")
        for i in PHASES
    ])))
    invoke(tmp_path, "init", "--profile", os.getenv("TEST_FULL_SYSTEM_PROFILE", str(profile)))
    (tmp_path / "docs/engineering").mkdir(parents=True)
    return tmp_path


def resolve_questions(root):
    data = json.loads((root / MANIFEST).read_text())
    if data.get("interview_version"):
        phase = data["phases"][len(data["approvals"])]
        for row in phase["interview"]:
            if row["id"] not in phase.get("answers", {}):
                invoke(root, "answer", "--id", row["id"], "--by", "test owner",
                       "--state", "answered", "--text", "fixture answer")


def approve(root, phase):
    resolve_questions(root)
    note = "owner review"
    if phase == "P":
        note += "\n" + "\n".join(f"DOC-{i:02} | pilot | owner" for i in range(1, 21))
    (root / f"docs/engineering/{phase}.md").write_text(note)
    invoke(root, "approve", "--phase", phase, "--by", "Owner")


def advance(root, until):
    for phase in PHASES[:PHASES.index(until)]:
        if phase == "03":
            (root / "docs/engineering/trace.json").write_text(json.dumps([
                dict(rule="RN", requirement="RF", scenario="UC", criterion="CA", expected="ok")
            ]))
        approve(root, phase)
    resolve_questions(root)


def unit(path="src/main.py", **kwargs):
    return PlannedWorkUnit(id="U1", objective="Work", write_paths=(path,),
                           requested_side_effects=("filesystem.write",), **kwargs)


def test_approvals_require_sequence_owner_and_evidence(root):
    for phase, owner in [("V", "Owner"), ("P", "Owner"), ("V", " ")]:
        with pytest.raises(SystemExit):
            invoke(root, "approve", "--phase", phase, "--by", owner)
    approve(root, "V")
    with pytest.raises(SystemExit):
        invoke(root, "init", "--profile", str(root / "profile.json"))
    assert Baseline.load(root).phase == "P"
    resolve_questions(root)
    (root / "docs/engineering/P.md").write_text("incomplete inventory")
    with pytest.raises(SystemExit):
        invoke(root, "approve", "--phase", "P", "--by", "Owner")


def test_trace_and_changed_evidence(root):
    advance(root, "10")
    policy = Baseline.load(root)
    with pytest.raises(ValueError, match="criterion"):
        policy.check(unit())
    policy.check(unit(inputs=("CA",)))
    with pytest.raises(ValueError, match="phase 13"):
        policy.check(unit(inputs=("CA",), release_delivery=True))
    (root / "docs/engineering/03.md").write_text("change")
    with pytest.raises(ValueError, match="changed"):
        policy.check(unit(inputs=("CA",)))
    invoke(root, "reopen", "--phase", "03", "--by", "Owner")
    assert Baseline.load(root).phase == "03"
    assert len(json.loads((root / MANIFEST).read_text())["history"][0]["superseded"]) == 7


def test_verification_fails_closed(root):
    advance(root, "12")
    folder = root / "docs/engineering"
    row = dict(component="src/main.py", test="unit", version="v1",
               evidence="docs/engineering/run.txt", criterion="CA", result="PASS")
    (folder / "run.txt").write_text("report")
    for rows in [[], [row, row], [dict(row, result="SKIP")], [dict(row, criterion="OTHER")],
                 [dict(row, evidence="../outside")], [dict(row, evidence="missing")]]:
        (folder / "results.json").write_text(json.dumps(rows))
        with pytest.raises(SystemExit):
            approve(root, "12")
    (folder / "results.json").write_text(json.dumps([row]))
    approve(root, "12")
    resolve_questions(root)
    Baseline.load(root).check(unit("dist/product.zip", inputs=("CA",), release_delivery=True))
    (folder / "run.txt").write_text("different")
    with pytest.raises(ValueError, match="changed"):
        Baseline.load(root)


def test_policy_integrity_and_paths(root):
    b = Baseline.load(root)
    b.check(unit("docs/engineering/V.md"))
    b.check(PlannedWorkUnit(id="R", objective="read"))
    for spec in [unit(), unit(".engineering/manifest.json"), unit("docs/engineering/P.md"),
                 PlannedWorkUnit(id="D", objective="deploy", requested_side_effects=("deploy",))]:
        with pytest.raises(ValueError):
            b.check(spec)
    (root / "docs/engineering/V.md").symlink_to(root / MANIFEST)
    with pytest.raises(ValueError, match="symlink"):
        b.check(unit("docs/engineering/V.md"))
    (root / MANIFEST).unlink()
    with pytest.raises(ValueError):
        Baseline.load(root)


class Probe:
    def __init__(self, callback):
        self.callback = callback
        self.tasks = []

    def submit(self, task):
        self.tasks.append(task)
        return ExecutionReference("e", "fake", "x", AgentRuntimeStatus.SUBMITTED)

    def retrieve_result(self, execution):
        self.callback()
        return AgentRuntimeResult(replace(execution, status=AgentRuntimeStatus.COMPLETED),
                                  {"output": "done"})


def scheduler(root, runtime):
    return RunContinuousProjectOrchestration(
        runtime=runtime, claim_registry=InMemoryClaimRegistry(), planner=None,
        skill_profiles=(), checkpoint_store=FileProjectOrchestrationCheckpointStore(project_root=root),
    )


def request(spec):
    return ProjectOrchestrationRequest(
        objective="Pilot", orchestration_id="pilot",
        execution_policy=ExecutionPolicy(allowed_side_effects=("filesystem.write",)),
        plan=ProjectExecutionPlan(summary="pilot", work_units=(spec,)),
    )


def test_scheduler_blocks_before_submission(root):
    runtime = Probe(lambda: None)
    result = scheduler(root, runtime).execute(request(unit()))
    assert not runtime.tasks
    assert result.blocked_work_unit_ids == ("U1",)


def test_scheduler_rechecks_before_accepting_result(root):
    runtime = Probe(lambda: approve(root, "V"))
    runner = scheduler(root, runtime)
    result = runner.execute(request(PlannedWorkUnit(id="U1", objective="read")))
    assert len(runtime.tasks) == 1
    assert result.blocked_work_unit_ids == ("U1",)
    old = runner._checkpoint_store.load("pilot")
    assert old["engineering"]["revision"] != Baseline.load(root).revision
    with pytest.raises(ProjectOrchestrationError, match="changed"):
        runner._execute(request(PlannedWorkUnit(id="U1", objective="read")),
                        observability=None, checkpoint=old)


def test_approved_slice_records_trace_and_status(root):
    from adaptive_orchestrator.cli import _project_checkpoint_status_payload

    advance(root, "10")
    runtime = Probe(lambda: None)
    runner = scheduler(root, runtime)
    runner.execute(request(unit(inputs=("CA",))))
    assert len(runtime.tasks) == 1
    checkpoint = runner._checkpoint_store.load("pilot")
    view = _project_checkpoint_status_payload("pilot", checkpoint)
    assert view["engineering"]["phase"] == "10"
    assert view["engineering"]["criteria_by_unit"] == {"U1": ["CA"]}
    assert view["engineering"]["blocks"] == []


def test_end_to_end_release_and_tamper(root):
    import hashlib
    import zipfile

    advance(root, "12")
    notes = root / "docs/engineering"
    (notes / "evidence.txt").write_text("criterion CA checked on version 1.0")
    (notes / "results.json").write_text(json.dumps([dict(
        version="1.0", component="src/example", criterion="CA", test="check",
        result="PASS", evidence="docs/engineering/evidence.txt",
    )]))
    approve(root, "12")
    release = root / "releases"
    release.mkdir()
    artifact = release / "sample.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("version.txt", "1.0")
    (release / "test.md").write_text("tested")
    manifest = dict(
        schema_version=1, artifact_path="sample.zip", report_path="test.md",
        source_identity="sample@abc", version="1.0", internal_version="1.0",
        version_source={"kind": "zip-entry", "path": "version.txt", "pattern": "(.+)"},
        size_bytes=artifact.stat().st_size, sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
        integrity_checked=True, install_structure_checked=True, validations=["pilot"],
        publication=dict(canonical=True, atomic=True, historical_artifacts_preserved=True,
                         release_identity="sample@1.0", staging_path="stage/sample.zip"),
    )
    (release / "delivery-manifest.json").write_text(json.dumps(manifest))
    approve(root, "13")
    approve(root, "14")
    assert Baseline.load(root).phase == "DONE"
    artifact.write_bytes(b"changed")
    with pytest.raises(ValueError, match="release-artifact"):
        Baseline.load(root)


def test_held_task_does_not_block_independent_discovery(root):
    runtime = Probe(lambda: None)
    runner = scheduler(root, runtime)
    plan = ProjectExecutionPlan(summary="two independent units", work_units=(
        unit(), PlannedWorkUnit(id="R", objective="read"),
    ))
    result = runner.execute(replace(request(unit()), plan=plan))
    assert [task.work_unit_id for task in runtime.tasks] == ["R"]
    assert result.completed_work_unit_ids == ("R",)
    assert result.blocked_work_unit_ids == ("U1",)


def test_plan_only_checks_proposed_paths(root, monkeypatch, capsys):
    from adaptive_orchestrator import cli

    class Planner:
        def __init__(self, **kwargs):
            pass

        def plan(self, request):
            assert any("full-system/v1 phase V" in line for line in request.context)
            return ProjectExecutionPlan(summary="premature", work_units=(unit(),))

    registry = root / "skills.json"
    registry.write_text(json.dumps({"schema_version": 1, "skills": []}))
    monkeypatch.setattr(cli, "RuntimeProjectPlanner", Planner)
    monkeypatch.setattr(cli, "_runtime", lambda args, **kwargs: object())
    code = cli.main(["orchestrate", "--plan-only", "--objective", "Inspect",
                     "--skill-registry", str(registry), "--project-root", str(root)])
    assert code != 0
    captured = capsys.readouterr()
    assert "outside phase V" in captured.out + captured.err or "pending interview" in captured.out + captured.err


@pytest.fixture
def interviewed(tmp_path):
    profile = tmp_path / "profile.json"
    phases = []
    for phase in PHASES:
        first = f"Q-{phase}-1"
        phases.append(dict(id=phase, title=phase, question="Why?", exit="review",
                           deliverable="note", artifacts=["DOC-01"], interview=[
                               dict(id=first, question="why?", artifacts=["DOC-01"], after=[]),
                               dict(id=f"Q-{phase}-2", question="who?", artifacts=["DOC-01"], after=[first]),
                           ]))
    profile.write_text(json.dumps(dict(profile="full-system/v1", interview_version=1, phases=phases)))
    invoke(tmp_path, "init", "--profile", str(profile))
    (tmp_path / "docs/engineering").mkdir(parents=True)
    return tmp_path


def respond(root, key, state="answered", text="a decision"):
    invoke(root, "answer", "--id", key, "--by", "owner", "--state", state, "--text", text)


def test_branching_recalculates_frontier_and_preserves_history(interviewed, capsys):
    root = interviewed
    capsys.readouterr()
    invoke(root, "interview")
    state = json.loads(capsys.readouterr().out)
    assert state["waiting"] == ["Q-V-2"] and not state["ready"]
    with pytest.raises(SystemExit):
        respond(root, "Q-V-2")
    respond(root, "Q-V-1", "proposed")
    with pytest.raises(SystemExit):
        respond(root, "Q-V-2")
    respond(root, "Q-V-1")
    respond(root, "Q-V-2", "na", "No external actor in this scenario")
    invoke(root, "ask", "--id", "Q-V-3", "--after", "Q-V-2", "--doc", "DOC-01",
           "--text", "What if a second actor arrives?")
    respond(root, "Q-V-3", "blocked", "Needs owner review")
    (root / "docs/engineering/V.md").write_text("note")
    with pytest.raises(SystemExit):
        invoke(root, "approve", "--by", "Owner", "--phase", "V")
    respond(root, "Q-V-3")
    assert Baseline.load(root).interview_resolved == 3
    respond(root, "Q-V-1", text="correction")
    assert Baseline.load(root).interview_resolved == 1
    data = json.loads((root / MANIFEST).read_text())
    assert set(data["history"][-1]["replaced"]) == {"Q-V-1", "Q-V-2", "Q-V-3"}
    approve(root, "V")
    invoke(root, "reopen", "--by", "owner", "--phase", "V")
    assert Baseline.load(root).interview_resolved == 0


def test_reject_invalid_question_without_changing_state(interviewed):
    before = Baseline.load(interviewed)
    for key, dep, doc in [("Q-V-1", "Q-V-1", "DOC-01"), ("Q-V-3", "Q-V-3", "DOC-01"),
                          ("Q-V-4", "Q-V-1", "DOC-20"), ("Q-P-4", "Q-V-1", "DOC-01")]:
        with pytest.raises(SystemExit):
            invoke(interviewed, "ask", "--id", key, "--after", dep, "--doc", doc, "--text", "why?")
    assert Baseline.load(interviewed) == before


def test_open_decision_blocks_code_but_permits_notes(interviewed):
    advance(interviewed, "10")
    respond(interviewed, "Q-10-2", "blocked")
    b = Baseline.load(interviewed)
    with pytest.raises(ValueError, match="pending interview"):
        b.check(unit(inputs=("CA",)))
    b.check(unit("docs/engineering/10.md"))
    respond(interviewed, "Q-10-2")
    Baseline.load(interviewed).check(unit(inputs=("CA",)))


def test_approved_answers_cannot_silently_change(interviewed):
    approve(interviewed, "V")
    path = interviewed / MANIFEST
    data = json.loads(path.read_text())
    data["phases"][0]["answers"]["Q-V-1"]["text"] = "replacement"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="approved interview changed"):
        Baseline.load(interviewed)


def test_session_snapshot_reports_counts_without_answer_text(interviewed):
    from application.observability import JsonlObservabilitySink
    respond(interviewed, "Q-V-1", text="sensitive example")
    log = interviewed / "events.jsonl"
    scheduler(interviewed, Probe(lambda: None)).execute(
        request(PlannedWorkUnit(id="R", objective="read")),
        observability=JsonlObservabilitySink(log),
    )
    lines = log.read_text()
    assert "sensitive example" not in lines
    event = next(e for e in map(json.loads, lines.splitlines()) if e["event_type"] == "orchestration_started")
    assert (event["engineering_phase"], event["interview_resolved"], event["interview_total"]) == ("V", 1, 2)
