# Changelog

## 3.4.2 — 2026-12-29

- **DeepSeek pure execution supervisor boundary (R4)**: DeepSeek (V4.1 Flash / Thinking) is restricted to pure execution supervision (requirement breakdown and scheduling plans, board maintenance, task dispatch and handoff, lightweight `delivery-check`, progress tracking, and delivery summaries). It is prohibited from production (requirement analysis, proposals/designs, code, tests, documentation, releases/integrations) and from taking over when Gemini is unavailable. Gemini (4 Hydrogen Medium) is the sole producer; GPT (6.2 Sol, 6.3 Astra for complex tasks) is the independent supervisor and strategic advisor. Rules 1, 9, 11, 17, 21, and 25 are amended with approval and locked in both `scripts/check_rules.py` and `lib/contract.js` against `assets/rule-parent-v341.json`.
- **Lightweight `delivery-check` gate (R1)**: DeepSeek's initial check is downgraded to 4 lightweight delivery checks (`task_completed`, `artifacts_complete`, `basic_requirements_covered`, `verification_evidence_submitted`) with server-derived `verdict` and two-phase `delivery-check-confirm` / `delivery-check-abort` over a controlled proof channel. Passed tasks proceed immediately to independent GPT review, GPT findings return directly to Gemini for self-remediation, and no second same-depth check runs after GPT passes.
- **Gemini background non-interactive execution (R2)**: `scripts/antigravity_local.py` (`ensure_background_runtime` / `--status`) and `scripts/run_gemini.py` support background connection/startup, task submission, status polling, and exact-model/persistent-grant/tool-capability verification without a foreground window, terminal occupancy, or manual input; `reuse_supported:false` continues to be recorded honestly.
- **Multi-model interruption & one-command `recover` (R3)**: Added `scripts/recovery.py` and the `workflow` `op: "recover"` bridge (`lib/workflow.js` / `lib/tools.js`) to resume interrupted multi-model workflows with a single command — inspecting model status/progress/artifacts, waiting on in-flight tasks, skipping completed tasks, resuming original sessions first, migrating context and restarting under the original owner when unrecoverable, verifying dirty workspace ownership, and advancing newly unblocked dependencies without cross-owner takeover.
- **Supervisor binding, evidence & verification**: Enforced supervisor session binding and updated `assets/coordination-schema.json`; added current-iteration/supersession evidence selection and frozen WP0 delivery gate in `scripts/review_budget.py`; migrated board, eligibility, tools, workflow, and client-workflow tests and added `tests/v342_recovery.test.mjs`.

## 3.4.1 — 2026-12-27

