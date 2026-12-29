# Model access: lanes, credentials, routing, failure

The skill runs three protected lanes and optional HTTP providers beside them — free/keyless,
API key, custom base URL, local server, or a token minted by an account CLI — under one
catalog, one router and one call path.

## Identity (v3.4.2)

The user's detailed role document is authoritative:

| Model | Default | Primary role | Secondary role |
|---|---|---|---|
| DeepSeek | V4.1 Flash (Thinking for complex tasks) | Pure execution supervisor | — |
| Gemini | 4 Hydrogen (Medium) | Primary production engineer (sole producer) | Technical research and solution design engineer |
| GPT | 6.2 Sol (Medium) | Independent supervisor | Strategic advisor |
| Human | — | Project owner | Major decisions and final approval |

DeepSeek is the pure execution supervisor (`production_share: 0.0`): it plans and
dispatches, manages quota/resources, performs lightweight `delivery-check`, and integrates
and gates results; it **never** produces, remediates, or fills in production. Gemini is
the **sole producer** (`production_share: 1.0`) plus technical research and solution
design engineer, and remediates its own designs/documents/code. GPT independently reviews
the plan before production and audits key code/testing/acceptance evidence; it does not
plan or produce by default and is used at key nodes, not every edit. The human retains
major decisions and final approval and is not a routable model lane.

## Lanes (and what is protected)

| id form | lane | called by | status |
|---|---|---|---|
| `codex:<slug>` | GPT through the codex CLI | `scripts/run_gpt.py` only | **protected — independent supervisor / strategic advisor** |
| `codex:auto` | whatever `~/.codex/config.toml` names (v3.4.2 default model `gpt-6.2-sol`) | `run_gpt.py` | default for `review` / `plan-review` |
| `dsh:<slug>` | DeepSeek through the DSH host session | the lead session (never a script) | **protected — pure execution supervisor / planner (never produces)** |
| `dsh:auto` | the lead itself | the host | default for `lead` / `mechanical` / `plan` |
| `gemini:<slug>` | Gemini through the local Google Antigravity app | `scripts/run_gemini.py` only | **protected — sole producer + technical research/solution design** |
| `gemini:auto` | effort-mapped Gemini request model | `run_gemini.py` | default for `produce` / `vision` |
| `<provider>/<model>` | any HTTP endpoint | `scripts/models.py call` | additive; never a second protected path |
| `chain:<name>` | an ordered list of the above | `scripts/models.py call --chain` | virtual |

`auto` is deliberate: `codex:auto` resolves model and effort from `~/.codex/config.toml`
(v3.4.2 defaults to `gpt-6.2-sol`), `dsh:auto` means the session reading this, and
`gemini:auto` resolves to `gemini-4-hydrogen-medium` by default. Adding a provider never
changes these defaults. `lead`, `mechanical` and `plan` are fixed to `dsh:*`; `review` and
`plan-review` to `codex:*`; `produce` and `vision` are fixed to `gemini:*` and never
`dsh:*` or `codex:*`. `plan-review` is GPT's strategic-advisor lane and still excludes the actual
planner family, so a GPT-authored plan cannot be reviewed by GPT.

An HTTP provider is usable for ordinary optional calls and probes as soon as it is
configured, but the v3.4.2 fixed-role lanes mean it cannot stand in for `plan`, `review`,
`plan-review`, `produce`, `vision`, `lead` or `mechanical`. Adds, role switches and
removals append a row to `_work/models/model_changes.log`.

`models.py call --model dsh:...` **refuses** (exit 2). A script that spawned its own
DeepSeek caller would be a second, unrecorded lead; the protected path stays the host
session. `models.py test codex:auto` delegates to `run_gpt.py --probe`, so there is
exactly one GPT call path; `models.py test gemini:auto` delegates to `run_gemini.py --probe`
and there is exactly one Gemini call path.

**Protected families.** In v3.4.2 an HTTP row belonging to openai, deepseek or google is
always unusable for routing, calls, production, review or evidence. The legacy
`allowProtectedFamily` flag unlocks nothing. Each protected family has its own lane
(`codex` / `dsh` / `gemini`), and a model reached over HTTP is never a substitute. A failed
protected lane stops the call; only a new explicit request id may choose another lane.

