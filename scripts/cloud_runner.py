"""Single-user Adaptive execution host. JSON over SSH stdin, never a shell API."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HOME = Path.home()
STORE = HOME / ".local/state/adaptive-cloud"
ALLOW = HOME / ".config/adaptive-cloud/repositories"
STACK = HOME / ".local/share/ai-devstation/workspace"
ENGINE = STACK / "adaptive-ai-orchestrator"
SKILLS = STACK / "ariel-agent-skills"
BRIDGE = SKILLS / "adaptive-orchestrator-bridge/scripts/invoke.py"
PYTHON = ENGINE / ".venv/bin/python"
ID = r"[a-f0-9]{32}"


def check(condition):
    if not condition:
        raise ValueError("invalid request or remote state")


def save(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def load(path):
    return json.loads(path.read_text())


def validate(data):
    check(set(data) == {"repo", "sha", "objective", "billing"} and data["billing"] in ("subscription", "metered"))
    repo = data["repo"]
    check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repo))
    check(repo in ALLOW.read_text().splitlines())
    check(re.fullmatch("[a-f0-9]{40}", data["sha"]))
    goal = data["objective"]
    check(isinstance(goal, str) and 0 < len(goal.strip()) <= 3000 and "\0" not in goal)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:32]


def call(args, env, timeout=60):
    out = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                         check=True, timeout=timeout, text=True)
    return out.stdout.strip()


def checkout(root, data):
    env = dict(HOME=str(HOME), PATH="/usr/bin:/bin", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")
    root.mkdir(mode=0o700)
    def git(*args):
        return call(["/usr/bin/git", "-C", root, "-c", "core.hooksPath=/dev/null",
                     "-c", "http.followRedirects=false", *args], env, 600)
    git("init", "-q")
    git("remote", "add", "origin", "https://github.com/" + data["repo"] + ".git")
    git("-c", "credential.helper=!/usr/bin/gh auth git-credential",
        "fetch", "--no-tags", "origin", data["sha"])
    git("checkout", "--detach", data["sha"])
    check(git("rev-parse", "HEAD") == data["sha"])


def runtime():
    env = dict(os.environ, ADAPTIVE_LOCAL_GATEWAY="1", ADAPTIVE_ORCHESTRATOR_ROOT=str(ENGINE),
               ADAPTIVE_ORCHESTRATOR_PYTHON=str(PYTHON), ARIEL_AGENT_SKILLS_ROOT=str(SKILLS),
               OPENCLAW_GATEWAY_URL="ws://127.0.0.1:18789", PYTHONSAFEPATH="1",
               PATH=f"{STACK.parent}/node/bin:{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin")
    for name in ("OPENCLAW_SESSION_KEY", "OPENCLAW_CONVERSATION_REF", "ADAPTIVE_PROJECT_ROOT",
                 "ADAPTIVE_SESSION_ID", "ADAPTIVE_PROJECT_ID"):
        env.pop(name, None)
    return env


def subscription_routes(env):
    # Read the same immutable revision the managed Adaptive installation uses.
    program = """import json, sys
sys.path.insert(0, sys.argv[1])
from application.role_routes import active_revision, load_routes, ROLES
from application.execution_profiles import load_selection_policy
if load_selection_policy().default_profile != "equilibrio":
    raise ValueError()