- Producer-owned role and remediation hotpatch: DeepSeek (V4.1 Flash) = execution supervisor + specialist development/integration engineer; Gemini (4 Hydrogen) = primary production engineer + technical research/solution design engineer; GPT (6.2 Sol) = independent supervisor + strategic advisor. Gemini researches/writes the design, implements, and revises its own designs/documents/code after GPT review; DeepSeek relays/schedules/tracks without taking over; GPT never remediates.
- Board and tool hardening: `scripts/role_policy.py` fixes the role table and exact fallback reasons `unavailable`, `quota_exhausted`, `repeated_failure`; `orchestration.py` adds the `gemini` lane, `--fallback-reason`, rework/attempt ownership validation and `fallback_history` audit; `lib/workflow.js`/`lib/tools.js` pass the reason through. GPT is rejected as a production/remediation owner under every reason; existing family/plan/authority/budget gates are unchanged.
- Independent per-model context and persistent sessions: `scripts/agent_sessions.py` maintains `_work/agents/<model>/{workspace.json,session.json,context.md}` without copying code. GPT reuses same-workspace/exact-model threads via `codex -a never exec ... resume <id>` and supports only `--new-session-reason initial|model_switch|context_full|session_error|task_isolation`; probes are ephemeral and never read/write persistent state. Gemini persists conversation metadata and injects a bounded context capsule, records `reuse_supported:false`, and never spoofs sidecars or edits app data because the public Antigravity 2.43.1 Connect API has no continuation RPC.
- Exact-model traceability: pre-call model/effort validation; post-call GPT actual model comes only from the current call's newly appended, uniquely bound rollout `turn_context.model` (no history/fallback fields); Gemini requires every nonce-bound `PLANNER_RESPONSE.model` in the current turn to exist and equal the resolved model. Missing, ambiguous, conflicting or mismatched records fail closed with no ok evidence; requested/resolved/actual model, session id, task owner and permissions are recorded.
- Workspace-scoped persistent grants and platform limits: GPT `-a never` only removes repeated approval prompts inside the sandbox, reviews stay read-only, produce stays workspace-write + authority guard; Antigravity app permissions remain app-owned. `antigravity_local.find_project_id` now decodes URL-encoded `file:///d%3A/...` project URIs.
- `schema_for_codex.py` now excludes runner-only `_final_message`/`_runner_meta` from the strict model-output schema and rejects object schemas without `properties`; local `validate_result.py` validation is unchanged. Added `scripts/selftest_hotpatch.py` (59 checks, including unique-turn binding, thread-lock and resumed-thread identity/cleanup remediation V35-01/V35-02), passed WP0 design review (Gemini authored/revised, GPT reviewed) and full test evidence. Candidate-only delivery in `iteration/v3.4.1`; no push, release, promotion or activation.

## 3.4.0 — 2026-12-27

- Added the protected local Gemini production lane through the Antigravity desktop app (`scripts/run_gemini.py` + `scripts/antigravity_local.py`), with runtime hub/process/port/version validation, persistent records/bindings and fail-closed errors. No HTTP second path for protected families.
- Aligned the identity to the user's detailed role document: DeepSeek is execution supervisor/planner plus secondary production engineer (specialist development and integration, initial production suggestion 30%); Gemini is primary production plus test/debug engineer (Gemini 4 Hydrogen Medium → Carbon, initial suggestion 70%); GPT is independent supervisor plus strategic advisor (GPT-6.2 Sol Medium → GPT-6.3 Astra), does not plan or produce by default, and is used at key nodes; the human project owner retains major decisions and final approval. GPT-5.6 is no longer used; default is `gpt-6.2-sol`.
- Corrected the earlier draft: DeepSeek formulates the technical plan and dispatches; GPT independently reviews the plan. `plan` is fixed to `dsh:*`; `review`/`plan-review` are fixed to `codex:*`; `plan-review` still excludes the actual planner family. Gemini is not the plan reviewer. Config/use/pin attempts outside these lanes are `policy_denied`.
- Amended rules 1, 9, 11, 17, 20, 21, 22 and 25 under a trusted parent snapshot + approval hash + new baseline (`check_rules.py` and `lib/contract.js` enforce the same anchors).
- Review results use a single atomic commit (`result.json` with embedded `_final_message`); `payload.json` is a derived view. S/A delivery verifies runner bindings and independent GPT review chains.
- Gemini startup preflight (`antigravity_local.startup_check`, invoked by `run_gemini.py` and `antigravity_local.py --bootstrap`) rejects CN-classified proxy egress, fresh Antigravity `Detected location: CN` / `User location is not supported` logs and unverifiable egress. This excludes the issue solved in session-8c514429 (JP exit IP classified CN; US Los Angeles node worked).
- Verification: 376 model/role cases in `selftest_models.py`, 64 Gemini/role cases in `selftest_gemini.py`, 112 Node tests, `check_docs`, `check_rules`, `verify.mjs` and a live Antigravity bootstrap probe passed.


## 3.3.0 - 2026-11-18

Agensi listing: a portable protocol layer, synced on minor and major versions only.

