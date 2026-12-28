# Adaptive AI Orchestrator

[Equilíbrio profile](docs/profiles/equilibrio.md) · Version 0.5.0 · Three execution slots, specialist recovery and mandatory final review.

[English](README.md) | [Português (Brasil)](README.pt-BR.md)

**Multi-agent orchestration for planning, executing, evaluating, recovering, and learning across software application projects.**

The **Adaptive AI Orchestrator** is a software system — not a single agent, skill, or model router — that provides a structured orchestration layer between developers, AI agents, skills, models, tools, and external agent runtimes.

> **Development status:** Active development  
> **Production status:** Not production-ready

## Overview

The Adaptive AI Orchestrator is designed to reason about how complex work should be organized and executed with AI.

Rather than acting as a single agent or concentrating all responsibilities into a single skill, the Orchestrator provides a coordination and decision layer capable of reasoning about:

- project context;
- requirements and constraints;
- task decomposition;
- dependencies;
- agent responsibilities;
- skill requirements;
- model and resource selection;
- execution strategies;
- cost and latency;
- result quality;
- replanning;
- continuity;
- evidence;
- historical outcomes;
- operational learning.

The developer remains the final authority over important project decisions.

---

## Key capabilities

- project/context analysis and governed Work Graph planning;
- dynamic multi-agent execution with dependency-aware parallelism and fan-in;
- capability/Skill/model/resource selection;
- independent result evaluation and bounded replanning;
- governed Work Graph migration/normalization for evidence-preserving repair of non-terminal graphs;
- **Recovery Loop** for persistent recovery, retest, and automatic learning;
- durable inter-component communication through **AMEP v1**;
- execution integrity, liveness reconciliation, continuity, and observability;
- runtime/provider diagnostics and experience-guided problem solving.

## Core Idea

The project follows a workflow similar to:

```text
PROJECT
   ↓
Context Analysis
   ↓
Structural Analysis
   ↓
Planning / Work Graph
   ↓
Ready Frontier
   ↓
Agent & Skill Analysis
   ↓
Parallel-safe Delegation
   ↓
Independent Worker Sessions
   ↓
First Completion → Evaluate → Refill Frontier
   ↓
Fan-in / Dependency Advancement
   ↓
Bounded Replanning
   ↓
Continuity & Evidence
   ↺
```

## Documentation map

The repository keeps presentation, current operational context, architecture, process, and historical evidence separate so new capabilities do not displace the project identity.

- `README.md` / `README.pt-BR.md` — stable project landing pages; summarize rather than accumulate implementation chronology;
- `CONTEXT.md` — current resume entry point for humans and AI agents;
- `PROJECT-KNOWLEDGE-MANIFEST.yaml` — authority/retrieval map for project knowledge;
- `docs/architecture/` — canonical architecture and subsystem contracts, including [`RECOVERY-LOOP.md`](docs/architecture/RECOVERY-LOOP.md) and [`WORK-GRAPH-MIGRATIONS.md`](docs/architecture/WORK-GRAPH-MIGRATIONS.md);
- `docs/process/` — development, governance, continuity, gates, and execution process;
- `docs/prompts/` — operational prompts;
- `docs/runbooks/`, `docs/incidents/`, and `docs/reviews/` — diagnostics, field evidence, and reviews;
- `knowledge/` — governed reusable operational/problem-solving knowledge;
- `specifications/` — normative project/protocol specifications;
- [`docs/execution-profiles.md`](docs/execution-profiles.md) — optional execution profiles and operator-authorized defaults;
- [`docs/model-routing-policy.md`](docs/model-routing-policy.md) — original model-routing and failover policy.

New features should normally update the relevant canonical document and add only a concise summary/link here, rather than inserting a new detailed section above the project overview.

---

## New machine? Start here

You **do not need to remember the manual setup** for Adaptive + Ariel Agent Skills + OpenClaw.