## Configuration is per project

```
<project>/_work/models/
├── config.json        providers, lanes, roles, chains, budgets   (safe to read/share)
├── credentials.json   secrets                                    (0600, never printed)
└── state.json         health, cooldowns, usage, rotation         (disposable)
```

Resolution order (lowest to highest): built-in default → `~/.coord-models/config.json`
(only with `--scope user` writes) → `<project>/_work/models/config.json`. The project
file wins. `COORD_MODELS_HOME` moves the user-level directory, which is what the test
suite uses to stay hermetic.

Two projects never share state: a chain created for one deliverable cannot reroute
another. `--scope user` is the only way to share a provider roster or key, and even
then the project file overrides it.

## Credentials

Precedence for one provider (first hit wins):

1. `credential` spec in the provider setting
2. inline `apiKey` (**warned**: it is a readable file)
3. the store written by `models.py key set` (project, then user)
4. the provider's declared environment variable (registry `auth.env`)

```json
"credential": {"source": "env", "name": "COMPANY_LLM_KEY"}
"credential": {"source": "file", "path": "~/.qoder/token", "json": "access_token"}
"credential": {"source": "command", "argv": ["qoder", "auth", "token"], "timeoutSeconds": 30}
```

- A `command` spec runs **without a shell** (`argv` preferred; a plain `command`
  string is split with `shlex`, no metacharacter expansion), so a project config
  cannot smuggle a pipeline into a read command.
- `list`, `route`, `show`, `key status` and `doctor` **never execute** a credential
  command. They treat a declared command as configured ("minted on use"). Only an
  explicit `call`, `test` or `discover` mints it.
- A failing command's stderr is withheld: login helpers are exactly the programs
  that print a token on failure. Run the command yourself to see why it failed.
- Values never reach stdout, `state.json`, `model_calls.jsonl` or the review ledger:
  status output is `hasKey` + `…last4`, and provider error bodies are scrubbed
  against the resolved key before they are printed or stored.
- The store is written atomically, mode 0600, and on Windows its ACL is replaced with
  the current user (`icacls`). `models.py doctor` verifies the effective ACL; if the
  hardening failed, `key set` warns and doctor fails, rather than implying privacy
  that does not exist.
- `providers.registry.json` includes `oauth` / `adc` rows for completeness. They are
  shown as **not drivable**: their credentials are minted by an interactive sign-in
  or a cloud identity flow this skill cannot run. Use the vendor client, then import
  the resulting token as a `token`/`command` credential.

## Accounts: login is the vendor's job

A platform that authenticates a *person* (browser OAuth, device code, QR scan) is not
something a coordination CLI should reimplement: the password prompt, the redirect and
the token exchange belong to the vendor client. The skill therefore supports a
vendor-mediated account lifecycle:

```json
"account": {
  "loginArgv":  ["qoder", "login"],
  "statusArgv": ["qoder", "whoami"],
  "logoutArgv": ["qoder", "logout"],
  "timeoutSeconds": 300
}
```

```bash
python scripts/models.py account login  qoder_local   # launches the vendor flow
python scripts/models.py account status qoder_local   # vendor whoami, redacted
python scripts/models.py account logout qoder_local   # vendor logout + token cleared
python scripts/models.py account list                 # configured accounts
```

- Commands are argv lists, never a shell; login/logout inherit the terminal so an
  interactive prompt works, status output is captured and redacted.
- The skill stores **no password**: it records `loggedIn`, the time and the vendor's own
  status line in `state.json`, and clears the project/user stored token on logout.
- A call still obtains its token through the provider's `credential` spec (typically
  `{"source": "command", "argv": ["qoder", "auth", "token"]}`), so "login" and "call"
  share one credential source and re-login is just `account login` again.
- The reference project's ten browser-OAuth channels remain out of scope as *built-in*
  channels; this is the supported way to bring one of them in without reimplementing its
  sign-in.

## Task team: scan, ask, add

Configured is not the same as approved. At the start of a task the agent scans what could
join, shows the user the candidates, and adds only the ones the user accepts:

