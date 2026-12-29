# Multi-model coordination — DSH plugin + Skill

Turn "how two or more models collaborate" into an executable, auditable process: who owns which
node, which model a node may use, whether a review is truly independent, and when a new package
version is allowed to take effect. The plugin lives in the DSH right sidebar, so the workflow, the
model choice and the version review all happen in the UI.

- Repository: <https://github.com/zlzyangreal/coordination_of_multiple_large_models>
- Version: 3.4.2 (2026-12-29)
- Offline self-test: 376 checks plus 59 hotpatch checks (`selftest_hotpatch.py`, mock providers, no network) and 66 Gemini/role checks; Node tests recorded in verification
- Previous generation: `多模型协作Spec.md` v2.4.1, frozen and kept for reference only

## What's new in 3.4.2 (coordination hotpatch)

- **DeepSeek pure execution supervisor boundary (R4)**: Fixed three-role split — DeepSeek (V4.1 Flash / Thinking) is a pure execution supervisor responsible only for requirement breakdown and scheduling plans, board maintenance, task dispatch and handoff, lightweight delivery checks (`delivery-check`), progress tracking, and delivery summaries; it is **prohibited** from producing requirement analysis, proposals/designs, code, tests, documentation, or releases/integrations, and does not fall back to take over when Gemini is unavailable. Gemini (4 Hydrogen, Medium) is the **sole producer**. GPT (6.2 Sol, 6.3 Astra for complex tasks) is the **independent supervisor and strategic advisor**. Rules `1/9/11/17/21/25` are amended with approval and locked on both Python and JS sides against the `assets/rule-parent-v341.json` parent baseline chain.
- **Lightweight `delivery-check` gate (R1)**: DeepSeek's initial check is downgraded to 4 lightweight delivery checks (`task_completed`, `artifacts_complete`, `basic_requirements_covered`, `verification_evidence_submitted`); once passed, the task goes immediately to GPT for independent review, GPT findings return directly to the original producer Gemini for remediation, and no second same-depth check is performed after GPT passes.
- **Gemini background non-interactive execution (R2)**: `scripts/antigravity_local.py` (`ensure_background_runtime` / `--status`) and `scripts/run_gemini.py` support background connection/startup, task submission, status polling, and exact-model/persistent-grant/tool-capability verification without a foreground window, terminal occupancy, or manual input; due to Antigravity's public API limitations, `reuse_supported:false` continues to be recorded honestly.
- **Multi-model interruption & one-command "continue" recovery (R3)**: Added `scripts/recovery.py` to resume the entire multi-model workflow with a single "continue" — inspecting each model's status/progress/artifacts, waiting on in-flight tasks, skipping completed tasks, resuming original sessions first, migrating context and restarting under the original owner when unrecoverable, verifying dirty workspace ownership, and advancing newly unblocked dependencies without taking over others' work.

### `delivery-check` and `recover` commands

- **`delivery-check` (lightweight delivery check)**:
  - Plugin entry: `coordination` tool `workflow` action (`op: "delivery-check"`), passing `task`, `node`, `artifact`, `commit`, `evidence_id`, `evidence_sha256`, and `checks` (`task_completed`, `artifacts_complete`, `basic_requirements_covered`, `verification_evidence_submitted`); `verdict` is derived server-side, and the host automatically completes the two-phase `delivery-check-confirm` / `delivery-check-abort` over a controlled proof channel.
  - CLI entry: `python scripts/orchestration.py delivery-check --node <node> --artifact <path> --commit <sha> --evidence-id <id> --evidence-sha256 <sha256> --checks-json <json> --supervisor-session <id> --supervisor-proof-stdin` (paired with `delivery-check-confirm` / `delivery-check-abort`).
- **`recover` (one-command "continue" recovery)**:
  - Plugin entry: `coordination` tool `workflow` action (`op: "recover"`, optional `task`).
  - CLI entry: `python scripts/recovery.py recover --project <root> [--task <task_id>] [--json]`.

## What's new in 3.4.1 (coordination hotpatch)

- Fixed role identity and ownership: DeepSeek (V4.1 Flash) execution supervisor + specialist
  development/integration engineer; Gemini (4 Hydrogen) primary production + technical research and
  solution design engineer; GPT (6.2 Sol) independent supervisor + strategic advisor.