- **可移植协议层**：新增 `agensi/skill/`（`SKILL.md` + `references/envelopes.md` +
  `references/checklists.md`），面向任意 Agent 的 12 条契约、信封与结果 schema、评审/交付/故障清单；
  不引用本仓库脚本，可在 Claude Code、Cursor、Codex、DSH 等任意 Agent 内直接使用。
- **推平台**：新增 `scripts/agensi_publish.py`——OAuth 2.1 + PKCE（动态客户端注册，无 API Key）、
  极简 MCP Streamable HTTP 客户端、`submit_skill` / `update_skill` / `my_skills`、离线 `check`
  与手工上传用的 zip 导出。
- **版本策略**：`3.2.0 → 3.3.0` 同步，`3.3.0 → 3.3.1` 不同步；`--force` 单次覆盖，低版本拒绝；
  发布状态写入 `agensi/publish-state.json`（随仓库），令牌只进 `_work/agensi/token.json`。
- **发布门**：`sync` 默认只打印计划，`--yes` 才真正提交；首次提交先出草稿预览再确认，
  之后带 `CHANGELOG.md` 对应版本段落调用 `update_skill`。
- **工作流默认开启（加严）**：删除"单模型一次性可跳过"的旧豁免；开关 ON 时所有任务都要有 pin、
  看板、独立评审与交付记录，例外只能由用户声明并经 `authority.py decide` 记录。
- **publish 进入 L1**：`authority.py` 新增 `publish` 受控操作；`agensi_publish.py` 在 `--yes` 前先跑
  `session.py check --strict`（pin 必须等于当前版本）再跑 `authority.guard("publish")`，任一不过即退出 4，
  联网前停止。3.3.0 那次"pin 停在 3.0.5 却已发布"的路径由此关闭。
- **独立评审后的加固**（codex/gpt-5.6-sol 对 3.3.0 diff 的评审）：门改为彻底 fail-closed——
  `governance disabled` 不再视为许可，要求 `level=L1` 且带 `decision_id`；pin 的版本必须等于本次发布版本
  （堵掉 `--version` 绕过）；`publish` 加入 `WRITABLE_OPS`，pause/HALT 时同样拒发；包内符号链接直接拒绝；
  发布加 `.sync.lock` 与 `pending-<version>.json` 标记，避免并发或"服务端已成功、本地丢结果"后重复提交；
  token 以 0600 原子写入；`publish-state.json` 非对象时报错而不是抛栈；401 只在初始化阶段刷新重试一次，
  更新调用绝不自动重试；`--preview` 必须带 `--yes`，且只对首次提交有效。
- **信封绑定修正**：已晋升的迭代不再把旧 candidate commit 当作 `target_commit`，否则每次评审都会在
  "证据 commit 与信封 target 不一致"上被判无效（57dc3dd vs fcc4a35）。
- **第二轮评审后的加固**（AGENSI-001～008）：批准改成绑定 zip 的字节——`decide --artifact <zip>`，
  guard 返回该 hash，发布时用**同一个包对象**重新打包并比对（zip 固定时间戳，确定性构建）；
  guard 读取决策里实际存储的 `artifact_sha256`（此前读错字段，导致合法批准永远不可用）；
  打印与文档里的批准命令同时带 `--approval-ref` 与 `--artifact`；`--preview` 不再写待定标记，
  并把 `draft_id` 存盘供下一次确认同一草稿；锁提前到读取状态之前并在锁内重算决策；
  `--resolve-pending` 先查远端对账，未落地还要 `--reissue` 才重发；endpoint 强制 HTTPS
  （仅 loopback 允许 HTTP）；`agensi/skill` 本身是符号链接也拒绝。
  AGENSI-009（中文速览乱码）经源码核对不成立：文件是合法 UTF-8，评审侧按控制台编码读取导致误判，记录为驳回。