```bash
python scripts/models.py team scan            # configured + local ports + env keys found
python scripts/models.py team scan --json     # for the assistant to present
python scripts/models.py team add mock_a/mock-ok local_0/qwen3:8b
python scripts/models.py team decline mock_a/mock-400
python scripts/models.py team show
python scripts/models.py team clear           # back to "every configured provider"
```

- **Scan never joins anything.** It reports configured models with availability, family,
  context window and declared limits, probes common local ports (Ollama 11434, LM Studio
  1234, llama.cpp 8080, vLLM 8000) plus any `--detect <base-url>`, and offers registry
  providers whose API-key environment variable is already set. No secret is printed.
- **Team file = the task's allowlist.** `<project>/_work/models/team.json` records
  `added` and `declined`. **Its existence is the switch**: any existing team document is
  an allowlist, even `{}`; a row that is not in `added` is inactive (`usable: false`,
  reason "not in this task's team"), even if it is configured. A **missing** file is the
  pre-2.0 behaviour (every configured provider participates). Malformed team files fail
  closed.
- **Approval is bound to what was scanned.** Each candidate carries a fingerprint of
  provider, endpoint, wire, auth kind and model. If the config changes after the scan,
  `team add` refuses that candidate and asks for a new scan and a new user decision.
- **The protected lanes are never "team members".** `dsh`/`codex`/`gemini` stay the
  defaults and are not affected by team approval; only optional HTTP rows are gated.
- **Approval verifies the exact model.** `team add` requires the approved model id to be
  present in the provider's listing; a provider that publishes no listing is refused
  unless `--allow-unverified` is passed deliberately. A protected-family HTTP row remains
  unusable even if added (`allowProtectedFamily` unlocks nothing); a failed verification
  leaves the team and health state untouched.
- **Unapproved rows are not probed.** `test`/`test --generate`, `call`, chains and pins
  refuse a non-team row before any credential resolution or network request.
- **Refusal is recorded, not remembered silently.** `team decline` writes the candidate to
  `declined`; it is not reconsidered in this task. Clearing the team restores the
  all-configured mode.
- The scan result is cached in `team_scan.json` so `team add` can configure a detected
  local service (base URL + discovered models) without the user retyping it; the
  fingerprint invalidates a stale cache.

## Planner, dispatcher, and strategic review

DeepSeek is both the execution supervisor that formulates the technical route/development
plan and the dispatcher that decomposes tasks, assigns producers and owns integration.
GPT is the independent strategic advisor that reviews that plan before production; it is
not the planner. The plan is reviewed by a different family and rejected if the reviewer is
the planner family.

```bash
python scripts/models.py route --role plan             # DeepSeek supervisor; scores are diagnostic
python scripts/models.py plan --requirements req.md    # write a plan brief for the lead session
python scripts/models.py plan --requirements req.md --planner dsh:auto
python scripts/models.py plan --requirements req.md --dry-run
```

In v3.4.2 the `plan` role is fixed to `dsh:*` (DeepSeek execution supervisor). A config
entry, `use` or `--pin` cannot move planning to GPT, Gemini or HTTP; those are refused with
`policy_denied`. The historical four planning scores remain visible for diagnostics, but
they no longer choose a separate planner model.

- `models.py plan` writes a brief to `_work/plan/requests/<id>.md` for the DeepSeek lead
  to draft. Because a script cannot spawn the DSH host session, the command exits 2 after
  writing the brief; it does not forge `plan.md` or a successful planner call.
- The lead writes the plan to `<project>/_work/plan/plan.md`; a `planner.json` is optional
  for lead-authored plans and, when present, must bind the current plan hash/mtime.
- `call --role plan` refuses and points to the plan command.
- The plan ends with a work-package table (`| id | output | DoD |`). GPT performs the
  independent `plan-review` through `codex:*` before production; `plan_gate.py check` binds
  the plan hash/mtime, envelope, result, call record and reviewer family, and requires the
  GPT strategic advisor on the codex lane.
- `plan_gate.py` rejects a non-GPT or same-family plan reviewer. `models.py call` with no
  `--role` is inferred as `produce` and runs the gate on every lane before
  credentials/network; `--role probe` is text-only and never counts as production.
- `models.py call --role produce` routes exclusively to the protected local Gemini lane;
  both DeepSeek (`dsh:*`) and GPT (`codex:*`) `produce` or fallback requests are
  `policy_denied`. Production evidence is not adopted until `review_budget.py adopt`
  records the decision.