The setup guide is available in [`COMECE-AQUI-NOVA-MAQUINA.md`](COMECE-AQUI-NOVA-MAQUINA.md). Opening that page does **not** run the installer; it provides the versioned instructions and the command to execute in a terminal.

On a compatible Linux Mint / Ubuntu / Debian machine, the quick-install entrypoint is:

```bash
curl -fsSL https://raw.githubusercontent.com/oliveiraariel/adaptive-ai-orchestrator/main/install.sh | bash
```

If you prefer to inspect the installer before running it:

```bash
curl -fsSLo adaptive-install.sh \
  https://raw.githubusercontent.com/oliveiraariel/adaptive-ai-orchestrator/main/install.sh
less adaptive-install.sh
bash adaptive-install.sh
```

The bootstrap installs or synchronizes the repositories, prepares Python, OpenClaw, skills, the bridge, Gateway, SecretRefs, E2E checks, and desktop launchers. On a genuinely new machine, the only intentionally interactive boundary is the user's own provider/model authentication when OpenClaw requests it.

---

## Starting projects through OpenClaw

Generic master prompts for future projects live under [`docs/prompts/`](docs/prompts/README.md).

Use:

- [`INICIAR-PROJETO-FRONTEND.md`](docs/prompts/INICIAR-PROJETO-FRONTEND.md) for frontend/web UI work;
- [`INICIAR-PROJETO-BACKEND.md`](docs/prompts/INICIAR-PROJETO-BACKEND.md) for backend/engineering work;
- [`CONTINUAR-PROJETO.md`](docs/prompts/CONTINUAR-PROJETO.md) to continue an existing line of work;
- [`RETOMAR-CONTEXTO-GPT.md`](docs/prompts/RETOMAR-CONTEXTO-GPT.md) for a minimal generic context-resume baseline in GPT/ChatGPT;
- [`RETOMAR-CONTEXTO-OPENCLAW.md`](docs/prompts/RETOMAR-CONTEXTO-OPENCLAW.md) for a minimal read-only context-resume baseline in OpenClaw;
- [`PARAR-E-FAZER-HANDOFF.md`](docs/prompts/PARAR-E-FAZER-HANDOFF.md) to stop while preserving continuity.

When a project has its own governance and documentation, prefer that repository's project-specific operational prompt.

---

## Scalable multiagent project execution — v0.4

Version 0.4 adds the executable higher-level project loop above the earlier one-Work-Unit inbound slice.

A broad objective can now be converted into a validated acyclic Work Graph. Adaptive recomputes the ready frontier and dynamically creates independent logical worker sessions for useful ready Work Units, up to a bounded concurrency limit.

This supports lateral combinations such as:

```text
backend + backend
frontend + frontend
backend + frontend
implementation + testing/review
```

when real prerequisites and workspace safety allow them.

A stable API/interface contract can therefore unlock backend and frontend work at the same time rather than forcing the whole backend to finish first. Parallel results can converge into explicit integration/testing/review Work Units.

The scheduler is **continuously replenished**: when one worker finishes and its accepted result unlocks new work, Adaptive can fill the free slot immediately while unrelated workers from earlier dispatches continue running. Project execution is not forced through barrier-style batches.

The worker count is **not fixed**. A frontier can use 2, 3, 4, 6 or more logical workers up to the configured/policy limit, but the planner is instructed to avoid token-expensive micro-fragmentation and to use only useful independent workers.

Workers are independent runtime sessions, not automatically persisted OpenClaw agent profiles. When several workers share one checkout, filesystem writers require literal repository-relative write scopes. Missing/unsafe/overlapping scopes are rejected or serialized, including conflicts against workers already active from earlier dispatch generations. This version does not claim automatic Git-worktree/container isolation.

See [`docs/architecture/ORCHESTRATOR-AUTOMATIC-PROJECT-EXECUTION.md`](docs/architecture/ORCHESTRATOR-AUTOMATIC-PROJECT-EXECUTION.md) and [`specifications/orchestrator/ORCHESTRATOR-MULTIAGENT-REQUIREMENTS-v0.4.md`](specifications/orchestrator/ORCHESTRATOR-MULTIAGENT-REQUIREMENTS-v0.4.md) for the current project-execution contract.

