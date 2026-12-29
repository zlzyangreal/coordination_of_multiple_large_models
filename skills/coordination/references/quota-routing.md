# Quota-adaptive routing: 5 h window, weekly cap

The scarce resource is not "GPT calls" but **Codex quota**: a fixed pool per 5 h window
(`primary`, `window_minutes=300`) plus a 7 d cap (`secondary`, `window_minutes=10080`).
Both are read from the CLI, not guessed.

## Principle

1. **Percent alone is the wrong input.** The same 40% means "use it now" 30 min before reset
   and "conserve" with 4 h left. Route by `remaining` **and** `hours_to_reset`.
2. **Quota is perishable.** Unused percent expires at reset. Idling at 80% while a backlog
   exists is the failure this policy exists to fix.
3. **Utilization ≠ token burn.** Spending GPT quota on file ops, renames, scripts or formatting
   is waste, not utilization: Gemini handles all production and mechanical file authoring,
   while DeepSeek coordinates.
4. **Two gates are non-negotiable**: the independent review, and the visual gate when the
   artifact has a visual surface (only the multimodal model can see it). Everything else is
   negotiable.
5. **Re-read, never remember.** Percent is 1-pt coarse and invisible between calls.
6. **A review is a budgeted call.** Two review calls and 30 minutes per milestone by default.
   The third round needs `--why-unclosed`; exceeding the call budget needs a one-off
   `--budget-change` or `review_budget.py raise` (which bumps the facts pack). Minutes over the
   budget need a `note-minutes` row. The ledger is `_work/gates/events.jsonl`.
7. **Production is checked, not assumed.** At S/A, `review_budget.py deliver` requires one
   `role=produce` unit whose work package matches the reviewed plan, whose artifact matches the
   row's declared `output`, and whose adoption event is booked. B/C/R/U are exempt; `probe`
   never counts. A missing tier fails delivery (pass `--tier` explicitly rather than guess).

## Read (gate)

```bash
python scripts/quota.py                         # live app-server, log fallback
python scripts/quota.py --source log            # history only, no app-server
python scripts/quota.py --json                  # machine-readable
python scripts/quota.py --remaining 62 --minutes 210   # manual, no reading
python scripts/quota.py --note "before draft"   # append a row to _work/quota_ledger.md
```

- **Live first**: `codex app-server` + JSON-RPC `account/rateLimits/read` (~2.5 s) is the
  authoritative value. It sees consumption from every client, including calls that wrote no
  rollout, so it stays correct even when work runs elsewhere.
- **Log fallback** (`--source log`, or live unavailable): the newest `rate_limits` record in
  `%USERPROFILE%\.codex\sessions\**\rollout-*.jsonl`. It is valid **only while that record
  belongs to the current window**.
- **An expired sample is unknown, never 100%.** When the sample's `resets_at` is in the past,
  the script returns `remaining=null`, tier `U`, exit code `2`. Do not extrapolate a fresh
  window from an old sample: that is how an earlier version claimed 100% while the account
  was at 89% used.
- Sample older than 30 min inside the same window → `STALE`; the number is an upper bound on
  remaining, not a measurement.
- `limit_id: codex` only. ChatGPT-app message quota is a different counter; never mix them.
- **When to read**: on every user message (one live read at the top of the turn), before each
  new batch, and after any failure. A reading older than the turn it is used in is not a reading.
- **A batch = one `run_gpt.py` call.** The runner appends its own row to
  `_work/quota_ledger.md` (tier, 5 h left, weekly left, before→after, delta), so a manual
  `--note` is only for readings taken outside the runner.
- If live fails, fall back to the log, then to `U`. Never invent a number to keep the flow.
- `check_env.py` prints the same one-liner, so the environment gate already carries quota.

## Tiers