## Providers and model rows

`models.py providers` lists the vendored registry (76 providers: 61 API-key, 10
free-tier, 3 local, 2 OAuth). Add one for this project:

```bash
python scripts/models.py add deepseek --models deepseek-v4-pro
python scripts/models.py key set deepseek            # reads stdin, prints only …last4
python scripts/models.py discover deepseek           # live listing, no generation spent
python scripts/models.py add ollama                  # local, no credential
python scripts/models.py add-custom my_gateway --base-url https://llm.internal/v1 \
    --models internal-chat-1 --format openai-chat --auth apiKey
```

- `format` is one of `openai-chat`, `openai-responses`, `anthropic-messages`; the
  vendored row normally declares it and a custom row defaults to `openai-chat`.
- `models` is the contract. When it is absent, a discovered listing is used, then the
  registry's published ids. A discovered list is a cache, never an override.
- A custom endpoint gets `<base>/models` derived for `discover` only when it is
  OpenAI-compatible and declares no `modelsUrl`; vendored providers without a declared
  listing are not guessed at.
- `overrides.<model>` can correct capability data for models the registry does not
  describe (local models, private deployments): `vision`, `reasoning`,
  `contextWindow`, `maxOutput`, and `family` (see independence below).
- `limits` (`callsPerDay`, `tokensPerDay`) are counted from `state.json` usage; the
  router demotes a provider that has spent its declared budget and the call path
  skips it instead of spending more.

## Availability and failure

`test <provider|model>` uses the model listing (a key check that spends no
generation). `--generate` spends one tiny completion, which is the only way to verify
a provider that publishes no listing.

Failures are classified by status first, text second, into scopes:

| kind | scope | fallback? | cooldown |
|---|---|---|---|
| `auth`, `permission`, `billing` | provider (whole row) | later calls skip it | 6–12 h |
| `rate_limit` (429) | model | yes, next link | provider `Retry-After`, else 15 min |
| `overloaded` / `upstream` (5xx) | model | yes, after one retry | 2 min |
| `timeout`, `transport` | model | yes, after one retry | 30–60 s |
| `model_missing` (404 naming a model) | model | yes | 1 h on that model |
| `endpoint_missing` (404 on the URL) | request | **no** | none |
| `invalid_request` (400/413/422) | request | **no** | none |
| `empty_response` | model | yes | 30 s |

- A request-scoped defect is our bug or a wrong base URL; walking to another provider
  would hide it. The CLI exits 4 and prints the provider's own message.
- `rate_limit`/`5xx` cool only the failing model, so a chain inside one provider still
  works. Credential-level refusals cool the provider, because every model behind that
  key will fail the same way.
- Retries are bounded by `defaults.retryTransient` (default 1, `0` = one attempt) and
  only for transient kinds; a 429 or an auth refusal moves to the next link at once.
- Every attempt lands in `_work/models/model_calls.jsonl` (redacted) and updates
  `state.json`; the call record is the evidence, not the claim.

## Routing

```bash
python scripts/models.py route --role review --producer gemini:auto
python scripts/models.py route --role vision --needs vision
python scripts/models.py route --role produce            # protected local Gemini by default
python scripts/models.py route --role lead --pin dsh:auto
python scripts/models.py use produce gemini:auto         # switch within allowed lanes
```

Selection order: the fixed role lane policy (out-of-lane config/pin is `policy_denied`)
→ an explicit `--pin` (exact, else exit 3 — never a substitute) → the role's configured
model (`use`) → the protected lane default → capability, health, budget and the `preference`
list. The GPT quota tier governs GPT plan-review, code-review and acceptance allocation; it
does not choose or replace Gemini's sole production lane. `plan-review` additionally excludes
the actual planner family.

For `review`, the producer's **family** is excluded (`--producer <id>`), and a row
whose family cannot be established is excluded as well: an aggregator selling
`openai/gpt-*` next to a codex-produced artifact would otherwise look independent.
Declare `overrides.<model>.family` for a private model, or pass
`--allow-unknown-family` when you accept that the independence claim is unverified.
When no candidate survives, routing fails (exit 3) instead of shipping a same-family
review.