---

## Recovery Loop

**Recovery Loop** is the canonical conversational short name for the **Adaptive Persistent Recovery & Learning Lifecycle**.

It is a subsystem coordinated by the Orchestrator, not a separate authority layer. Normal project tasks do not need to explicitly invoke it: Adaptive activates recovery/learning behavior proactively when retrabalho, strategy exhaustion, retest, or learning conditions require it.

The canonical architecture document is [`docs/architecture/RECOVERY-LOOP.md`](docs/architecture/RECOVERY-LOOP.md).

---

## Execution integrity

Field operation exposed several important distinctions that are now part of the executable contract:

- runtime completion is not semantic completion;
- `ACCEPTED_WITH_CONDITIONS` and worker-reported `PARTIAL` remain non-terminal;
- project workers emit a compact `ADAPTIVE_WORK_STATUS` / blocker / unmet-criteria footer so unfinished work cannot be silently promoted to complete;
- missing implementation or wiring that is already authorized is work, not a blocker;
- repeated unsuccessful attempts trip a bounded circuit-breaker reason instead of creating endless equivalent retries;
- long independent checklists should be decomposed into finishable, evidence-gated Work Units;
- stale persisted `RUNNING` state must be reconciled against current runtime/session evidence before redispatch.

The incident-derived rationale and cross-layer lessons are recorded in [`docs/execution-integrity-field-learning-2026-09-13.md`](docs/execution-integrity-field-learning-2026-09-13.md).

---

## Durable inter-component communication — AMEP v1

Adaptive uses the **Adaptive Message Exchange Protocol (AMEP) v1** for
machine-significant inter-component communication. Large Planner, Worker and
other agent payloads live under the governed project's project-local
`.adaptive/messages/` store; the OpenClaw/runtime channel carries only a small
verified message reference.

This establishes one communication rule for Planner, Adaptive, Workers,
Evaluator, Sentinel/watchers and future subagents:

`complete payload -> atomic persistence -> manifest/hash -> compact MESSAGE_REF -> recipient verification`

Chat/history remains useful for progress and human presentation, but it is not
the authoritative home of large machine payloads. Worker Protocol v1 embeds the
AMEP contract as a mandatory hashed invariant.

See
[`docs/architecture/ADAPTIVE-MESSAGE-EXCHANGE-PROTOCOL.md`](docs/architecture/ADAPTIVE-MESSAGE-EXCHANGE-PROTOCOL.md)
and the transport schemas under
[`specifications/protocols/`](specifications/protocols/).

---

## Adaptive Runtime Intelligence

The Orchestrator now includes a deterministic operational-diagnostics layer for
provider/model failures. It distinguishes routing from runtime health and can
classify billing, quota, authentication, timeout, provider availability and
configuration incidents; correlate quota subtypes such as project budget, TPM,
RPM and concurrency; detect credential-route mismatches, provider-catalog
shadowing and stale effective context; and apply temporary circuit-breaker
semantics without silently rewriting permanent routing policy.

The current implementation is especially explicit about OpenAI and Kimi/Moonshot
credential provenance:

- OpenAI Platform API credentials are distinct from ChatGPT/Codex OAuth access;
- Kimi Platform pay-as-you-go routes are distinct from Kimi Code membership
  routes;
- a generic HTTP 429 is treated as a symptom until stronger budget/rate evidence
  identifies the actual cause.

Sanitized incidents are recorded in
`~/.local/state/adaptive-ai-orchestrator/provider-incidents.jsonl`, while
governed troubleshooting knowledge lives in
`knowledge/provider-operational-lessons.json`.

See [`docs/runtime-intelligence.md`](docs/runtime-intelligence.md).

---

## Experience-guided problem solving

Adaptive also carries governed **problem-solving experience** into project planning.
Validated decomposition/recovery strategies live in
[`knowledge/problem-solving-strategies.json`](knowledge/problem-solving-strategies.json)
and are injected only when relevant to the current objective/state.

