# Models: registration, verification, routing, budget

## Lanes

The skill has three protected lanes and any number of optional HTTP lanes. The full
grammar, credential rules and failure matrix live in
[model-access.md](model-access.md); this page is the routing summary.

| id | lane | role default | notes |
|---|---|---|---|
| `codex:auto` / `codex:<slug>` | GPT via `scripts/run_gpt.py` | review, plan-review | protected: independent supervisor / strategic advisor; v3.4.2 defaults to `gpt-6.2-sol` (never plans, produces, or remediates by default) |
| `dsh:auto` / `dsh:<slug>` | DeepSeek via the DSH host session | lead, mechanical, plan | protected: pure execution supervisor / planner (`production_share: 0.0`; performs lightweight `delivery-check`, never produces or remediates) |
| `gemini:auto` / `gemini:<slug>` | Gemini via the local Google Antigravity app | produce, vision | protected: sole producer (`production_share: 1.0`) + technical research/solution design; one call path through `scripts/run_gemini.py`; v3.4.2 defaults to `gemini-4-hydrogen-medium` |
| `<provider>/<model>` | HTTP (registry or custom) | none | optional; never a second protected path |
| `chain:<name>` | ordered list of the above | none | virtual id for `models.py call --chain` |

`auto` means "resolve from the host tool's own configuration": for codex that is
`~/.codex/config.toml` (model + effort), for DSH it is the session running the skill, and
for Gemini it is the effort mapping (`low` → Hydrogen Low, default/medium → Hydrogen
Medium, high → Carbon High). Do not bake a slug into the role when the host already
configures one. `lead`, `mechanical`, and `plan` are fixed to `dsh:*`; `produce` and
`vision` are fixed to `gemini:*` (never `dsh:*` or `codex:*`); GPT is fixed to
`review`/`plan-review`, and `plan-review` must exclude the actual planner family so GPT
cannot review its own plan.

## Registry

Model = `slug` (or `provider/model`) + reasoning. Never merge them.

| id | reasoning | role | status | verified |
|---|---|---|---|---|
| `dsh:auto` | — | lead / mechanical / plan (pure supervisor; never produces) | default | the session itself |
| `codex:auto` | config (`medium`/`high`) | review / plan-review (fixed) | default | `models.py test codex:auto` (runner probe) |
| `gemini:auto` | effort-mapped (`low`/`medium`/`high`) | produce / vision (fixed, sole producer) | default | `models.py test gemini:auto` (Antigravity probe) |
| `<provider>/<model>` | provider default | probe / optional calls only | unverified until `models.py test` | `models.py discover` + `list` |

Unverified is not the same as callable-for-everything: an HTTP row with no successful
probe or call is usable only for optional calls and probes, and never for the fixed
protected-lane roles or plan-review. A failed probe leaves the provider unverified without
banning it from ordinary optional calls; repeated call failures cool the model or
provider. Every add/switch/remove is appended to `_work/models/model_changes.log`.

## Verification gate

1. **Spelling / existence**: for the codex lane, the slug must exist in
   `%USERPROFILE%\.codex\models_cache.json` (`models[].slug`); a typo is fixed, not
   called. For an HTTP row, the id must appear in the project catalog
   (`models.py list --json`): configured `models`, a discovered listing, or the
   registry's published rows.
2. **Smoke test**: `models.py test <provider|model>` uses the model listing (no
   generation spent); `--generate` spends one small completion when the provider
   publishes no listing. The codex lane's probe is delegated to `run_gpt.py --probe`
   (ephemeral by design — connectivity only).
3. **Auto-register on success**: `models.py add` / `key set` write the project config
   and 0600 store without interrupting the user; `discover` records the live roster.
   Escalate only when a credential is missing, an OAuth-only provider is chosen, or
   the smoke test fails.
4. Append one line to `_work/models/model_changes.log` for a model switch or a new
   provider (time, request, id, reasoning, result, client version).
5. Always pass the model explicitly where the client supports it: `run_gpt.py -m/--model`
   plus `--effort`, and the HTTP body's `model`. Never rely on config defaults for a
   review call.

## Routing

1. **DeepSeek plans and dispatches; GPT reviews the plan.** `plan` is fixed to the
   DeepSeek pure execution supervisor (`dsh:*`). The supervisor owns the goal/constraint
   governance, development plan, task dependencies, board, dispatch, lightweight
   `delivery-check`, and final gating. GPT independently reviews the plan as strategic
   advisor before production; Gemini is the sole producer (and remediates its own work).
   Historical planning scores are diagnostic only and no longer select a separate planner.
2. **Pin wins, exactly.** Within the fixed role lane, `models.py route --pin <id>` either
   returns that id or exits 3 with the reason; it never substitutes a different provider.
   `models.py use <role> <id>` is the persistent form. A pin outside the role lane is
   `policy_denied`, not a downgrade.
3. **Protected defaults.** `lead`/`mechanical`/`plan` → `dsh`; `review`/`plan-review` → `codex`;
   `produce`/`vision` → `gemini` (sole production lane; `dsh` and `codex` are never permitted
   for `produce` or `vision`). No config, `use`, or pin may move a role to an unapproved lane
   or HTTP. When Gemini is unavailable, backlogged, or failed, routing preserves the `gemini`
   owner and blocks rather than falling back to `dsh` or `codex`.
