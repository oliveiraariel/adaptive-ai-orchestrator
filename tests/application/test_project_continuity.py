import json

import pytest

from adaptive_orchestrator.engineering_cli import main as edit
from adaptive_orchestrator.project_cli import home_path, main
from application.engineering import MANIFEST, PHASES
from infrastructure.project_sync import git


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "Exemplo ágil"
    root.mkdir()
    git(root, "init", "-b", "main")
    monkeypatch.chdir(root)
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            dict(
                profile="full-system/v1",
                progress_version=1,
                phases=[
                    dict(
                        id=i,
                        title=i,
                        exit="review",
                        deliverable="notes",
                        question="why?",
                        points=2,
                        activities=[
                            dict(id=i + "-1", title="note", share=90),
                            dict(id=i + "-2", title="review", share=10),
                        ],
                    )
                    for i in PHASES
                ],
            )
        )
    )
    edit(["init", "--profile", str(profile)])
    (root / "docs/engineering").mkdir(parents=True)
    (root / "docs/engineering/V.md").write_text("vision")
    assert main(["register"]) == 0
    return root


def row():
    return json.loads((home_path() / "portfolio.json").read_text())["projects"][0]


def accept():
    edit(
        [
            "activity",
            "--id",
            "V-1",
            "--by",
            "reviewer",
            "--state",
            "accepted",
            "--evidence",
            "docs/engineering/V.md",
            "--reason",
            "review",
        ]
    )


def test_progress_rebuild_reopen(product):
    accept()
    edit(
        [
            "scope",
            "--phase",
            "10",
            "--points",
            "6",
            "--by",
            "reviewer",
            "--id",
            "10-extra",
            "--title",
            "More",
        ]
    )
    main(["tick"])
    assert row()["history"][-1]["earned"] == 1.8
    assert row()["history"][-1]["scope"] == 34
    edit(["approve", "--phase", "V", "--by", "owner"])
    (home_path() / "views.sqlite").write_text("broken" * 100)
    main(["tick"])
    assert row()["history"][-1]["earned"] == 2
    edit(["reopen", "--phase", "V", "--by", "owner"])
    main(["tick"])
    assert row()["history"][-1]["earned"] == 0
    with pytest.raises(SystemExit):
        edit(["approve", "--phase", "V", "--by", "owner"])


def test_tamper_and_last_good(product):
    accept()
    main(["tick"])
    p = product / MANIFEST
    before = p.read_bytes()
    p.write_bytes(before.replace(b'"earned": 1.8', b'"earned": 9.8'))
    assert main(["tick"]) == 1 and row()["integrity_error"]
    assert row()["history"][-1]["earned"] == 1.8
    p.write_bytes(before)
    assert main(["tick"]) == 0 and not row().get("integrity_error")


def test_git_offline_retry_conflict_backup(product, tmp_path):
    remote = tmp_path / "remote.git"
    backup = tmp_path / "backup"
    backup.mkdir()
    (product / "personal.txt").write_text("excluded")
    git(product, "add", "personal.txt")
    index = git(product, "write-tree")
    assert (
        main(
            [
                "enable",
                "--include",
                "docs",
                "--remote",
                str(remote),
                "--private-confirmed",
                "--backup",
                str(backup),
            ]
        )
        == 1
    )
    assert row()["sync"]["status"] == "offline"
    accept()
    assert main(["checkpoint"]) == 1
    assert row()["sync"]["pending"] == 2
    git(tmp_path, "init", "--bare", str(remote))
    assert main(["tick"]) == 0
    sync = row()["sync"]
    assert sync["confirmed"] == sync["head"] == sync["backup_head"]
    assert git(product, "write-tree") == index
    assert git(product, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert "personal.txt" not in git(remote, "ls-tree", "-r", "--name-only", sync["head"])
    git(tmp_path, "clone", "-b", sync["branch"], str(backup / sync["bundle"]), "restored")
    assert (tmp_path / "restored" / MANIFEST).read_bytes() == (product / MANIFEST).read_bytes()
    other = git(
        remote, "commit-tree", sync["head"] + "^{tree}", "-p", sync["head"], "-m", "remote change"
    )
    git(remote, "update-ref", "refs/heads/" + sync["branch"], other)
    assert main(["tick"]) == 1 and row()["sync"]["status"] == "conflict"
    assert git(remote, "rev-parse", sync["branch"]) == other


@pytest.mark.parametrize(
    "name,body",
    [(".env", "plain"), ("password.txt", "plain"), ("x.md", "api_key=abcdefghijk"), ("x.md", "a\x00b")],
)
def test_restricted_files(product, name, body):
    (product / "docs" / name).write_text(body)
    assert main(["enable", "--include", "docs"]) == 1
    assert row()["sync"]["status"] == "review"


def test_busy_and_explicit_deletions(product):
    from infrastructure.project_orchestration_checkpoint import (
        FileProjectOrchestrationCheckpointStore,
    )

    store = FileProjectOrchestrationCheckpointStore(project_root=product)
    store.save("run", {"active_executions": [{"id": "T1"}]})
    main(["enable", "--include", "docs"])
    assert row()["sync"]["status"] == "busy"
    store.save("run", {"active_executions": []})
    assert main(["checkpoint"]) == 0
    (product / "docs/engineering/V.md").unlink()
    assert main(["checkpoint"]) == 1
    assert main(["checkpoint", "--confirm-deletions"]) == 0


def test_move_and_project_isolation(product, tmp_path):
    import shutil

    other = tmp_path / "clone"
    shutil.copytree(product, other)
    with pytest.raises(ValueError):
        main(["--root", str(other), "register"])
    assert main(["--root", str(other), "register", "--move"]) == 0
    assert main(["--root", str(other), "remove"]) == 0
    assert not json.loads((home_path() / "portfolio.json").read_text())["projects"]


def test_server_migration_and_resume(product, tmp_path, monkeypatch):
    remote = tmp_path / "cloud.git"
    git(tmp_path, "init", "--bare", str(remote))
    options = ["enable", "--remote", str(remote), "--private-confirmed", "--include", "docs"]
    assert main(options) == 0
    s = row()["sync"]
    git(tmp_path, "clone", "-b", s["branch"], str(remote), "server")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "vps"))
    monkeypatch.chdir(tmp_path / "server")
    assert main(["register"]) == 0
    with pytest.raises(ValueError):
        main(options + ["--adopt", "0" * 40])
    assert main(options + ["--adopt", s["head"]]) == 0
    accept()
    assert main(["checkpoint"]) == 0
    assert git(remote, "rev-parse", s["branch"] + "^") == s["head"]