| Tier | 5 h remaining | DeepSeek lead | Gemini production | GPT supervisor/advisor | Calls |
|---|---|---|---|---|---|
| **S** surplus | ≥65% | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | plan-review, key code reviews, acceptance, optional extra adversarial pass | one per artifact |
| **A** normal | 50–65% | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | plan-review + every key gate, no speculative passes | one per artifact group |
| **B** conserve | 30–50% | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | gates only, batched | batch units and artifacts |
| **C** vision-only | 12–30% | plan, dispatch, delivery-check, gate & coordinate | sole production + tests + remediation | final visual review only (UI, charts, renders, screenshots) | batch all images into one call |
| **R** reserve | <12% | plan, dispatch, delivery-check, gate & coordinate | essential sole production | at most the single delivery visual gate | one call, then stop |

**U - unknown** is not a band: no usable reading exists (expired sample, app-server down,
never called). Plan as **R** and take a reading before any batch. A script that would
otherwise report "surplus" must report `U` instead; pretending is worse than not knowing.

## Effort stays put

`-m` and `model_reasoning_effort` are always passed explicitly (SKILL.md rule 4), but the level does
**not** move with the tier. It stays at the configured value (`~/.codex/config.toml`, currently
`medium`; the script prints it). Two reasons:

- Lowering effort degrades judgement exactly when the artifact matters most — the conserve tiers
  are where a bad review costs the most.
- Raising effort is a poor way to burn surplus: two normal passes over different scopes beat one
  `xhigh` pass, and a changed level makes reviews incomparable between rounds.

One exception, written in the ledger: tier **R** with a gate that cannot wait → drop **one** notch
for that call only, then restore. Any other change needs the user's explicit request.

The quota levers, in order of effect: **number of GPT supervision passes** → **number of
GPT calls** (batching) → **scope** (units/artifacts). Who produces is a fixed role decision
(DeepSeek pure execution supervisor/planner with `production_share: 0.0`, Gemini sole
producer with `production_share: 1.0`), not a GPT-quota lever. Effort is not a quota lever
either.

## Adjustments, applied in this order

1. **Burn window** — `hours_left ≤ 1` and `remaining ≥ 15` → tier **S**. The percent expires;
   spend it on the best queued item instead of losing it. Run the pending visual gate first,
   then the extra pass: never burn the reserve on text work while the gate is still owed.
2. **Pace** — with `hours_left ≥ 2`, `pace = remaining / hours_left` (pts/h):
   `pace ≥ 18` → promote one tier (too much slack per hour); `pace < 8` → demote one tier,
   never below **C** (demoting past vision-only would silently drop the gate).
3. **Weekly cap** — weekly remaining `< 25%` → at most **B**; `< 12%` → at most **C**.
   A fresh 5 h window never overrides a nearly-exhausted week.
4. **Floor** — `remaining ≤ 8%` → **R**, regardless of burn or pace.
5. **Hysteresis** — a tier change needs a fresh reading; a batch already in flight finishes.
   Do not oscillate around a boundary, and do not re-tier mid-call.

## Reserve

Keep **8–12%** for the end-of-delivery visual gate. Text and code review are deferrable until
after reset; the visual gate is not deferrable **if the artifact has a visual surface** (UI,
charts, rendered documents, screenshots). If visuals cannot be gated because quota ran out, say so in the delivery note —
do not ship as if it passed.

## What "more GPT work" means

Promote in this order when the tier allows; each item is worth more than the one below.
GPT is supervisor/strategic advisor; none of these items is production:

1. **Gates**: plan review, acceptance review, visual review. Always first.
2. **Key-node independent review**: architecture, security, critical modules, test coverage
   and acceptance evidence.
3. **Second, adversarial pass** on a different scope ("what would a reviewer attack"), not a
   repeat of pass 1.
4. **Cross-artifact consistency**: numbers re-derived, terminology, figure/table numbering,
   claims vs the facts pack.
5. **Advisory alternatives**: trade-offs and options for the human/DeepSeek; any adopted
   advisory material is `advisory-derived` and never counts as independent review.
6. **Production or mechanical work** (rename, reformat, bulk edit, code authoring): never
   for GPT. Gemini is the sole producer (and remediates its own work); DeepSeek is the pure
   execution supervisor and never produces or fills in. GPT production would cost more and
   destroy review independence.

