#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bootstrap/lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

STACK_ROOT="$ADAPTIVE_STACK_ROOT"
RUN_TESTS=1
RUN_E2E=0
STATIC_ONLY=0

usage() {
  cat <<'EOF'
Usage: bootstrap/verify.sh [options]

Options:
  --stack-root PATH  Parent directory containing both repositories.
  --quick            Skip the full pytest suite.
  --e2e              Run live single-unit and scalable multiagent integration tests.
  --static           Validate only bootstrap files; no local OpenClaw required.
  -h, --help         Show this help.
EOF
}

while (($#)); do
  case "$1" in
    --stack-root)
      [[ $# -ge 2 ]] || die "--stack-root requires a path"
      STACK_ROOT="$2"; shift 2 ;;
    --stack-root=*) STACK_ROOT="${1#*=}"; shift ;;
    --quick) RUN_TESTS=0; shift ;;
    --e2e) RUN_E2E=1; shift ;;
    --static) STATIC_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1" ;;
  esac
done

STACK_ROOT="$(expand_path "$STACK_ROOT")"
ADAPTIVE_DIR="$ADAPTIVE_REPO_ROOT"
SKILLS_DIR="$STACK_ROOT/ariel-agent-skills"
VENV_PYTHON="$ADAPTIVE_DIR/.venv/bin/python"
TOKEN_FILE="$(expand_path "$GATEWAY_SECRET_FILE")"
E2E_EVIDENCE_VALIDATOR="$SCRIPT_DIR/lib/e2e_evidence.py"

static_checks() {
  local scripts=(
    "$ADAPTIVE_DIR/install.sh"
    "$SCRIPT_DIR/setup.sh"
    "$SCRIPT_DIR/update.sh"
    "$SCRIPT_DIR/verify.sh"
    "$SCRIPT_DIR/install-launchers.sh"
    "$SCRIPT_DIR/show-dashboard-token.sh"
    "$SCRIPT_DIR/lib/common.sh"
  )
  local script manifest_version
  [[ -f "$BOOTSTRAP_MANIFEST" ]] || die "Missing bootstrap manifest: $BOOTSTRAP_MANIFEST"
  python3 -m json.tool "$BOOTSTRAP_MANIFEST" >/dev/null
  manifest_version="$(python3 - "$BOOTSTRAP_MANIFEST" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    print(json.load(f).get("bootstrap_version", ""))
PY
)"
  [[ "$manifest_version" == "$BOOTSTRAP_VERSION" ]] || die "Bootstrap version mismatch: common.sh=$BOOTSTRAP_VERSION manifest=$manifest_version"
  for script in "${scripts[@]}"; do
    [[ -f "$script" ]] || die "Missing bootstrap script: $script"
    bash -n "$script"
  done
  [[ -f "$E2E_EVIDENCE_VALIDATOR" ]] || die "Missing inbound E2E evidence validator: $E2E_EVIDENCE_VALIDATOR"
  python3 -m py_compile "$E2E_EVIDENCE_VALIDATOR"
  ok "Bootstrap manifest, version contract, shell syntax, and E2E validator"
}

static_checks
if [[ "$STATIC_ONLY" == "1" ]]; then
  printf '\nBOOTSTRAP STATIC VALIDATION: PASS\n'
  exit 0
fi

failures=0
check() {
  local label="$1"
  shift
  if "$@"; then
    ok "$label"
  else
    printf '[FAIL] %s\n' "$label" >&2
    failures=$((failures + 1))
  fi
}

log "Host and repository checks"
check_linux_family
ensure_python_312
check "Adaptive Git repository" test -d "$ADAPTIVE_DIR/.git"
check "Ariel Agent Skills Git repository" test -d "$SKILLS_DIR/.git"
check "Adaptive virtualenv" test -x "$VENV_PYTHON"

