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
    return dict(billing="metered",repo="owner/project", sha="a"*40, objective="Implementar a revisão")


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


def facts(agent="main"):
    source=dict(provider="openai",effective=dict(kind="profiles"),
                profiles=dict(count=1,oauth=1,apiKey=0,token=0))
    report=dict(agentId=agent,resolvedDefault="openai/model",fallbacks=[],
                auth=dict(providers=[source],unusableProfiles=[],
                          shellEnvFallback=dict(enabled=False,appliedKeys=[])))
    gateway=dict(providers=[dict(provider="openai",status="ok",
                 profiles=[dict(type="oauth",status="ok",planLabel="Plus",email="secret")])])
    return report,gateway


@pytest.mark.parametrize("case",["key","expired","fallback","mixed","unknown","cooldown","wrong_agent","ambiguous"])
def test_subscription_fails_closed(host,case):
    report,gateway=facts()
    account=gateway["providers"][0]["profiles"][0]
    if case=="key":
        report["auth"]["providers"][0]["env"]={"source":"OPENAI_API_KEY"}
    if case=="expired": account["status"]="expired"
    if case=="fallback": report["fallbacks"]=["anthropic/other"]
    if case=="mixed": report["auth"]["providers"][0]["profiles"]["apiKey"]=1
    if case=="unknown": account.pop("planLabel")
    if case=="cooldown": account["cooldownUntil"]=1000
    if case=="wrong_agent": report["agentId"]="reviewer"
    if case=="ambiguous": gateway["providers"][0]["profiles"].append(account)
    with pytest.raises(ValueError):
        host["verify_agent"]("main",{"openai/model"},report,gateway)


def test_claude_cli_requires_native_subscription(host):
    report,gateway=facts()
    report.update(resolvedDefault="claude-cli/model")
    report["auth"]["providers"]=[]
    row=dict(provider="claude-cli",status="ok",profiles=[],nativeAuth=dict(kind="subscription"))
    gateway["providers"]=[row]
    assert host["verify_agent"]("main",{"claude-cli/model"},report,gateway)=={"claude-cli"}
    row["nativeAuth"]["kind"]="api"
    with pytest.raises(ValueError):
        host["verify_agent"]("main",{"claude-cli/model"},report,gateway)


def test_no_inference_and_all_roles(host):
    agents=["main","executor","reviewer"]
    host["subscription_routes"]=lambda env:{a:{"openai/model"} for a in agents}
    seen=[]
    def call(args,*_):
        if "models.authStatus" in args:
            agent=json.loads(args[args.index("--params")+1])["agentId"]
            seen.append(agent)
            return json.dumps(facts(agent)[1])
        assert args[1:3]==["models","status"] and "--probe" not in args
        return json.dumps(facts(args[4])[0])
    host.update(call=call,runtime=lambda:{})
    assert host["handle"]({"check":"subscription"})=={"state":"chatgpt"}
    assert seen==agents
    assert not host["STORE"].exists()


def test_failed_plan_check_can_be_retried_without_running_models(host):
    queues=[]
    def call(args,*_):
        if "--check-gateway" in args:
            return json.dumps(dict(gateway_authenticated=True,skill_registry_available=True))
        assert args[0]=="/usr/bin/systemd-run"
        queues.append(args)
    host.update(call=call,subscription_check=lambda env:"unverified")
    data=dict(request(),billing="subscription")
    job=host["handle"](data)["job"]
    host["execute"](job)
    assert not (host["STORE"]/job/"project").exists()
    assert host["handle"]({"job":job})["state"]=="unverified"
    assert host["handle"](data)["state"]=="queued"
    assert host["handle"](data)["job"]==job
    assert len(queues)==2


def test_readiness_only_returns_capabilities(host):
    def probe(args, *_):
        if "--check-gateway" in args:
            return json.dumps(dict(gateway_authenticated=True, skill_registry_available=True, token="private"))
        assert args[0] in ("/usr/bin/systemctl", "/usr/bin/loginctl")
        return "yes" if "loginctl" in args[0] else "256"
    host["call"]=probe
    result=host["handle"]({"check":"vps"})
    assert result["protocol"]==11
    assert all(result["checks"][k] for k in ("service","repositories","gateway","linger"))
    assert all(type(v) is bool for v in result["checks"].values())
    assert not host["STORE"].exists()


def test_readiness_reports_missing_services(host):
    host["ALLOW"].unlink()
    host["call"]=lambda *_: (_ for _ in ()).throw(OSError("private"))
    assert not any(host["handle"]({"check":"vps"})["checks"].values())
