# 38 条规则迁移矩阵（v2.4.0 → v3.0.0 DSH 插件）

规则 1–38 是 v2.4.0 的原文基线（`assets/rule-baseline.v24.sha256` 绑定）；39–40 是本次新增。
"机制"指插件实现方式：P=提示契约，N=原生守卫/路由/状态，E=保留的 Python 引擎，U=UI。

> v3.4.0 → v3.4.2 role & contract update: v3.4.0 initially amended rules 1, 9, 11, 17, 20, 21, 22 and 25,
> and **v3.4.2** further amended rules **1, 9, 11, 17, 21 and 25** (anchored to the `v3.4.1` parent baseline
> `assets/rule-parent-v341.json` / `assets/rule-baseline.v341.sha256` and governed by
> `assets/rule-amendments.v342.json` / `assets/rule-amendment-approval.v342.md`) to enforce the strict
> pure-supervisor three-role boundary:
> - **DeepSeek** (`dsh:*`): pure execution supervisor (`production_share: 0.0`); plans, dispatches, maintains the board, and runs lightweight `delivery-check`, never produces or remediates, and never takes over Gemini's work even when Gemini is unavailable.
> - **Gemini** (`gemini:*`): sole production engineer and technical research/solution design engineer (`production_share: 1.0`); owns all design, docs, code, tests, release/integration, and producer-owned remediation.
> - **GPT** (`codex:*`): independent supervisor and strategic advisor (`plan-review`, `review`, strategic risk advice); never plans, produces, or remediates.
> - **Human**: retains L1/L2 major decisions, constraint/budget/scope approvals, release/push/activation, and final acceptance.
>
> This matrix records the v2.4.0 → v3.0.0 mapping and its titles are historical; the current rule text is
> `SKILL.md`, `lib/rules.md`, and `lib/rule-manifest.json`.

| # | 规则（简称） | v2.4.0 入口 | v3 机制 | 测试 | 状态 |
|---|---|---|---|---|---|
| 1 | One lead | `SKILL 规则 1` | P | tests/smoke.test.mjs (contract) | full |
| 2 | Production ≠ review. | `SKILL 规则 2` | P/E | selftest plan_gate | full |
| 3 | No envelope, no review. | `build_envelope.py` | E | selftest envelope | full |
| 4 | Reviewer writes nothing. | `run_gpt.py` | E | selftest run_gpt | full |
| 5 | Schema verdict before adoption. | `validate_result.py` | E | selftest validate_result | full |
| 6 | Model = slug + reasoning. | `run_gpt.py` | E | selftest runner | full |
| 7 | Three paths differ: | `build_envelope.py` | E | selftest envelope | full |
| 8 | Version is hash + mtime. | `build_envelope.py` | E | plan_gate check | full |
| 9 | Persist every call. | `run_gpt.py` | E | selftest runner | full |
| 10 | Pin the contract and the root. | `session.py` | E/N | tests/state.test.mjs | full |
| 11 | Quota before routing. | `quota.py` | E/P | selftest quota | full |
| 12 | Network before waiting. | `check_env.py` | E | selftest check_env | full |
| 13 | Resolve executables at runtime; | `check_env.py` | N | tests/smoke (optional core) | full |
| 14 | Stay in force. | `SKILL 状态行` | N/P | tests/smoke guard | full |
| 15 | Stop lines: | `review_budget.py` | E | selftest review_budget | full |
| 16 | Delete temp files | `references/failure-and-artifacts.md` | P | check_docs | full |
| 17 | Two protected call paths, one semantic role each. | `run_gpt.py` | E/P | selftest runner | full |
| 18 | Credentials never leave the store. | `models.py` | E | selftest credentials | full |
| 19 | Pin and independence are exact. | `plan_gate.py` | E | selftest plan_gate | full |
| 20 | Team changes need a yes. | `models.py team` | E/P | selftest team | full |
| 21 | Planning ≠ dispatching. | `references/model-access.md` | P/E | selftest plan | full |
| 22 | Plan first, and gate it. | `plan_gate.py` | E | selftest plan_gate | full |
| 23 | Review budget is a budget, not a habit. | `review_budget.py` | E | selftest review_budget | full |
| 24 | A reviewer must see behaviour. | `test_evidence.py` | E | selftest evidence | full |
| 25 | GPT produces at S/A. | `review_budget.py deliver` | E | selftest deliver | full |
| 26 | Facts are versioned. | `facts_pack.py` | E | selftest facts | full |
| 27 | Stable drives candidate. | `iteration.py` | E/N | selftest iteration | full（仓库侧稳定版驱动；插件侧见 39/30） |
| 28 | Two identities, two roots. | `session.py + iteration.py` | E | selftest iteration | full |
| 29 | Freeze the executor. | `iteration.py guard` | E | selftest iteration | full |
| 30 | Promotion is a gate, not a version edit. | `iteration.py promote` | E/N | selftest iteration | partial（插件侧是验证后激活门；最终晋升仍需用户 approve/promote） |
| 31 | The human owns the ends; the agent owns the means. | `authority.py mandate` | E/P | selftest governance | full |
| 32 | Evaluate; never defer and never flatter. | `authority.py intake` | E | selftest governance | full |
| 33 | Three levels, one default. | `authority.py classify` | E | selftest governance | full |
| 34 | Controlled operations pass `authority.py guard`. | `authority.py guard` | E/N | tests/smoke guard + selftest governance | full |
| 35 | Grants are scoped and inherited by intersection. | `authority.py grant` | E | selftest governance | full |
| 36 | Ask once, batch, and keep moving. | `authority.py request` | E | selftest governance | full |
| 37 | Failure stops; it never degrades. | `authority.py mode/check` | N/E | tests/state.test.mjs + selftest governance | full |
| 38 | State the enforcement boundary. | `references/governance.md + SKILL §Scope` | P/U | docs/architecture.md + tests/bundle | partial（仅受控路径；宿主/第三方在范围外） |
| 39 | Lock the version; activate only after the user verifies. | `新增（mandate HC-8）` | N | tests/state.test.mjs + tests/engine.test.mjs | partial（验证后激活、摘要变更与引擎快照拒绝已测；真实宿主改写包文件的竞态仍无宿主级测试） |
| 40 | Load the rules before any controlled action. | `新增（mandate HC-9）` | N | tests/tools.test.mjs + tests/smoke.test.mjs | full（宿主注册 + 无效契约/无会话/待验证/未确认的单元与 mock 流程已测；live model turn 未跑） |