check_interview() (
  local project cli
  cli="$ADAPTIVE_DIR/.venv/bin/adaptive-engineering"
  project="$(mktemp -d)" || return 1
  trap 'rm -rf -- "$project"' EXIT
  "$cli" --root "$project" init --profile "$TEST_FULL_SYSTEM_PROFILE" >/dev/null || return 1
  "$cli" --root "$project" interview | "$VENV_PYTHON" -c '
import json,sys
data=json.load(sys.stdin)
sys.exit(0 if data["phase"]=="V" and not data["ready"] and data["available"][0]["id"]=="Q-V-1" else 1)'
)
export TEST_FULL_SYSTEM_PROFILE="$SKILLS_DIR/documentation-governance/references/full-system-v1.json"
check "Engineering interview in disposable project" check_interview

if [[ "$RUN_TESTS" == "1" && -x "$VENV_PYTHON" ]]; then
  if (cd "$ADAPTIVE_DIR" && "$VENV_PYTHON" -m pytest -q); then
    ok "Adaptive pytest suite"
  else
    printf '[FAIL] Adaptive pytest suite\n' >&2
    failures=$((failures + 1))
  fi
fi

if [[ -f "$SKILLS_DIR/scripts/validate_ecosystem.py" ]]; then
  if python3 "$SKILLS_DIR/scripts/validate_ecosystem.py"; then
    ok "Ariel skill ecosystem"
  else
    printf '[FAIL] Ariel skill ecosystem\n' >&2
    failures=$((failures + 1))
  fi
fi

OPENCLAW_BIN="$(resolve_openclaw || true)"
if [[ -z "$OPENCLAW_BIN" ]]; then
  printf '[FAIL] OpenClaw CLI not found\n' >&2
  failures=$((failures + 1))
else
  OC_VERSION="$(openclaw_version "$OPENCLAW_BIN")"
  if [[ -n "$OC_VERSION" ]] && version_ge "$OC_VERSION" "$OPENCLAW_MIN_VERSION"; then
    ok "OpenClaw $OC_VERSION"
  else
    printf '[FAIL] OpenClaw version (need %s+, found %s)\n' "$OPENCLAW_MIN_VERSION" "${OC_VERSION:-unknown}" >&2
    failures=$((failures + 1))
  fi

  if "$OPENCLAW_BIN" config validate; then
    ok "OpenClaw config validation"
  else
    printf '[FAIL] OpenClaw config validation\n' >&2
    failures=$((failures + 1))
  fi

  if "$OPENCLAW_BIN" gateway status --require-rpc; then
    ok "OpenClaw Gateway RPC"
  else
    printf '[FAIL] OpenClaw Gateway RPC\n' >&2
    failures=$((failures + 1))
  fi

  if "$OPENCLAW_BIN" skills info adaptive-orchestrator-bridge --agent main >/dev/null; then
    ok "adaptive-orchestrator-bridge visible to main"
  else
    printf '[FAIL] adaptive-orchestrator-bridge is not visible to main\n' >&2
    failures=$((failures + 1))
  fi

  skill_dirs="$("$OPENCLAW_BIN" config get skills.load.extraDirs --json 2>/dev/null || printf '[]')"
  if python3 - "$skill_dirs" "$SKILLS_DIR" <<'PY'
import json, sys
try:
    dirs = json.loads(sys.argv[1])
except json.JSONDecodeError:
    raise SystemExit(1)
raise SystemExit(0 if isinstance(dirs, list) and sys.argv[2] in dirs else 1)
PY
  then
    ok "Ariel skills root configured"
  else
    printf '[FAIL] Ariel skills root missing from skills.load.extraDirs\n' >&2
    failures=$((failures + 1))
  fi

  auth_ref="$("$OPENCLAW_BIN" config get gateway.auth.token --json 2>/dev/null || true)"
  if [[ "$auth_ref" == *"$GATEWAY_SECRET_PROVIDER"* ]]; then
    ok "Gateway auth uses file-backed SecretRef"
  else
    printf '[FAIL] Gateway auth is not using the bootstrap SecretRef provider\n' >&2
    failures=$((failures + 1))
  fi
fi

