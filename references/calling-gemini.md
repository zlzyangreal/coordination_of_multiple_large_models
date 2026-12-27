# Calling local Gemini (Antigravity App)

Gemini is the protected primary-production engineer and technical research/solution-design engineer. It has one entry point,
`scripts/run_gemini.py`, which talks only to the running local Google Antigravity desktop
app. There is no HTTP Google/Gemini second path and no automatic fallback to Codex or DSH.
DeepSeek is the secondary specialist/integration/fill-in producer; the DeepSeek lead plans
and dispatches, and GPT independently reviews the plan and delivered code. Gemini researches
official/technical materials and the codebase, designs candidate solutions and documents, leads
production/testing/debugging, and revises its own designs/documents/code after GPT review.

## Runtime

- Discover from `~/.gemini/antigravity/daemon/hub_<httpPort>.json` (or `COORD_ANTIGRAVITY_HOME`).
- Validate hub filename port == payload httpPort, live process image `resources/bin/language_server.exe`,
  install `version` == hub `lsVersion`, fresh hub mtime (not after PID creation time), and that
  the loopback port is a TCP LISTEN socket owned by that PID.
- Call `product.v1.ConversationService/CreateConversation` and `GetConversation` with
  `Connect-Protocol-Version: 1` and `x-antigravity-csrf-token`; never follow redirects; reject
  non-loopback endpoints. CSRF tokens are never printed or stored in the call record.
- Read `~/.gemini/antigravity/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl`
  (complete newline-terminated JSONL only; the simplified transcript is diagnostic only).
- Antigravity cloud location/permission failures are returned as errors. A CN location restriction
  is a real runtime failure; do not fake success or silently change lanes.

## Models

`gemini:auto` resolves by effort: `low` → `gemini-4-hydrogen-low`, `medium`/default →
`gemini-4-hydrogen-medium`, `high` → `gemini-4-carbon-high`. Explicit ids
`gemini-4-carbon-medium`/`gemini-4-carbon-high` are valid upgrades; explicit model/effort pairs
must match or the runner exits 2 before contacting the host. The resolved id is sent in the RPC
`model` field and recorded with requested/resolved model and effort.

## Roles and records

- `produce`: technical research/design documents, primary production, tests/debugging and Gemini's
  own remediation work. Requires a reviewed plan,
  `--work-package`, `--produce-artifact`, clean cwd and `--sandbox workspace-write`; a
  Markdown/text final message is captured to `_work/out/<request_id>/payload.md`; artifact
  path/hash and a runner binding are recorded. The DeepSeek lead may also produce
  specialist/integration/fill-in work in the host session.
- `plan`, `review`, `plan-review`: policy-denied on the Gemini lane. DeepSeek owns the
  technical plan; GPT owns independent plan/code review and acceptance. Gemini is not the
  strategic advisor and must not review its own production.
- `probe`: text only; no output/result/schema/envelope; never production evidence.
- All calls write `_work/calls/<request_id>.json`, `.events.jsonl`, and
  `.binding.json` when applicable. No ephemeral production call exists.
- `isolation: detected-not-prevented`: the app owns its permissions; the plugin cannot
  hard-sandbox it like Codex. Production is checked for declared artifacts hashes and
  allowed outputs, but do not claim OS enforcement of Antigravity's own tools.
- **Persistent session and actual-model checks (v3.5.0):** `_work/agents/gemini/` stores the
  independent workspace/context metadata and history. Antigravity 2.43.1 public Connect
  `ConversationService` exposes Create/Get/List/Update/Delete but no user-message continuation RPC;
  `agentapi send-message --as-user` is restricted to sidecars. The runner therefore creates a new
  conversation per call, injects a bounded context capsule, records `reuse_supported:false` and
  never spoofs a sidecar or edits app data. Before launch it resolves the exact model/effort; after
  launch every `PLANNER_RESPONSE.model` bound to this call's nonce must exist and equal the resolved
  model, otherwise the result is `model-mismatch`, fails closed and is not ok evidence.

## Startup preflight (session-8c514429 solved issue)

Every Gemini call/startup runs `antigravity_local.startup_check` before using the host:

- It reads the system/Clash proxy and checks the public egress country (e.g. `ipinfo.io/json`).
  If the exit is classified **CN**, it fails closed with `location_cn` — do **not** retry blindly.
- It scans the current Antigravity `language_server.log` for fresh `Detected location: CN` /
  `User location is not supported for the API use` refusals and fails with the same code.
- It fails closed with `egress_unverified` when the proxy/egress cannot be checked.
- Root cause solved in session-8c514429: the JP Clash exit IP (`95.85.94.57`, G-Core) was
  geolocated as CN by Google even though `language_server` used the proxy; switching Clash to the
  **US Los Angeles** node (`94.26.31.184`, Hivelocity) removed the CN 403/400 and Gemini replied
  successfully. Keep a non-CN exit or switch nodes before restarting Antigravity; never fake success.

CLI: `python scripts/antigravity_local.py --bootstrap` prints the hub + egress verdict.