- **第三轮评审后的加固**（AGENSI-010～012）：endpoint 只允许 `https://mcp.agensi.io`（loopback 测试需
  显式 `AGENSI_ALLOW_LOOPBACK=1`），不再接受任意 HTTPS 主机；Windows 下 token 用 `icacls` 去掉继承
  并只授权当前用户/SYSTEM/Administrators，校验失败即拒绝保留（此前 `chmod` 在 Windows 上不生效）；
  锁内重算后补上 `refuse` 分支，避免并发降级；AGENSI-013（成功路径的 MCP 假服务器测试）记为待办、
  不属于阻塞项。
- **评审结论：fail（发布器，不影响已上线内容）**。第 4/5 轮评审确认 001～012 已关闭，但新增
  AGENSI-014（无 host secret 时 L1 批准只是自报凭据，属规则 38 的边界，需人类决定）、
  AGENSI-015（批准只绑 zip，不覆盖 listing 字段/价格/changelog/draft_id）、AGENSI-016（版本只比对本地状态）、
  AGENSI-017（重定向可能带 token）、AGENSI-018（成功路径缺集成测试）。看板 `V33-AGENSI` 记录为
  review fail、`can_deliver=false`；清单见 `docs/agensi.md#已知限制（阻塞下一次发布）`。
  3.3.0 listing 本身已上线：<https://www.agensi.io/skills/multi-model-coordination>。

## 3.2.0 - 2026-11-17

Workflow panel: every board at once, a typed model picker, and rule-disabled options.

- **同页多任务**：新增 `GET /_multimodel/workflow/boards`（纯 JSON 索引，按活跃度排序）与
  `GET /_multimodel/workflow/events?tasks=all`（单条 SSE 连接，增量帧 `{boards, tasks}`，
  `revision` 未变不跑 Python）。面板改为卡片网格，多条任务同页并列、各自实时。
- **可见性**：快照新增 `activity`（`current` / `blocked` / `last_event` / `stale_seconds`），
  卡片显示“谁在做、卡在哪、多久没动”和最近事件时间线。
- **模型选择**：`GET /_multimodel/models` 增加 `groups` / `favorites` / `recent`；面板改为可直接
  打字的 combobox（模糊过滤、键盘、常用置顶），`pin` 成功写入 `recent`。
- **规则闸门**：新增 `scripts/families.py`（项目 `overrides.<model>.family` > 随包
  `assets/families.json` > unknown）与 `scripts/eligibility.py`；新增
  `GET /_multimodel/workflow/options?task=&node=`，逐条返回 `eligible/code/rule/reason`。
  违规项在 UI 中禁用并写明理由（如“与产出方同族（deepseek）——规则 19”），`pin`/`assign`
  在 Node 侧同判并返回 **422 `rule_violation`**，不依赖 UI。
- **项目根**：板根优先取宿主 `workspaceRegistry` 中的工作区，取不到退回进程 cwd（旧行为）。
  `workflow`/`boards`/`tasks`/`options`/`events`/`models` 均接受 `?project=`。
- **一键审核**：待验证卡片改为「✓ 通过并启用 / ✗ 不通过」。通过 = 跑完整检查并启用，状态写入
  `verification:{decision:"pass", by, note, version, digest, at}`；不通过 = 记录原因、保持未验证、
  关闭受限模式，并写一条 I1 `verify.rejected` 日志（通过写 I2 `verify.approved`）。`/status`
  返回 `verification`，面板显示上次审核结论与原因。

## 3.1.0 - 2026-11-17

Collaboration workflow: an executable board, a live graph, and per-node model switching.

- `scripts/orchestration.py` is the deterministic board: schema 1 in
  `_work/orchestration/<task>.json`, revision CAS under a per-board cross-process lock, transitions
  T1–T11 (including `fail` for T4), and invariants I1–I8. A producer never reaches `done` on its
  own result — it reaches `review`, and only an independent review with `verdict pass` **at the
  current attempt** completes it (I6). A failed review returns the producer to `rework`, clears the
  stale result and verdict, increments the attempt, and re-enters the review
  (T10 → T5 → T3 → T7 → T8 → T9).