if [[ -s "$TOKEN_FILE" ]]; then
  mode="$(stat -c '%a' "$TOKEN_FILE" 2>/dev/null || printf '?')"
  if [[ "$mode" == "600" ]]; then
    ok "Gateway secret file permissions 0600"
  else
    printf '[FAIL] Gateway secret file mode is %s, expected 600\n' "$mode" >&2
    failures=$((failures + 1))
  fi
else
  printf '[FAIL] Gateway secret file missing or empty: %s\n' "$TOKEN_FILE" >&2
  failures=$((failures + 1))
fi

if ((failures > 0)); then
  printf '\nENVIRONMENT VERIFICATION: FAIL (%d check(s))\n' "$failures" >&2
  exit 1
fi

if [[ "$RUN_E2E" == "1" ]]; then
  [[ -n "${OPENCLAW_BIN:-}" ]] || die "OpenClaw is required for E2E"
  [[ -x "$VENV_PYTHON" ]] || die "Adaptive virtualenv is required for E2E"
  TOKEN="$(read_secret_token "$TOKEN_FILE")" || die "Cannot read Gateway token file"

  log "E2E 1/3 — Adaptive single Work Unit → OpenClaw Gateway"
  OUTBOUND_MARKER="ADAPTIVE_BOOTSTRAP_OUTBOUND_OK"
  OUTBOUND_RESULT="$(OPENCLAW_GATEWAY_TOKEN="$TOKEN" \
    "$VENV_PYTHON" -m adaptive_orchestrator run \
      --objective "Respond exactly with $OUTBOUND_MARKER." \
      --agent main \
      --accept "$OUTBOUND_MARKER")"
  if [[ "$OUTBOUND_RESULT" != *"$OUTBOUND_MARKER"* ]]; then
    die "Outbound Adaptive→OpenClaw E2E did not return $OUTBOUND_MARKER"
  fi
  ok "Adaptive → OpenClaw Gateway → main → Adaptive"

  MULTI_PLAN="$(mktemp "${TMPDIR:-/tmp}/adaptive-multiagent-plan.XXXXXX.json")"
  INBOUND_RAW="$(mktemp "${TMPDIR:-/tmp}/adaptive-inbound-result.XXXXXX.json")"
  INBOUND_HISTORY="$(mktemp "${TMPDIR:-/tmp}/adaptive-inbound-history.XXXXXX.json")"
  trap 'rm -f "$MULTI_PLAN" "$INBOUND_RAW" "$INBOUND_HISTORY"' EXIT
  cat >"$MULTI_PLAN" <<'JSON'
{
  "summary": "Bootstrap deterministic three-worker fan-out and fan-in",
  "work_units": [
    {
      "id": "worker-a",
      "objective": "Respond exactly with ADAPTIVE_MULTI_WORKER_A_OK.",
      "role": "validation-worker-a",
      "expected_output": ["marker"],
      "acceptance_criteria": ["ADAPTIVE_MULTI_WORKER_A_OK"]
    },
    {
      "id": "worker-b",
      "objective": "Respond exactly with ADAPTIVE_MULTI_WORKER_B_OK.",
      "role": "validation-worker-b",
      "expected_output": ["marker"],
      "acceptance_criteria": ["ADAPTIVE_MULTI_WORKER_B_OK"]
    },
    {
      "id": "worker-c",
      "objective": "Respond exactly with ADAPTIVE_MULTI_WORKER_C_OK.",
      "role": "validation-worker-c",
      "expected_output": ["marker"],
      "acceptance_criteria": ["ADAPTIVE_MULTI_WORKER_C_OK"]
    },
    {
      "id": "fan-in",
      "objective": "After receiving the accepted dependency results, respond exactly with ADAPTIVE_MULTIAGENT_FANIN_OK.",
      "role": "fan-in-validator",
      "expected_output": ["marker"],
      "acceptance_criteria": ["ADAPTIVE_MULTIAGENT_FANIN_OK"]
    }
  ],
  "dependencies": [
    {"source_id": "worker-a", "target_id": "fan-in", "required": true},
    {"source_id": "worker-b", "target_id": "fan-in", "required": true},
    {"source_id": "worker-c", "target_id": "fan-in", "required": true}
  ]
}
JSON

  log "E2E 2/3 — Adaptive scalable multiagent fan-out/fan-in → OpenClaw"
  MULTI_RESULT="$(OPENCLAW_GATEWAY_TOKEN="$TOKEN" \
    "$VENV_PYTHON" -m adaptive_orchestrator orchestrate \
      --objective "Run the deterministic bootstrap multiagent validation plan." \
      --agent main \
      --plan-file "$MULTI_PLAN" \
      --skill-registry "$SKILLS_DIR/registry/skills.json" \
      --max-concurrency 3)"
  if ! python3 - "$MULTI_RESULT" <<'PY'