4. **Capability match**: all production (visual units, technical research/design, core and
   peripheral code, tests, docs, versioning/integration, and remediation) → the Gemini sole
   producer; reasoning-heavy plan/code/acceptance review → the configured GPT supervisor
   while quota allows; orchestration, board maintenance, dispatch, lightweight `delivery-check`,
   and recovery coordination → the DeepSeek pure execution supervisor; independent review →
   a different family from the producer.
5. **Independence**: `route --role review|plan-review --producer <id>` excludes the
   producer's family and excludes rows whose family cannot be established (aggregators).
   Declare `overrides.<model>.family` for a private model; `--allow-unknown-family` accepts
   the risk and must be declared at delivery. GPT cannot review a GPT-authored plan.
6. One artifact, one producer family (`gemini:*`); multi-unit work is sharded cleanly with
   explicit boundaries and self-contained handoffs.
7. Per model: ≤2 concurrent calls; serialize when unstable.
8. Shared facts pack; no divergent assumptions.
9. Handoffs must be self-contained — no "as discussed above".

## Budget: quota-tiered

GPT's share of supervision is not fixed. Read the pool, then allocate only its
plan-review, code-review and acceptance work (it does not produce):

| Tier | DeepSeek lead | Gemini production | GPT supervisor/advisor | Calls |
|---|---|---|---|---|
| S / A | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | plan-review, all code reviews, acceptance; optional second pass at S | one per artifact / group |
| B | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | gates only, batched | batch units and artifacts |
| C | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | visual review only | batch all images into one call |
| R | plan, dispatch, delivery-check, gate & coordinate | essential sole production | one final visual gate, then stop | one call |

- Production is allocated strictly by role, not by the GPT quota tier: Gemini is the sole
  producer (`production_share: 1.0`) and remediates its own work; DeepSeek is the pure
  execution supervisor (`production_share: 0.0`) and never produces or fills in. Neither
  DeepSeek nor GPT ever becomes a production fallback.
- `model_reasoning_effort` stays at the configured level; tiers change how many GPT
  supervision calls are made, not effort. Only tier R may drop one notch for a single gate,
  recorded in the ledger.
- Read before routing and re-read after every batch: `python scripts/quota.py`; bands,
  burn/pace/weekly overrides, reserve and worked examples live in
  [quota-routing.md](quota-routing.md).
- HTTP providers have no meters here: their declared `limits` are counted locally
  (`models.py budget`), and an unknown quota is "unknown", never "unlimited".
- When the pool is tight, keep the key-node gates and reduce optional extra passes; do not
  move production to GPT or DeepSeek. At S the expiry is best spent on an extra review/polish
  pass, never on replacing Gemini production.
- Orchestration, board updates, dispatch, lightweight `delivery-check`, and recovery
  coordination: DeepSeek lead, at every tier (all code, script, doc, and test production
  remains Gemini).
- Two consecutive failures on one model: stop retrying, change path. Cooldowns and the
  per-model call log live in `_work/models/state.json` and `model_calls.jsonl`.
- ≤3 formatting/restructure passes; afterwards log issues only.
- Final report: 5 h and weekly used start→end, calls, tier path, wait time, wasted
  capacity, and (when HTTP lanes were used) which provider produced or reviewed.

## Production evidence & delivery-check

- **Sole-producer call receipts**: Every `produce` or `vision` call runs on `gemini:*`
  via `scripts/run_gemini.py` (never `dsh:*` or `codex:*`) and writes a call record in
  `_work/calls/<request_id>.json` plus an entry in `_work/models/model_calls.jsonl`.
- **Verifiable artifact & evidence binding**: Each `work` / `integrate` deliverable must
  bind `task_id`, `node_id`, `attempt`, real-time disk `artifact_sha256`, `commit`, and
  applicable `evidence_id` / `evidence_sha256` (`test_evidence.py` receipts for code/test
  changes, or real verification outputs such as `check_docs.py` / `check_rules.py` /
  `plan_gate.py` or bound `_work/calls/<request_id>.json` for pure doc/config work).
- **Lightweight `delivery-check` before GPT `review`**: DeepSeek verifies only the 4
  formal delivery checks (`task_completed`, `artifacts_complete`, `basic_requirements_covered`,
  `verification_evidence_submitted`) and never substitutes for GPT `review`. Passing
  `delivery-check` unlocks GPT `review`; GPT `fail` routes directly back to Gemini
  (`rework`), and GPT `pass` marks both `review` and `producer` `done` with no second
  DeepSeek deep review.

> **v3.4.2 identity:** DeepSeek is the pure execution supervisor (`production_share: 0.0`; plans, dispatches, runs lightweight `delivery-check`, and gates/coordinates, never produces or remediates); Gemini is the sole producer (`production_share: 1.0`) plus technical research and solution design engineer (and remediates its own work); GPT is independent supervisor plus strategic advisor and does not plan, produce or remediate by default; the human retains major decisions and final approval. Protected families openai/deepseek/google have no HTTP second path (the legacy `allowProtectedFamily` flag unlocks nothing).