- Manual model assignment outranks automation: `pin` sets `source:"manual"`, `assign` refuses to
  overwrite it (I4), assignment is locked once a node leaves `pending`/`ready`/`rework`, and a
  result must carry the child model that was actually assigned (I8).
- Delivery is a gate, not a formality: the task must be in `reviewing`, every node `done`, no node
  in `review`/`rework`/`failed`, no `high`/`medium` finding open, each producer covered by its own
  passing review at the current attempt, and the receipt hash chain must verify. Empty boards and
  boards without a review node are refused at `plan` time, so a vacuous delivery is impossible.
- Receipts are per task (`<project-key>/<task>.jsonl`); every mutation first verifies that the
  current tip matches the bytes it is about to change, so an out-of-band edit cannot be re-blessed
  by a later legitimate operation, and one board's mutation cannot stale another board's chain.
- `lib/workflow.js` bridges the board: fixed argv into the Python CLI, a per-task receipt stream in
  `$DSH_HOME/coordination/orchestration/<project-key>/`, SSE snapshots (`{ok, task, chain}`) with a
  1 s tick fallback (`fs.watch` creation is contained, re-armed on `rename`, `unref`'d and disposed
  with the lifecycle), the live `ctx.llm` model catalog, one result-admission policy shared by the
  tool and the HTTP route (`subagent.listChildren` must confirm the child **and** its model), and
  `headCommit()` for UI-driven delivery.
- `/_multimodel/workflow`, `/workflow/events`, `/models`, `/workflow/pin` and `/workflow/node` sit
  behind the existing origin + CSRF checks; the `coordination` tool gains `action:"workflow"` with
  nine ops. When the `llm` or `subagent` service is absent the bridge says so and degrades — it
  never invents a model table or claims unverified dispatch.
- The right sidebar gains a `工作流` / `控制台` segmented view: an SVG DAG (dependency solid, review
  dotted, rework red), status colours, attempt badges, a node detail card with a model selector and
  `指定模型`, and a `交付` button gated by the server's `can_deliver`. Live via EventSource, falling
  back to a 5 s poll and a `轮询` pill after two stream errors.
- `docs/workflow.md` documents the model, transitions, invariants, routes and the residual risk
  that a local administrator can rewrite the board and the receipts.
- 78 Node tests (47 existing + 22 bridge + 9 client layout) and 373 Python cases pass; `verify.mjs`,
  `check_docs.py` and `check_rules.py` pass.

## 3.0.4 - 2026-11-16

Right-sidebar panel scrolling and busy feedback.

- The panel root now uses `height: 100%`, `box-sizing: border-box` and `overflow: auto`; the
  right-sidebar tab scrolls vertically and horizontally instead of clipping the bottom content
  and the action column.
- Live CDP measurement: clientHeight 390 / scrollHeight 1081, overflow auto, no horizontal
  overflow at the normal pane width.
- A global busy banner now shows a native indeterminate `<progress>` plus the current action
  label; “验证并启用” changes to “处理中…” and stays visible for at least 600 ms, then the
  verification result card and eight checks render. The same feedback covers toggle, install
  and activate.
- The optional-extension confirmation dialog now shows its own progress bar and “正在安装扩展…”
  label while the dialog stays open with controls disabled; completion closes the dialog and
  shows a green “已安装（仍为禁用）” notice, failure shows a red per-extension reason.
- Extension selection is derived only from `optional` + `not_installed` + installable rows; an
  `installed_disabled`/`enabled` row cannot be checked, its stale selection is dropped, and the
  install count cannot include it. The duplicate “诊断” verify/enable buttons were removed; that
  card is now a read-only “运行状态” summary.
- An enabled extension now has a “停用” action with confirmation. Deactivation calls
  `setBundleEnabled(id, false)`, logs `extension.deactivated` at I2, keeps the files and
  Profile entry, returns to `installed_disabled`, and is idempotent.
