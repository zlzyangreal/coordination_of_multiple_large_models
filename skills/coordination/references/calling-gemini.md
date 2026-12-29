# Calling local Gemini (Antigravity App)

Gemini is the **sole producer** (`primary_production_engineer+technical_research_and_design`). It has one
entry point, `scripts/run_gemini.py`, which talks only to the running local Google Antigravity
desktop app (reusing a healthy live instance or launching one in hidden-window background mode).
There is no HTTP Google/Gemini second path and **no production fallback** to Codex/GPT or DSH/DeepSeek.

- **Gemini (sole producer)**: owns all production work—requirements analysis, technical/official/open-source
  research, codebase analysis, candidate solution design and documentation, core and peripheral code
  implementation, tests and debugging, versioning/integration, and remediation of its own designs,
  documents, and code after GPT review.
- **DeepSeek (pure execution supervisor)**: owns demand breakdown, scheduling/WP planning, board
  maintenance, task dispatch/handoff, lightweight `delivery-check`, progress tracking, blocker
  reporting, and delivery summary. DeepSeek **never** produces code, docs, tests, or integration,
  and **never** takes over production when Gemini is unavailable.
- **GPT (independent supervisor & strategic advisor)**: owns independent `plan-review` and `review`
  (`scripts/run_gpt.py`) and never produces or remediates nodes.

## Runtime and hidden-window background execution

- Discover from `~/.gemini/antigravity/daemon/hub_<httpPort>.json` (or `COORD_ANTIGRAVITY_HOME`).
- Validate hub filename port == payload `httpPort`, live process image `resources/bin/language_server.exe`,
  install `version` == hub `lsVersion`, fresh hub mtime (not after PID creation time), and that
  the loopback port is a TCP LISTEN socket owned by that PID.
- Call `product.v1.ConversationService/CreateConversation` and `GetConversation` with
  `Connect-Protocol-Version: 1` and `x-antigravity-csrf-token`; never follow redirects; reject
  non-loopback endpoints. CSRF tokens are never printed or stored in the call record.
- Read `~/.gemini/antigravity/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl`
  (complete newline-terminated JSONL only; the simplified transcript is diagnostic only).
- **Hidden-window background runtime (`antigravity_local.ensure_background_runtime`, Windows)**:
  - Serialized under `launch_lock`; reuses an existing healthy runtime when already running.
  - If an external `Antigravity.exe` is `starting` (hub not yet written), waits up to `--launch-timeout`
    (default `30.0`s) instead of spawning a duplicate process. Conflicting or corrupt hubs fail closed
    immediately with `instance_invalid` (never folded into `not_running`).
  - When `not_running` (unless `--no-auto-launch` is set), verifies `egress_probe()` is non-CN before
    spawning, strips `ELECTRON_RUN_AS_NODE` and `ELECTRON_OZONE_PLATFORM_HINT`, and launches
    `Antigravity.exe` with `SW_HIDE` + `CREATE_NO_WINDOW` and `DEVNULL` stdio—no visible window,
    no terminal capture, and no interactive prompts.
  - During startup polling, checks `_process_main_window_handles`: if any visible window appears
    (`MainWindowHandle != 0`), fails closed with `interactive_window_detected` (refusing interactive
    fallback). Authentication or CN-location failures fail closed with `auth_required` / `location_cn`.
- Antigravity cloud location/permission failures are returned as errors. A CN location restriction
  is a real runtime failure; do not fake success or silently change lanes.

## Models

`gemini:auto` resolves by effort: `low` → `gemini-4-hydrogen-low`, `medium`/default →
`gemini-4-hydrogen-medium`, `high` → `gemini-4-carbon-high`. Explicit ids
`gemini-4-carbon-medium`/`gemini-4-carbon-high` are valid upgrades; explicit model/effort pairs
must match or the runner exits 2 before contacting the host. The resolved id is sent in the RPC
`model` field and recorded with requested/resolved model and effort.