The first validated strategies encode two execution lessons:

- when implementation is repeatedly blocked by unresolved ambiguity, stop
  speculative retries and create a bounded read-only decision/research Work Unit
  that reconciles canonical sources, classifies blockers, produces a decision
  contract, and only then resumes implementation;
- when strict planner JSON fails, retry once with a much smaller structured plan
  rather than repeating the same broad request unchanged.

Accepted workers can also emit a sanitized `ADAPTIVE_LEARNING_CANDIDATE`
signal when a non-obvious reusable tactic materially unlocks progress. Candidates
are stored outside Git in
`~/.local/state/adaptive-ai-orchestrator/problem-solving-candidates.jsonl`.
A single observation is never treated as permanent truth; repeated independent
accepted observations may become **provisional advisory guidance**, while
repository-promoted strategies remain the validated source of knowledge.

See [`docs/problem-solving-learning.md`](docs/problem-solving-learning.md).

For model/provider/auth policy changes, use the
[policy activation runbook](docs/policy-activation-runbook.md). It separates
Adaptive worker routing from OpenClaw owner-session auth/account state and
requires an auth-order check plus smoke test before project work resumes.

The **original** automatic routing policy is economy-first, with conditional
provider/model failover. The exact routes, quota-cooldown behavior, credentials,
and disabled models are documented in
[the model-routing policy](docs/model-routing-policy.md).

Operators can instead select a saved, opt-in execution profile for **new**
orchestrations. Its planner model, worker model, concurrency and restricted
fallback chain take precedence over the original automatic policy; existing
checkpoints retain their admitted profile. See
[execution profiles](docs/execution-profiles.md).

Model identifiers in these documents are configuration targets, **not** proof
that a given model is enabled, authenticated or available in the local
OpenClaw catalog. Check the effective profile and runtime preflight before
dispatch.

---

## Runtime observability

Normal CLI executions used by the OpenClaw bridge automatically publish the
allowlisted lifecycle telemetry to the shared persistent JSONL source:

`~/.local/state/adaptive-ai-orchestrator/observability.jsonl`

The location follows `${XDG_STATE_HOME}/adaptive-ai-orchestrator/observability.jsonl`
when `XDG_STATE_HOME` is set. `ADAPTIVE_OBSERVABILITY_LOG` remains an optional
development, test, or diagnostic override. No shell activation or manual export
is required for the normal bridge composition root. The sink excludes prompts,
transcripts, reasoning, raw results, credentials, and arbitrary file content.

---

## Local development

Python 3.12 or newer is required. Use an isolated virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test,gateway]"
python -m pytest -q
```

Editable-install metadata is intentionally ignored by Git through `*.egg-info/`.

---

## CLI entrypoint

The installed command is:

```bash
adaptive-orchestrator
```

It is also available without relying on the console-script installation:

```bash
python -m adaptive_orchestrator
```

### Bounded single Work Unit

```bash
adaptive-orchestrator run \
  --objective "Respond exactly with ADAPTIVE_OK." \
  --agent main \
  --accept ADAPTIVE_OK
```

This path remains useful for one governed task and preserves the original readiness, claim, execution-policy, delegation, evaluation and finalization seams. `--accept` is mandatory and must name literal semantic evidence; `runtime-completed` is telemetry and is rejected as an acceptance criterion. A completed runtime is accepted only after the authoritative Result Store contains a structured `ADAPTIVE_WORK_STATUS: COMPLETE` footer with no unmet criteria. A missing, partial, or blocked footer returns the Work Unit instead of promoting it to success.

Use `orchestrate`, rather than `run`, for project work that needs durable admission, a checkpoint, controller supervision, recovery, replanning, or more than one evidence-gated Work Unit. Work-Unit count and worker concurrency are independent of that choice: a continuity-sensitive project with exactly one Work Unit or one executor still uses `orchestrate`.

### Durable single-worker project mode

```bash
adaptive-orchestrator orchestrate \
  --objective "Implement one authorized continuity-sensitive change." \
  --agent main \
  --project-root /absolute/path/to/governed-project \
  --max-concurrency 1 \
  --concurrency-mode FIXED
