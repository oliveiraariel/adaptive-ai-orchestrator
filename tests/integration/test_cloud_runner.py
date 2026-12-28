import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


@pytest.fixture
def host(tmp_path):
    h = runpy.run_path(str(Path(__file__).parents[2]/"scripts/cloud_runner.py"))["handle"].__globals__
    allow = tmp_path/"allow"
    allow.write_text("owner/project\n")
    h.update(STORE=tmp_path/"jobs", ALLOW=allow, HOME=tmp_path)
    return h


def request():
    return dict(repo="owner/project", sha="a"*40, objective="Implementar a revisão")


def test_queue_and_query_are_idempotent(host):
    calls = []
    host["call"] = lambda args, *_: calls.append(args)
    result = host["handle"](request())
    assert result["state"] == "queued"
    assert host["handle"](request()) == result
    assert host["handle"]({"job":result["job"]}) == result
    assert len(calls) == 1 and calls[0][0] == "/usr/bin/systemd-run"
    assert request()["objective"] not in calls[0]


@pytest.mark.parametrize("payload", [dict(repo="other/project"),dict(repo="../foo"),dict(sha="main"),
                                      dict(objective=" "),dict(command="pwd")])
def test_invalid_request_never_runs(host, payload):
    with pytest.raises(ValueError):
        host["handle"]({**request(), **payload})
    assert not host["STORE"].exists()


def test_uncertain_queue_is_not_replayed(host):
    def fail(*args):
        raise TimeoutError()
    host["call"] = fail
    assert host["handle"](request())["state"] == "unknown"
    host["call"] = lambda *_: pytest.fail("replayed")
    assert host["handle"](request())["state"] == "unknown"


@pytest.mark.parametrize("verified", [True, False])
def test_pinned_git_checkout_and_bridge_protocol(host, tmp_path, verified):
    origin = tmp_path/"source"
    origin.mkdir()
    def git(*args):
        return subprocess.check_output(["git","-C",origin,*args], text=True).strip()
    git("init","-q")
    for content in ["pinned","later"]:
        (origin/"file").write_text(content)
        git("add","file")
        git("-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm",content)
    data = dict(request(), sha=git("rev-parse","HEAD~1"))
    real = host["call"]
    def transport(args, env, *rest):
        if args[0] == "/usr/bin/systemd-run":
            return ""
        if args[0] == "/usr/bin/git":
            if "fetch" in args:
                assert args[-1] == data["sha"]
                args[-2] = str(origin)
                env = dict(env,GIT_ALLOW_PROTOCOL="file")
            return real(args, env, *rest)
        if "--check-gateway" in args:
            return '{"gateway_authenticated":true,"skill_registry_available":true}'
        assert "OPENCLAW_GATEWAY_URL" not in env
        assert "sessions.create" in args and "ws://127.0.0.1:18789" in args
        params = json.loads(args[args.index("--params")+1])
        assert params["agentId"] == "main"
        return json.dumps(dict(ok=True, runStarted=False, key="agent:main:dashboard:"+"a"*36,
                               entry=dict(sessionRoot=params["cwd"])))
    bridge = tmp_path/"bridge.py"
    bridge.write_text("""import json,sys,pathlib
args=sys.argv
root=pathlib.Path(args[args.index('--project-root')+1])
assert (root/'file').read_text()=='pinned'
assert '--multi-agent' in args and args[args.index('--agent')+1]=='executor'
assert args[args.index('--max-concurrency')+1]=='3'
assert '--execution-profile' not in args
print('BRIDGE_FINAL '+json.dumps(dict(authoritative_project_state=%s,status='COMPLETED',terminal=True,returncode=0)),file=sys.stderr)
""" % verified)
    host.update(call=transport, PYTHON=sys.executable, BRIDGE=bridge)
    job=host["handle"](data)["job"]
    if verified:
        host["execute"](job)
    else:
        with pytest.raises(ValueError):
            host["execute"](job)
    assert host["handle"](dict(job=job))["state"] == ("COMPLETED" if verified else "unknown")


def test_refresh_reads_checkpoint_and_rejects_another_run(host):
    host["call"] = lambda *_: ""
    job = host["handle"](request())["job"]
    folder = host["STORE"]/job
    host["save"](folder/"state", {"state":"admitted"})
    host["save"](folder/"admission", "one")
    def status(args, *_):
        assert "project-status" in args and args[-1] == "one"
        return json.dumps(dict(status="COMPLETED",terminal=True,orchestration_id="one"))
    host["call"] = status
    assert host["handle"](dict(job=job))["state"] == "COMPLETED"
    host["call"] = lambda *_: json.dumps(dict(status="COMPLETED",terminal=True,orchestration_id="two"))
    assert host["handle"](dict(job=job))["state"] == "unknown"