Surplus rule: if tier is S or burn-window and the queue is empty, write "no valuable work
queued" in the ledger and leave the quota. Burning quota is not a goal; using it on the
backlog is.

## Cost model (calibrate, don't guess)

- Fixed per-call overhead is real: a trivial `exec "ok"` call observed ~1–3% of the 5 h pool
  (16 k tokens of system/repo context). At B/C, batch; at S, split for quality.
- Cached re-reads barely count; fresh input + output + reasoning do. Long sessions replaying
  a large context are cheaper than they look in raw token totals.
- Effort does multiply cost (`low`→`xhigh` is roughly 2–4×), which is exactly why it is left at
  one setting: it is a quality knob, not a budget knob.
- Images are priced per image: batch every visual unit into one call at C, and never send the
  same image twice.
- Keep `_work/quota_ledger.md` (the `--note` rows). Three logged batches give per-job prices,
  after which plan in percent ("one review ≈ 6 pt") instead of vibes.

## Window plan

| Phase | Elapsed | Work |
|---|---|---|
| Open | 0–40% | DeepSeek plans/dispatches; GPT plan-review; Gemini sole production (including integration and tests) |
| Middle | 40–75% | DeepSeek delivery-check; GPT key-node reviews; Gemini remediation and iteration; re-read quota each batch |
| Close | last 60–90 min | DeepSeek delivery-check; GPT final acceptance/visual gate; DeepSeek summarizes; then surplus burn on extra review if `remaining > 20` |
| Report | reset | used% at start/end, calls, waste verdict |

## Report and KPI

- **Utilization**: `used%` at reset. Target **70–90%** when a backlog existed; above 92% is
  reckless (no room for the gate), below 50% with a backlog is wasted capacity.
- Per message: the status line (`session.py status`) carries the current 5 h and weekly
  readings, so the number is auditable at any point, not reconstructed at the end.
- Final report line: `quota: 5h 20→78%, weekly 12→19%, tier S→B→C, 6 calls, 0 wasted`.
- Wasted windows and the reason (no backlog, user idle, proxy down) belong in the
  postmortem, not hidden.

## Worked examples

| Reading | Tier | What happens |
|---|---|---|
| 78% left, 4 h | S | DeepSeek plans/dispatches; GPT plan-review; Gemini sole production (code, tests, integration); DeepSeek delivery-check; GPT key reviews + one extra consistency pass; end ≤25% |
| 62% left, 3.5 h | A | DeepSeek plans/dispatches; GPT plan-review; Gemini sole production; DeepSeek delivery-check; GPT key reviews/acceptance; no speculative passes |
| 46% left, 2 h | B | Gemini sole production; DeepSeek dispatches/delivery-checks; one batched GPT review; 8 pt held for the visual gate |
| 28% left, 90 min | C | Gemini sole production continues; DeepSeek dispatches/delivery-checks; GPT final visual review only; text/code review deferred |
| 44% left, 40 min | S (burn) | Run the queued adversarial review now; it expires with the window |
| 14% left, 3 h | C | GPT visual review only; production can continue; schedule text/code gates after reset at the printed time |
| 62% left but weekly 20% | B (weekly) | Weekly cap wins; batch GPT reviews, no extra passes |

> **v3.4.2 identity:** DeepSeek is the pure execution supervisor (`production_share: 0.0`; plans, dispatches, runs lightweight `delivery-check`, and gates/coordinates, never produces or remediates); Gemini is the sole producer (`production_share: 1.0`) plus technical research and solution design engineer (and remediates its own work); GPT is independent supervisor plus strategic advisor and does not plan, produce or remediate by default; the human retains major decisions and final approval. The Codex quota governs GPT supervision calls, not Gemini sole production (DeepSeek has no production quota). Protected families openai/deepseek/google have no HTTP second path (the legacy `allowProtectedFamily` flag unlocks nothing).