rev = active_revision()
routes = load_routes(rev) if rev else {r:{"model":"openai/gpt-6.3-astra"} for r in ROLES}
print(json.dumps({k:v["model"] for k,v in routes.items()}))
"""
    models = json.loads(call([PYTHON, "-I", "-c", program, str(ENGINE/"src")], env, 10))
    return {"main": {models["planner"], models["chat"], models["direct"]},
            "executor": {models[r] for r in ("worker1","worker2","worker3","specialist","direct")},
            "reviewer": {models["reviewer"]}}


def verify_agent(agent, models, report, gateway):
    check(report["agentId"] == agent and report["fallbacks"] == [])
    auth = report["auth"]
    check(not auth["shellEnvFallback"]["enabled"] and not auth["shellEnvFallback"]["appliedKeys"])
    providers = {model.split("/")[0] for model in models | {report["resolvedDefault"]}}
    check(providers <= {"openai", "claude-cli"})
    for name in providers:
        rows = [r for r in gateway["providers"] if r["provider"] == name]
        check(len(rows) == 1 and rows[0]["status"] == "ok")
        row = rows[0]
        check(not any(p.get("provider") == name for p in auth["unusableProfiles"]))
        sources = [s for s in auth["providers"] if s["provider"] == name]
        check(not any(s.get("env") or s.get("modelsJson") for s in sources))
        if name == "claude-cli":
            check(row["nativeAuth"]["kind"] == "subscription" and not row["profiles"])
            check(not any(s.get("profiles", {}).get("count") or
                          s.get("effective", {}).get("kind") in ("env","config","models.json")
                          for s in sources))
        else:
            check(len(sources) == 1 and sources[0]["effective"]["kind"] == "profiles")
            counts = sources[0]["profiles"]
            check(counts["count"] == counts["oauth"] == 1 and counts["apiKey"] == counts["token"] == 0)
            check(not row.get("nativeAuth") and len(row["profiles"]) == 1)
            account = row["profiles"][0]
            check(account["type"] == "oauth" and account["status"] == "ok"
                  and account.get("planLabel") in ("Plus", "Pro", "Business", "Enterprise", "Edu")
                  and not any(account.get(k) for k in ("blockedUntil","disabledUntil","cooldownUntil")))
    return providers


def subscription_check(env):
    try:
        check(not any(env.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")))
        cli = HOME/".local/bin/openclaw"
        local = env.copy()
        local.pop("OPENCLAW_GATEWAY_URL", None)
        found = set()
        for agent, models in subscription_routes(env).items():
            report = json.loads(call([cli, "models", "status", "--agent", agent, "--json"], local, 35))
            gateway = json.loads(call([cli, "gateway", "call", "models.authStatus",
                                       "--expect-url", "ws://127.0.0.1:18789", "--params",
                                       json.dumps({"agentId": agent}), "--json"], local, 35))
            found.update(verify_agent(agent, models, report, gateway))
        check(found)
        return "plans" if len(found) > 1 else ("chatgpt" if "openai" in found else "claude")
    except Exception:
        return "unverified"


def session(root, env):
    # The CLI treats OPENCLAW_GATEWAY_URL as an external override requiring
    # separate credentials. Resolve the managed local config and pin its URL.
    env = env.copy()
    env.pop("OPENCLAW_GATEWAY_URL", None)
    params = json.dumps(dict(agentId="main", cwd=str(root)))
    result = json.loads(call([HOME/".local/bin/openclaw", "gateway", "call", "sessions.create",
                              "--params", params, "--expect-url", "ws://127.0.0.1:18789",
                              "--json"], env))
    check(result["ok"] is True and result["runStarted"] is False
          and result["entry"]["sessionRoot"] == str(root)
          and re.fullmatch(r"agent:main:dashboard:[a-f0-9-]{36}", result["key"]))
    return result["key"]


def execute(job):
    check(re.fullmatch(ID, job))
    folder = STORE/job
    state = folder/"state"
    root = folder/"project"
    stage = "preflight"
    try:
        data = load(folder/"request")
        check(validate(data) == job and not root.exists())
        save(state, dict(state=stage))
        env = runtime()
        bridge = [PYTHON, "-I", BRIDGE]
        probe = json.loads(call([*bridge, "--check-gateway"], env))
        check(probe["gateway_authenticated"] is True and probe["skill_registry_available"] is True)
        if data["billing"] == "subscription":
            save(state, dict(state="checking"))
            if subscription_check(env) == "unverified":
                save(state, dict(state="unverified"))
                return
        stage = "checkout"
        save(state, dict(state=stage))
        checkout(root, data)
        stage = "session"
        save(state, dict(state=stage))
        key = session(root, env)
        stage = "dispatch"
        save(state, dict(state=stage))
        args = [*bridge, "--multi-agent", "--objective=" + data["objective"], "--agent", "executor",
                "--project-root", str(root), "--max-concurrency", "3", "--openclaw-session-key", key]
        with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True, errors="replace") as proc:
            final = None
            for line in proc.stderr:
                tag, _, raw = line.partition(" ")
                if tag not in ("BRIDGE_ADMISSION", "BRIDGE_FINAL"):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if tag == "BRIDGE_ADMISSION" and event.get("durable_admission_verified") is True:
                    oid = event.get("orchestration_id")
                    if isinstance(oid, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", oid):
                        save(folder/"admission", oid)
                    save(state, dict(state="admitted"))
                if tag == "BRIDGE_FINAL" and event.get("authoritative_project_state") is True:
                    final = event
            result = proc.wait()
        check(final and final.get("status") in
              ("COMPLETED", "BLOCKED", "PARTIAL", "RECOVERY_REQUIRED", "PAUSED", "RUNNING"))
        if final["status"] == "COMPLETED":
            check(result == 0 and final.get("terminal") is True and final.get("returncode") == 0)
        save(state, dict(state=final["status"]))
    except Exception:
        save(state, dict(state="unknown" if stage == "dispatch" else "failed", stage=stage))
        raise


def readiness():
    """No admission, inference, Git access or mutation of host configuration."""
    checks = {"tools": all(os.access(p, os.X_OK) for p in
              ("/usr/bin/git", "/usr/bin/systemd-run", HOME/".local/bin/openclaw", PYTHON))
              and BRIDGE.is_file()}
    try:
        checks["repositories"] = any(re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", line)
            for line in ALLOW.read_text().splitlines())
    except (OSError, UnicodeError):
        checks["repositories"] = False
    probes = {
        "service": ["/usr/bin/systemctl", "--user", "show", "--property=Version", "--value"],
        "linger": ["/usr/bin/loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"],
        "gateway": [PYTHON, "-I", BRIDGE, "--check-gateway"],
    }
    for name, args in probes.items():
        try:
            value = call(args, runtime(), 35 if name == "gateway" else 5)
            if name == "gateway":
                info = json.loads(value)
                checks[name] = info["gateway_authenticated"] is True and info["skill_registry_available"] is True
            else:
                checks[name] = value == "yes" if name == "linger" else bool(value)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            checks[name] = False
    return {"protocol": 11, "checks": checks}


def handle(request):
    check(isinstance(request, dict))
    if request == {"check": "vps"}:
        return readiness()
    if request == {"check": "subscription"}:
        return dict(state=subscription_check(runtime()))
    if set(request) == {"job"}:
        job = request["job"]
        check(re.fullmatch(ID, job))
    else:
        job = validate(request)
        folder = STORE/job
        STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (STORE/(job+".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                check(load(folder/"request") == request)
                # Only an explicit resend after a failed plan check may requeue.
                previous = load(folder/"state")["state"]
                if previous != "unverified" or (folder/"project").exists():
                    return handle({"job":job})
            else:
                save(folder/"request", request)
            save(folder/"state", dict(state="queued"))
            try:
                call(["/usr/bin/systemd-run", "--user", "--quiet", "--collect",
                      "--unit=adaptive-cloud-" + job, sys.executable, "-I",
                      Path(__file__).resolve(), "--worker", job], os.environ, 15)
            except Exception:
                # Never automatically replay an ambiguous submission.
                if load(folder/"state")["state"] == "queued":
                    save(folder/"state", dict(state="unknown", stage="queue"))
    state = load(STORE/job/"state")
    admission = STORE/job/"admission"
    if admission.is_file() and state["state"] in ("admitted", "unknown", "RUNNING", "PAUSED", "RECOVERY_REQUIRED"):
        oid = load(admission)
        try:
            info = json.loads(call([PYTHON, "-I", BRIDGE, "project-status",
                                    "--project-root", str(STORE/job/"project"),
                                    "--orchestration-id", oid], runtime(), 15))
            check(info["orchestration_id"] == oid and info["status"] in
                  ("COMPLETED", "BLOCKED", "PARTIAL", "RECOVERY_REQUIRED", "PAUSED", "RUNNING"))
            if info["status"] == "COMPLETED":
                check(info["terminal"] is True)
            state = dict(state=info["status"])
        except Exception:
            state = dict(state="unknown")
    return dict(job=job, state=state["state"], stage=state.get("stage"))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--worker":
            execute(sys.argv[2])
        else:
            check(len(sys.argv) == 1)
            print(json.dumps(handle(json.loads(sys.stdin.buffer.read(32768)))))
    except Exception:
        sys.exit(1)