import json, sys
payload = json.loads(sys.argv[1])
outputs = "\n".join(record.get("output", "") for record in payload.get("records", []))
ok = (
    payload.get("ok") is True
    and payload.get("status") == "COMPLETED"
    and payload.get("max_parallelism_observed", 0) >= 3
    and "ADAPTIVE_MULTIAGENT_FANIN_OK" in outputs
)
raise SystemExit(0 if ok else 1)
PY
  then
    die "Direct Adaptive multiagent E2E did not prove 3-worker parallelism + fan-in"
  fi
  ok "Adaptive → 3 parallel OpenClaw worker sessions → fan-in → Adaptive"

  log "E2E 3/3 — OpenClaw → bridge multiagent mode → Adaptive → workers"
  SESSION_SUFFIX="adaptive-bootstrap-multi-$(date +%s)-$RANDOM"
  FULL_SESSION_KEY="agent:main:$SESSION_SUFFIX"
  PROMPT="/skill adaptive-orchestrator-bridge Use multi-agent project mode. Invoke Adaptive with --multi-agent, --agent main, --plan-file $MULTI_PLAN, --skill-registry $SKILLS_DIR/registry/skills.json, and --max-concurrency 3. The objective is: Run the deterministic bootstrap multiagent validation plan. This is read-only; do not alter files or configuration. Return the project status, the numeric max_parallelism_observed value, completed/blocked Work Units, dispatch/fan-in summary, and the fan-in output marker. Do not omit the fan-in marker or the observed parallelism."
  if ! "$OPENCLAW_BIN" agent \
    --agent main \
    --session-key "$SESSION_SUFFIX" \
    --message "$PROMPT" \
    --json >"$INBOUND_RAW"; then
    die "Inbound OpenClaw agent turn failed before semantic evidence validation"
  fi

  HISTORY_PARAMS="$(python3 - "$FULL_SESSION_KEY" <<'PY'
import json, sys
print(json.dumps({"sessionKey": sys.argv[1], "limit": 100, "maxChars": 200000}))
PY
)"
  if ! "$OPENCLAW_BIN" gateway call chat.history \
    --params "$HISTORY_PARAMS" \
    --json >"$INBOUND_HISTORY"; then
    warn "Could not read chat.history for $FULL_SESSION_KEY; validating the direct CLI result only"
    : >"$INBOUND_HISTORY"
  fi

  if ! python3 "$E2E_EVIDENCE_VALIDATOR" \
    --minimum-parallelism 3 \
    "$INBOUND_RAW" "$INBOUND_HISTORY"; then
    warn "Inbound session completed but semantic project evidence was insufficient."
    warn "Diagnostic session key: $FULL_SESSION_KEY"
    warn "Inspect with: openclaw gateway call chat.history --params '{\"sessionKey\":\"$FULL_SESSION_KEY\",\"limit\":100,\"maxChars\":200000}' --json"
    die "Inbound OpenClaw→Adaptive multiagent E2E did not prove COMPLETED + parallelism>=3 + fan-in"
  fi
  ok "OpenClaw → bridge → Adaptive project mode → parallel workers → fan-in → OpenClaw"
fi

printf '\nENVIRONMENT VERIFICATION: PASS\n'