- Producer-owned remediation: Gemini revises its own research/designs/documents/code after GPT review
  and resubmits; DeepSeek relays/schedules/tracks without taking over; GPT never remediates. Only
  `unavailable`, `quota_exhausted` or `repeated_failure` allows recorded reassignment to another
  role-compliant producer — never GPT. Board `assign`/`pin` accept `--fallback-reason` and audit
  `fallback_history`.
- Independent model context (`_work/agents/<model>/{workspace.json,session.json,context.md}`, no code
  copy). GPT reuses the same-workspace exact-model thread via `codex -a never exec ... resume <id>`;
  new-session reasons are limited to `initial/model_switch/context_full/session_error/task_isolation`,
  and probes are ephemeral with no persistent-session I/O. Gemini persists conversation metadata and
  injects a bounded context capsule into a new conversation; Antigravity 2.43.1 has no public
  send-message RPC (`agentapi --as-user` is sidecar-only), so the plugin honestly records
  `reuse_supported:false` and never spoofs a sidecar or edits app data.
- Exact Model ID/effort validation and platform-reported actual-model checks fail closed: GPT accepts
  only the uniquely bound current-call rollout `turn_context.model`; Gemini checks all nonce-bound
  `PLANNER_RESPONSE.model` steps. Missing/ambiguous/conflicting/mismatched records never become `ok`
  evidence. Requested/resolved/actual model, session id and task owner are persisted.
- Workspace-scoped persistent grants; GPT `-a never` only removes repeated prompts inside the
  sandbox, reviews stay read-only and produce remains workspace-write plus authority guard;
  Antigravity app permissions remain app-owned and are disclosed as a limitation. Fixed Codex 0.180
  strict schema derivation by excluding runner-only `_final_message`/`_runner_meta` without relaxing
  local result validation. The WP0 design document was independently reviewed by GPT and revised by
  Gemini before coding. Candidate-only delivery; no push/release/promotion/activation.
  New helpers: `scripts/agent_sessions.py` (context workspaces, persistent sessions and context
  capsules), `scripts/role_policy.py` (role/remediation ownership) and
  `scripts/selftest_hotpatch.py` (59 offline hotpatch checks).

## What it adds

- **Multi-task workflow board**: every board on one page (status, progress, current owner, blocked
  reason, recent events); incremental SSE behind a revision gate, so an unchanged board never
  spawns python.
- **Model picker + rule gate**: a typable combobox grouped by provider; a review node disables
  same-family / same-model / unknown-family routes inline with the rule number and a one-line
  reason, and `pin`/`assign` are refused server-side with 422 `rule_violation`.
- **Independent review and delivery**: a producer never reaches done on its own result; rework
  attempts, verdicts and the receipt hash chain stay on the board, and delivery binds a resolvable
  commit.
- **Protected local Gemini production**: `gemini:auto` runs through the local Google
  Antigravity app and `scripts/run_gemini.py`; startup preflight rejects CN-classified
  proxy egress, fresh CN refusal logs and unverifiable egress. There is no HTTP Gemini
  second path. DeepSeek is the pure execution supervisor (no production, remediation, or fallback
  takeover); Gemini is the sole producer (and remediates its own work); GPT is the independent
  supervisor and strategic advisor and does not plan, produce or remediate by default. The human
  project owner retains major decisions and final approval.
- **40-rule contract gate**, default OFF: ON injects the contract and registers a single
  `coordination` tool; until the session acknowledges it, every other tool call is denied by a
  host-level guard.
- **Version lock with one-click review**: the running version and digest must be user-verified; a
  staged version offers "pass and enable" or "reject", and a rejection records the reason, writes
  an I1 log and keeps the package unverified.
- **Governance and self-bootstrap**: mandate, L1/L2/L3 decisions, review budget, plan gate,
  baseline comparison, candidate promotion and rollback.
- **Declared optional extensions** (installed disabled, activated separately) and local-only
  I0–I3 logs.

## Workflow board

One board per task lives in `<workspace>/_work/orchestration/<task>.json`. The lead drives it with
the `coordination` tool:

```
coordination({ action: "workflow", op: "init",  task: "api", title: "API 重构" })
coordination({ action: "workflow", op: "plan",  task: "api", nodes_file: "nodes.json", expected_revision: 1 })
coordination({ action: "workflow", op: "start", task: "api", node: "n1", expected_revision: 2 })
```

The panel reads it through four endpoints under `/_multimodel`:

| Endpoint | Purpose |
|---|---|
| `GET /workflow/boards` | index of every board in the workspace, active first |
| `GET /workflow/events?tasks=all` | one SSE stream, frames `{boards, tasks}`, only changed boards |
| `GET /workflow/tasks?ids=a,b` | polling fallback with the same shape |
| `GET /workflow/options?task=&node=` | per-route `eligible / code / rule / reason` for that node |
| `POST /workflow/pin` | assign a model to a node (`expected_revision` guards races) |

Boards are independent: each task keeps its own receipt stream, so advancing one board never makes
another board's chain look stale. The board root is the workspace from the host's workspace
registry (falling back to the process directory); every workflow route also accepts `?project=`.

## Model rules

A model is not "just a name": for a review node the server evaluates independence before anything
is written.

1. Family resolution: `models.config.json` `overrides.<model>.family` beats the shipped
   `assets/families.json` rules; when neither resolves it, the family is **unknown**.
2. A review node then rejects, in order: no producer model yet, unknown family (rule 19, "unknown
   is never independent"), the producer's exact model (rule 2), the producer's family (rule 19),
   a channel the team scan declined (rule 20).
3. The UI shows every rejected route greyed out with its reason; the same verdict is enforced for
   `pin` and `assign`, so bypassing the UI does not bypass the rule.

## Version review

After an update the plugin refuses to inject the contract until a human verifies the running
version and digest. The console offers one click either way:

- **Pass and enable** — runs the checks, stores `verification{decision, by, note, version,
  digest, at}`, bumps the contract epoch and enables the switch.
- **Reject** — records the reason, writes an I1 `verify.rejected` log, keeps the package pending
  and leaves the constrained mode off. A rejection is cleared only by a later pass.

## Install

In the DSH desktop app the package is installed as a profile bundle (the app manages the desktop
profile itself); a standalone verification profile can be used from the CLI:

```sh
dsh plugin --profile coordination-verify add <path-to-this-package>
dsh --profile coordination-verify --port 0 --no-open
```

Open the printed URL, go to **Settings → Multi-model coordination**, press **pass and enable**
once, and only then turn the switch ON. See `docs/install.md` and `docs/workflow.md`.

Supported platform: **DSH 0.4.0-rc.1, desktop profile, Windows 11 x64**. The desktop app was
verified for plugin loading, the `coordination` tool and the `dsh-our-free-model` extension verdict
(upgraded to 3.2.8: `enabled`); the Web profile was not re-tested separately.

## Sync

```sh
git pull --rebase
git add -A && git commit -m "..." && git push
```

On this machine the network proxy is `http://127.0.0.1:7897`; unset `http.proxy` when Clash is not
running. A fresh machine: `git clone https://github.com/zlzyangreal/coordination_of_multiple_large_models.git`.

## Scripts

- `scripts/check_env.py`
- `scripts/session.py`
- `scripts/run_gpt.py`
- `scripts/run_gemini.py`
- `scripts/antigravity_local.py`
- `scripts/authority.py`
- `scripts/plan_gate.py`
- `scripts/review_budget.py`
- `scripts/facts_pack.py`
- `scripts/test_evidence.py`
- `scripts/check_docs.py`
- `scripts/check_rules.py`
- `scripts/release.py`
- `scripts/gate_common.py`
- `scripts/models.py`
- `scripts/model_registry.py`
- `scripts/model_config.py`
- `scripts/model_http.py`
- `scripts/model_route.py`
- `scripts/quota.py`
- `scripts/validate_result.py`
- `scripts/schema_for_codex.py`
- `scripts/reap_turns.py`
- `scripts/build_envelope.py`
- `scripts/iteration.py`
- `scripts/orchestration.py`
- `scripts/recovery.py`
- `scripts/agent_sessions.py`
- `scripts/role_policy.py`
- `scripts/families.py`
- `scripts/eligibility.py`
- `scripts/selftest_models.py`
- `scripts/selftest_gemini.py`

The full command table is in `SKILL.md`.

## Version history

| Version | Date | Change |
|---|---|---|
| 3.4.2 | 2026-12-29 | Hotpatch v3.4.2: DeepSeek pure execution supervisor boundary (Gemini sole producer, GPT independent review, approved rules 1/9/11/17/21/25 locked against parent baseline), lightweight two-phase `delivery-check` gate, Gemini background non-interactive execution (`antigravity_local.py` / `run_gemini.py`), and one-command "continue" recovery (`scripts/recovery.py` / `recover`) |
| 3.2.0 | 2026-11-17 | Multi-task workflow panel on one page, typable model picker, rule-disabled options with reasons, one-click version review; 94 Node tests |
| 3.1.0 | 2026-11-17 | Executable collaboration board (`orchestration.py`, T1–T11, I1–I8), live DAG, per-node model pin, receipt chain; 78 Node tests |
| 3.0.0 | 2026-11-10 | DSH-native bundle: default-OFF switch, 40-rule contract gate, version lock with verified activation, declared optional extensions, local I0–I3 logs |
| 2.4.0 | 2026-11-03 | Human-governed decision authority: mandate, L1/L2/L3, scoped grants, execution guards, decision records |
| 2.3.0 | 2026-11-02 | Self-bootstrap iteration: stable drives a candidate worktree, baseline comparison, user approval, snapshot promotion and rollback |
| 2.2.0 | 2026-10-29 | Executable gates: plan review, review budget, test evidence, facts pack version, workspace identity |
| 2.1.0 | 2026-10-27 | Plan and dispatch split: planner chosen by Reasoning/Design/Agentic/Coding scores, plan reviewed before dispatch |
| 2.0.0 | 2026-10-27 | Multi-provider model access (`models.py` family), team admission, protected lanes, per-project credentials |

## Boundary

Enforcement covers the plugin's own system-prompt injection, `coordination` tool/guard, human-only
install/verify routes, Python gate calls and logs. Host tools outside the plugin, direct
shell/network, other plugins' private paths and model reasoning are outside it. No host-wide
interception, OS sandbox or official certification is claimed.

MIT licensed. The Python engine, references and schemas retain the project's v2.4.0 provenance;
third-party plugins are never bundled.

## v3.4.2 model positioning

This follows the v3.4.2 pure-supervisor and sole-producer role boundaries:

| Model | Default | Primary role | Responsibilities & boundaries |
|---|---|---|---|
| DeepSeek | V4.1 Flash (higher Thinking depth for complex tasks) | Pure execution supervisor | Governance, scheduling plan / WP table, board maintenance, task dispatch and handoff, lightweight `delivery-check`, progress tracking, and delivery summary (**prohibited from production and remediation**) |
| Gemini | 4 Hydrogen (Medium) | Sole producer | Requirement analysis, technical research, solution design, documentation, code implementation, test writing and fixes, release/integration, and self-remediation (**prohibited from `plan`/`review`/`plan-review`/`delivery-check`**) |
| GPT | 6.2 Sol (Medium; 6.3 Astra for complex tasks) | Independent supervisor and strategic advisor | `plan-review`, `review`, strategic risk assessment, and acceptance verification (**prohibited from planning, production, and remediation**) |
| Human | — | Project owner | L1/L2 major decisions, hard constraint changes, budget/scope approval, release/push/activation, and final acceptance |

- **DeepSeek (pure execution supervisor):** requirement breakdown and research-direction clarity,
  scheduling plan and WP table authoring, board maintenance, task dispatch and handoff, lightweight
  `delivery-check`, progress tracking, blocker escalation, and delivery summary. **Prohibited** from
  producing requirement analysis, technical proposals/design documents, code, tests, product docs,
  releases, or integrations; **prohibited** from taking `work`/`integrate`/remediation nodes or
  falling back to producer when Gemini is unavailable (the node keeps its original owner and is
  marked blocked for user escalation).
- **Gemini (sole producer):** handles all production work — requirement analysis, technical
  material/official-docs/open-source research, codebase analysis, technology selection and solution
  design documents, core and peripheral code implementation, test writing and fixes, releases and
  integrations, and revising its own designs/documents/code after GPT review for re-review.
- **GPT (independent supervisor and strategic advisor):** strategic advice on major decisions,
  independent plan review (`plan-review`) and risk assessment, code/architecture/quality/test-result
  audit, and remediation re-check (`review`). It does not plan, take over remediation of reviewed
  work, participate in routine production, or replace human decisions.
- **Human (project owner):** retains major technical decisions and final approval. Not a routable
  model lane; authority is exercised through governance gates, user verification, and promotion
  approval. See `docs/hotpatch-v342-design.md` for detailed hotpatch constraints, session/grant/recovery,
  and gate designs.
- **Boundary:** `plan-review` is fixed to the GPT strategic advisor lane with independence exclusion
  based on the actual planner family; `produce`/`vision` are fixed to `gemini:*`; DeepSeek's
  lightweight `delivery-check` verifies only the 4 basic delivery conditions and never substitutes
  for independent GPT review.