```

This is not the bounded `run` path. Adaptive creates the project checkpoint,
starts the per-orchestration guardian, and can resume the same orchestration id
after controller loss. The fixed concurrency ceiling only limits execution to
one useful worker at a time.

### Multiagent project mode

```bash
adaptive-orchestrator orchestrate \
  --objective "Execute the authorized project objective." \
  --agent main \
  --max-concurrency 4
```

For repository edits, explicitly grant only the required effect:

```bash
adaptive-orchestrator orchestrate \
  --objective "Implement the requested project changes." \
  --agent main \
  --allow-side-effect filesystem.write \
  --max-concurrency 4
```

Project mode provides:

- read-only AI-backed planning into strict structured data;
- graph validation and required-edge cycle rejection;
- minimum compatible skill-set resolution per Work Unit;
- dynamic ready-frontier worker creation;
- continuous free-slot replenishment after accepted completions;
- conservative shared-checkout write-scope validation/conflict control;
- dependency-result fan-in context;
- bounded retry with distinct attempt identities and human-action boundaries;
- bounded additive replanning when accepted workers discover necessary missing work;
- structured project-level execution records and dispatch generations.

A deterministic `--plan-file` can bypass AI planning for tests and E2E validation while exercising the same execution loop.

---

## Gateway credentials

OpenClaw Gateway credentials are read from the process environment/host secret injection and are never printed by the CLI. `OPENCLAW_GATEWAY_URL` defaults to `ws://127.0.0.1:18789` when unset.

The CLI normally leaves model/provider selection to the configured OpenClaw agent policy rather than forcing overrides.

---

## OpenClaw integration direction

The outbound runtime path is:

```text
Adaptive AI Orchestrator
        ↓
OpenClawAdapter
        ↓
OpenClawGatewayClient
        ↓
OpenClaw Gateway
        ↓
independent agent-owned worker sessions
```

The inbound path uses a thin bridge rather than turning the Adaptive engine into an OpenClaw skill:

```text
OpenClaw chat / dashboard
        ↓
adaptive-orchestrator-bridge
        ↓
run OR orchestrate
        ↓
Adaptive core / continuous project scheduler
        ↓
OpenClaw Gateway workers
        ↓
Adaptive evaluation / frontier refill / fan-in
        ↓
structured result
```

The bridge is responsible only for invocation and result transport. Planning, policy, claims, worker count, concurrency, continuous scheduling, fan-in, evaluation and replanning remain owned by Adaptive.

See [`docs/OPENCLAW-INBOUND-BRIDGE.md`](docs/OPENCLAW-INBOUND-BRIDGE.md) for the bridge contract, security model, and validation procedure.

### Conversation session identity

Use `--session-id` (or `ADAPTIVE_SESSION_ID`) to associate multiple bounded
executions with one conversational session. The session identifier is
observability metadata only: each execution still has its own
`orchestration_id` and emits a terminal lifecycle event when finished.

## Engenharia de sistemas completos

[Perfil opcional full-system/v1](docs/process/FULL-SYSTEM-V1.md) com descoberta, aprovações, rastreabilidade e verificação de entrega.

### DevStation local gateway check

With ADAPTIVE_LOCAL_GATEWAY=1, Adaptive uses only ws://127.0.0.1:18789
and reads ~/.openclaw/secrets/adaptive-gateway-token.txt for diagnostics and
dispatch. The file must be private, regular and owned by the current user.
Run `adaptive-orchestrator doctor --check-gateway` to perform the authenticated
health RPC. The client can create local device state. No work is dispatched.
Plain `doctor` checks availability only.

## Remote execution

[Experimental DevStation execution host and operating limits (PT-BR)](docs/cloud-runner.md)