def test_paused_scope_and_bad_evidence(product):
    edit(
        [
            "activity",
            "--id",
            "V-1",
            "--state",
            "blocked",
            "--by",
            "owner",
            "--reason",
            "missing decision",
        ]
    )
    with pytest.raises(SystemExit):
        edit(["approve", "--phase", "V", "--by", "owner"])
    accept()
    (product / "docs/engineering/V.md").write_text("different")
    assert main(["tick"]) == 1
    assert row()["sync"]["status"] == "suspended"
    edit(["activity", "--id", "V-1", "--state", "reopened", "--by", "owner", "--reason", "changed"])
    assert main(["tick"]) == 0


def test_multiple_products_and_invalid_weight(product, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    edit(["--root", str(other), "init", "--profile", str(tmp_path / "profile.json")])
    main(["--root", str(other), "register"])
    with pytest.raises(SystemExit):
        edit(["scope", "--phase", "V", "--points", "-4", "--by", "owner"])
    accept()
    main(["tick"])
    projects = json.loads((home_path() / "portfolio.json").read_text())["projects"]
    assert len({p["id"] for p in projects}) == 2
    assert sorted(p["history"][-1]["earned"] for p in projects) == [0, 1.8]


def test_reviewed_archive_only_and_approved_scope(product):
    from hashlib import sha256

    archive = product / "docs/product.zip"
    archive.write_bytes(b"PK\x00binary")
    assert main(["enable", "--include", "docs"]) == 1
    assert (
        main(["enable", "--include", "docs", "--allow-zip", sha256(archive.read_bytes()).hexdigest()])
        == 0
    )
    accept()
    assert main(["enable", "--include", "src"]) == 1
    assert row()["sync"]["missing_evidence"] == ["docs/engineering/V.md"]


def test_migration_does_not_change_old_approvals(product, tmp_path):
    path = product / MANIFEST
    old = json.loads(path.read_bytes())
    old.pop("project")
    old.pop("progress_version")
    path.write_text(json.dumps(old))
    edit(["approve", "--phase", "V", "--by", "owner"])
    previous = json.loads(path.read_bytes())["approvals"]
    edit(["migrate", "--by", "owner", "--profile", str(tmp_path / "profile.json")])
    assert json.loads(path.read_bytes())["approvals"] == previous
    assert main(["show"]) == 0


def test_idle_timer_and_suspension(product, monkeypatch):
    from infrastructure import project_sync

    assert main(["enable", "--include", "docs"]) == 0
    head = row()["sync"]["head"]
    (product / "docs/changes.md").write_text("in progress")
    assert main(["tick"]) == 0 and row()["sync"]["status"] == "waiting"
    assert row()["sync"]["head"] == head
    clock = project_sync.time.time()
    monkeypatch.setattr(project_sync.time, "time", lambda: clock + 305)
    assert main(["tick"]) == 0 and row()["sync"]["head"] != head
    assert main(["disable"]) == 0 and row()["sync"]["status"] == "disabled"


def test_symlink_deny_and_invalid_scope(product, tmp_path):
    (product / "docs/reference").symlink_to(tmp_path / "profile.json")
    assert main(["enable", "--include", "docs"]) == 1
    with pytest.raises(ValueError):
        main(["enable", "--include", "../"])
    with pytest.raises(ValueError):
        main(["enable", "--include", "docs", "--remote", "https://github.com/owner/project"])