`auto` for `produce` and `vision` resolves exclusively to the local Gemini lane
(`gemini:auto`). When Gemini is unavailable, backlogged, or failed, routing preserves the
Gemini owner and blocks — neither DeepSeek (`dsh:*`) nor GPT (`codex:*`) is a production
fallback.

## Chains

```bash
python scripts/models.py chains set review-safe \
    --models codex:auto,deepseek/deepseek-v4-pro,ollama/qwen3:8b --strategy fallback
python scripts/models.py chains show review-safe
python scripts/models.py call --chain review-safe --prompt-file brief.md --output out.md
```

`fallback` is a fixed ladder; `round-robin` rotates the head and sticks for
`stickyLimit` turns; `smart` demotes cooling/over-budget links; `pace` additionally
uses the codex quota reading. Links that are missing, unusable, cooling or protected
are dropped **with the reason** (`chains show`), never silently replaced.

## Calling

```bash
python scripts/models.py call --model mock_a/mock-ok --prompt "hello" --output out.md
python scripts/models.py call --chain review-safe --prompt-file _work/brief.md --json
python scripts/models.py call --model codex:auto --prompt-file brief.md --dry-run
```

- Output: the answer on stdout (or `--output`), plus `--json` for a record with
  `requestId`, `model`, `usage`, `latencySeconds`, `attempts`, `dropped`.
- The codex lane builds a `run_gpt.py` invocation (`--calls-dir` and `--ledger` inside
  the selected project, `cwd=project`) and returns the runner's exit code; an empty
  payload is a failed attempt, not a success.
- `call --role lead` / `--role mechanical` refuses: that role is the session, not a model
  a script can call. `call --role produce` and `--role vision` route exclusively to local
  Gemini; any `dsh:*` or `codex:*` production or fallback request is `policy_denied`. A
  `dsh` row is never offered as a fallback link, because a fallback that cannot be called
  is not a fallback. `call --role plan` refuses and points to `models.py plan`, which
  writes the DeepSeek lead's brief.
- A `call` with no `--role` is **production**: it is inferred as `produce` and must pass
  `plan_gate.py` on every lane. `--role probe` is the explicit text-only path
  (`--output`, `--result-path`, `--schema`, `--envelope`, `--work-package` and
  `--produce-artifact` are refused); it can never be adopted or counted as production.
- `--role review|plan-review` requires `--schema`, `--envelope`, `--result-path` and
  `--milestone`. Both are fixed to GPT on the codex lane; `plan-review` additionally
  excludes the actual planner family. The codex lane forwards to `run_gpt.py`; Gemini is
  never a reviewer. HTTP responses are parsed as JSON and validated only for optional
  probe calls; HTTP cannot serve review or plan-review.
- The HTTP lane is non-streaming by design: a coordination call is a bounded unit of
  work whose result the lead reads in full, and every OpenAI-compatible local server
  implements the non-streaming shape.

Exit codes: `0` ok, `1` failure, `2` misuse/unavailable (including a `dsh:*` call),
`3` no usable candidate / exact pin unusable, `4` request-scoped defect (no fallback),
`5` all links failed.

## Boundaries

- Browser OAuth sign-in flows, and gateways that require a minted session id plus
  vendor-specific headers (the reference project's anonymous free lane and Kilo
  channel), are **not** reproduced here. The registry lists the former as not
  drivable; for the latter use the reference plugin. Importing a token those clients
  already minted is the supported path.
- This layer is a client, not a broker: it does not proxy, cache or reshape requests
  for other tools. The reference project's local gateway is out of scope.
- Configuration is code-equivalent for `command` credentials: only run projects you
  trust, and keep `credentials.json` out of version control (`_work/` already is).

## Compatibility

With no `_work/models/config.json`, the v3.4.2 defaults are: `lead`, `mechanical` and
`plan` use `dsh:auto` (DeepSeek); `review` and `plan-review` use `codex:gpt-6.2-sol` (GPT);
`produce` and `vision` use `gemini:auto`. The envelope/schema/zero-write review gate is
unchanged. The local Gemini lane is `scripts/run_gemini.py` + `scripts/antigravity_local.py`;
it never adds an HTTP Gemini second path.