## 说明

- 规则 1–38 的原文与 `SKILL.md` 逐条一致，`scripts/check_rules.py` 与 `lib/contract.js` 在构建/启动时校验；缺一条或未经批准改动基线即失败（I0）。
- 规则 38 的边界不变：宿主工具、直接 shell/网络、非合作第三方插件与模型推理不在强制范围。
- 规则 39/40 的“同 Profile 双版本并行”不在声明内：39 是独立验证 Profile + 验证后激活；40 是宿主注入 + 会话确认 + 拒绝守卫。
- 331 项 Python 离线自测保持通过；新增 Node 测试与 v3.4.2 专项测试覆盖 state/logs/extensions/guard/bundle/recovery/规则一致性。

## v3.4.2 角色迁移与兼容说明

- **角色边界迁移（R4）**：彻底移除 v3.4.0/v3.4.1 中 DeepSeek 次要生产（`secondary_role: specialist_development_and_integration_engineer`、`production_share: 0.30`）与 `dsh` 回退生产通道。`PRODUCTION_OWNERS`、`ROLE_LANES["produce"]` 与 `ROLE_LANES["vision"]` 均收紧为 `("gemini",)`；`work`/`integrate`/整改节点强绑定 `gemini`，当 Gemini 不可用、配额耗尽或冷却时保持原责任人并标记 `blocked` 上报用户，绝不静默改派或回退给 `dsh` 或 `codex`。
- **旧配置与路由兼容**：`scripts/model_route.py`、`scripts/model_config.py` 与 `scripts/models.py` 对旧配置（如 `roles.produce.model: dsh:auto`）、显式 `--pin`/`--model`、`--chain` 或 fallback 链中指向 `dsh` 的 `produce`/`vision` 请求一律硬拒绝（`policy_denied` / exit 2）；`FALLBACK_REASONS`（`unavailable`、`quota_exhausted`、`repeated_failure`）仅作审计与错误分类保留，不可用于将生产或整改转移给 DeepSeek/GPT。
- **旧 Board 与 `delivery-check` 兼容（V342-07 & V342-D03）**：针对历史遗留的无 `delivery_check` 字段 `_work/orchestration/<task_id>.json`：仅当 `producer.status == "done"` 或 `review.status in {"running", "done"}`（`review.attempt == producer.attempt`）且存在 v3.4.2 切换时间戳之前的有效 GPT 调用记录与收据/事件依据时，才允许 `legacy_exempt`；一旦产物/证据哈希变更、进入 `rework` 或 `attempt` 递增，`legacy_exempt` 立即失效。尚未启动 GPT 评审且缺少切换前依据的 `review` 节点在 `snapshot()` 中标记 `ready: false`（`blocked_reason: "delivery_check_required"`），尝试启动评审以 exit 4 拒绝，需先由 DeepSeek 补做 `delivery-check`。
- **规则基线链与双端校验兼容**：保留规则 1–38 的 v2.4.0 历史锚点（`assets/rule-baseline.v24.sha256`）与规则 39–40 不可篡改校验；v3.4.2 在受信任父基线 `v3.4.1`（`assets/rule-parent-v341.json`、`assets/rule-baseline.v341.sha256`）之上仅允许修订 `[1, 9, 11, 17, 21, 25]`（`assets/rule-amendments.v342.json`、`assets/rule-amendment-approval.v342.md`），由 `scripts/check_rules.py` 与 `lib/contract.js` 双端执行同强度硬校验。
- **执行边界（规则 38）**：受控脚本路径与插件工具（`role_policy.py`、`orchestration.py`、`model_route.py`、`recovery.py`、`check_rules.py`、`lib/workflow.js`、`lib/tools.js`）执行硬门禁；DSH 宿主自带文件编辑/Shell 工具与非合作第三方插件仍在规则 38 范围之外，依赖节点归属审计、git commit 归属核查、GPT 独立评审与人类治理监督。