- On a desktop process without HMR the host returns `restart-required` after writing the
  profile; activation/deactivation now treat a changed profile as success and tell the user to
  restart, instead of reporting a false failure. A full app restart is required for the running
  process to drop the extension.
- The HTTP deactivation route goes through the extension facade's `deactivate` method; the
  smoke test asserts the route exists and does not return “deactivate is not a function”.
- 47 Node tests and 331 Python cases pass.

## 3.0.3 - 2026-11-11

Right-sidebar guide entry.

- The right-sidebar tab definition now carries a `guide` array. `sidebarRightTabs` uses it to
  render the "开始" card; the earlier custom `sidebar.right.tab.guide.entry` was not dispatched
  by the owner and therefore never appeared.
- The card opens the `multimodel-coordination` tab (switch, contract, optional extensions,
  logs). 45 Node tests and 331 Python cases pass.

## 3.0.2 - 2026-11-10

Client settings section dependency fix.

- The client module now declares `exports.inject = ["slots"]`, so Cordis waits for the slot
  service before `apply`. Without it, v3.0.0 failed the client entry and v3.0.1's containment
  catch hid the failure, leaving the app bootable but without a "多模型协作" entry.
- The entry moved from Settings to the right sidebar: a `sidebar.right.tab.guide.entry` card
  and a registered right-sidebar tab open the panel with the switch, contract, optional
  extensions and logs.
- Optional extension installation now times out (default 120 s), cancels the host install when
  possible, and reports the reason in the UI instead of hanging forever on an unreachable source.
- The client test asserts the `slots` dependency and both slot registrations; 45 Node tests and
  331 Python cases pass.

## 3.0.1 - 2026-11-10

Desktop boot hotfix.

- The client settings section now uses a string label and the package id, and both the
  slot injection and registration are contained; a client slot failure can no longer fail
  the renderer entry or prevent DSH from starting.
- The host guards direct and late `webServer` route registration; a route failure is logged
  as I0 `plugin.routes_failed` while the plugin stays loaded, instead of failing the host
  entry. The OFF allowlist already admits `plugin.*`.
- New client and host boot tests cover throwing `inject`/`register` and post-settlement
  late callbacks; 42 Node tests and 331 Python cases pass.

## 3.0.0 — 2026-11-09

DSH-native bundle on top of the v2.4.0 engine.

- Standard bundle: `package.json` (`dsh.bundle`, `dsh.client`), `cordis.patch.yml`, host and client
  entries; `engines.dsh` is exactly `0.2.1-rc.3`.
- One global switch, default **OFF**; ON injects a 40-rule contract and registers one
  `coordination` tool. The monotonic guard denies every other tool until the session calls
  `coordination({action:"contract"})`; an invalid contract keeps a deny guard and logs I0.
- Version lock: running version **and** package digest must match the user-verified values;
  otherwise the plugin starts `pending_verification` (no contract, no tool, switch disabled).
  First install is pending too. A new version is staged in a separate verification profile.
- Optional extensions are declaration-driven; install is confirmed and **disabled**, activation
  needs a reported version/source plus a declared probe. `dsh-our-free-model` is optional and is
  neither bundled nor installed by default.
- Local-only logs: daily `runtime_error_*.jsonl` / `optimization_*.jsonl`, I0–I3, dedupe/index,
  redaction, rotation/retention, fallback; OFF collects only minimal lifecycle faults. No
  automatic repair, config write, upload or git inclusion.
- Python core retained through `ctx.subprocess`; `core_unavailable` is I0 and fail-closed.
- 331 Python offline cases still pass; 37 new Node tests cover state, logs, extensions, guard,
  bundle metadata and 40-rule parity.
- Supported platform: **DSH 0.2.1-rc.3 Web profile, Windows 11 x64**. Desktop is unverified.