## Roles, records, and session boundaries

- `produce`: sole production lane for technical research/design documents, primary and peripheral
  code, tests/debugging, integration, and Gemini's own remediation work. Requires a reviewed plan,
  `--work-package`, `--produce-artifact`, clean cwd (or verified `--resume-intent` partial artifacts),
  and `--sandbox workspace-write`; a Markdown/text final message is captured to
  `_work/out/<request_id>/payload.md`; artifact path/hash and a runner binding are recorded.
- **No DeepSeek production fallback**: `scripts/role_policy.py` forbids both `deepseek` and `gpt` on
  `work`/`integrate`/rework nodes (`deepseek_production_forbidden`), even with `--fallback-reason`,
  and `scripts/agent_sessions.py` (`task_owner_for`) restricts `produce` exclusively to `gemini`.
  If Gemini cannot run (e.g. `location_cn`, `egress_unverified`, `auth_required`,
  `background_launch_failed`, `interactive_window_detected`), the node keeps `gemini` as owner and
  reports the blocker to the user.
- `plan`, `review`, `plan-review`: policy-denied on the Gemini lane (`role_policy_problem`). DeepSeek
  owns planning (`plan`) and lightweight 4-check `delivery-check`; GPT owns independent `review` and
  `plan-review`. Gemini is not the strategic advisor and must not review its own production.
- `probe`: text only (`session_mode: "ephemeral_probe"`); no output/result/schema/envelope; does not
  mutate `_work/agents/gemini/` persistent state and is never production evidence.
- All calls write `_work/calls/<request_id>.json`, `.events.jsonl`, and `.binding.json` when
  applicable. No ephemeral production call exists.
- `isolation: detected-not-prevented`: the app owns its permissions; the plugin cannot hard-sandbox
  it like Codex. Production is checked for declared artifact hashes and complete workspace scope
  (including HEAD, staged/unstaged, untracked, and monitored ignored paths), but do not claim OS
  enforcement of Antigravity's own tools.
- **Session boundaries and recovery (v3.4.2)**:
  - `_work/agents/gemini/` stores isolated context metadata (`workspace.json`, `session.json`,
    `context.md`), without copying project source code.
  - Physical conversation reuse is not supported (`reuse_supported: false`, `session_reused: false`):
    Antigravity 2.43.1 public Connect `ConversationService` exposes Create/Get/List/Update/Delete only;
    `agentapi send-message --as-user` is restricted to sidecars. Each new production call creates a
    new conversation, injects a bounded context capsule (plus `recovery_capsule` on recovery), and
    never spoofs a sidecar or edits app data.
  - On interruption/crash recovery (`scripts/recovery.py` / `recover`), `run_gemini.py` persists
    dispatch intents under `_work/dispatch/` (`--task-id`, `--node-id`, `--attempt`, `--resume-intent`,
    `--allow-commit`). In-flight or completed conversations are polled/adopted read-only via
    `--poll-conversation <id> [--wait]` (verifying matching `remote_session_id` and `binding_nonce`);
    confirmed interrupted intents are archived with `supersedes_*` / `supersession_proof` and
    restarted on the Gemini lane with migrated context and verified partial workspace artifacts.
  - **Actual-model check**: before launch the runner resolves the exact model/effort; after launch,
    `verify_gemini_planner_models` verifies every `PLANNER_RESPONSE.model` bound to this call's nonce
    exists and equals the resolved model, otherwise failing closed with `model_mismatch`.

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

CLI:
- `python scripts/antigravity_local.py --bootstrap` — validate live hub, handshake, and egress/location.
- `python scripts/antigravity_local.py --ensure-background [--timeout 30]` — ensure a hidden-window background runtime.
- `python scripts/antigravity_local.py --status [--conversation-id <id>] [--nonce <nonce>]` — inspect runtime and optional conversation/nonce status without creating a session.
