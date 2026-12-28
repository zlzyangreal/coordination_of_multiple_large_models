# 多模型协调插件 v3.4.2 热补丁需求分析与技术设计文档

> **Work Package**: WP0（需求分析、技术研究与候选方案设计）  
> **Target Workspace**: `D:\deepseek_workspace\coordination_of_multiple_large_models-candidate-v342`（分支 `iteration/v3.4.2`，基线 tag `v3.4.1` @ `bbd36660287a`）  
> **Author Role**: Gemini（唯一生产者，负责全部需求分析、方案设计、代码/测试/文档/集成与自身整改）  
> **Baseline Facts**: `_work/facts_pack.md`（v27）  
> **Governance Approvals**: `_work/governance/approvals/v342-user-request.md`、`_work/governance/approvals/v342-role-supervisor-request.md`、`mandate v14`

---

## 1. 背景与需求映射

### 1.1 用户需求与设计映射总览

基于 2026-12-28 用户原始热补丁指令（`v342-user-request.md`）及补充角色硬约束（`v342-role-supervisor-request.md`），v3.4.2 热补丁共包含四项核心需求（三项功能需求 + 一项角色边界硬约束），逐项映射如下：

| 需求编号 | 用户需求主题 | 核心目标 | 对应设计模块 / 门禁 | 对应测试验证 |
|---|---|---|---|---|
| **R1** | 精简 DeepSeek 初审流程 | DeepSeek 初审降级为轻量交付检查（完成状态、交付物完整性、基本需求覆盖、验证证据已提交）；通过后立即交 GPT 独立评审；GPT 意见直接回原生产者整改；GPT 复审通过后 DeepSeek 不再做同深度审核 | `scripts/orchestration.py`（`delivery-check` 操作与 `review` 启动前置门禁）、`scripts/role_policy.py`、`lib/tools.js`、`lib/workflow.js` | 轻量检查正反例、防伪造/防充当 review、旧通过失效、旧 board 迁移、GPT 通过后无二次同深度审核 |
| **R2** | 优化 Gemini 后台非交互执行 | 基于公开/受支持接口自动后台启动或连接、提交任务、传递指令、取回结果、状态查询与上下文恢复/迁移；不弹出前台窗口、不占终端、不要求人工输入；保留持续授权、精确模型、上下文与完整工具/代码能力；诚实报告限制 | `scripts/antigravity_local.py`（`ensure_background_runtime` / `--status` / 非 `--no-sandbox` 隐式窗口启动）、`scripts/run_gemini.py`、`scripts/agent_sessions.py` | 公开接口 vs 内置分支 vs 环境验证分层校验、后台无人工受控真实任务验收、工具/代码/精确模型/持续授权验证、`reuse_supported:false` 诚实记录与失败闭合 |
| **R3** | 多模型中断与一次“继续”恢复 | 用户向 DeepSeek 发一次“继续”即恢复整个多模型协作流：检查各模型状态/进度/成果，等待运行中任务、跳过已完成任务、优先恢复原会话、不可恢复时迁移上下文/进度/成果并由原 owner 重启；覆盖提交前/中/后崩溃窗口；核对部分未提交改动与依赖；不接管他人工作 | 新增 `scripts/recovery.py`、`scripts/orchestration.py`（`recover` 与依赖推进）、`scripts/run_gemini.py` / `scripts/run_gpt.py`（派发意图落盘、脏工作区归属核对）、`lib/tools.js` / `lib/workflow.js`（公开 `recover` 入口） | 5 类崩溃窗口注入、并发/重复“继续”幂等性、部分产物脏工作区续做与未知改动阻断、一次“继续”端到端恢复并推进新解锁任务 |
| **R4** | DeepSeek 纯执行主管角色边界（2026-12-28 硬约束） | DeepSeek 仅为纯执行主管（治理、调度、看板、对接、转交评审、跟踪、汇报），不生产需求分析/方案/设计资料/代码/测试/文档/版本/集成，不接管 Gemini 工作，Gemini 不可用时不静默回退为生产者；Gemini 为唯一生产者；GPT 为独立评审/战略顾问 | `scripts/role_policy.py`、`scripts/orchestration.py`、`scripts/run_gpt.py`、`scripts/run_gemini.py`、`scripts/agent_sessions.py`、`lib/tools.js`、`lib/workflow.js`、40 条契约与文档（`SKILL.md`、`lib/rules.md`、`lib/rule-manifest.json`、`assets/rule-amendments.*`） | 禁止 DeepSeek/GPT 承担 `work`/`integrate`/整改节点（即使带 `--fallback-reason`）、契约规则完整性与一致性校验、文档版本 `3.4.2` 一致性检查 |

---

### 1.2 角色边界重定义与旧规则清理方案（R4）

#### 1.2.1 v3.4.2 最终三角色与人类职责矩阵

| 角色 | 默认配置 | 唯一允许职责 | 严格禁止职责 |
|---|---|---|---|
| **DeepSeek** | DSH 宿主会话（V4.1 Flash / Thinking） | 纯执行主管：目标与约束治理、调度计划/WP 表、看板维护、任务分派与转交、轻量交付检查（`delivery-check`）、进度跟踪、阻塞上报与交付汇总 | **禁止**生产需求分析、技术方案/设计文档、代码、测试、产品文档、版本/集成；**禁止**承担 `work`/`integrate`/整改节点；**禁止**在 Gemini 不可用时擅自回退为生产者 |
| **Gemini** | 本地 Antigravity（默认 `gemini:auto` → `gemini-4-hydrogen-medium`） | 唯一生产者：需求分析、技术研究、方案设计、资料文档、核心与外围代码实现、测试编写与修复、版本与集成、以及对 GPT 评审意见的自身整改 | **禁止**承担 `plan`、`review`、`plan-review` 或 `delivery-check` |
| **GPT** | 本地 Codex（默认 `gpt-6.2-sol`，升级 `gpt-6.3-astra`） | 独立监工与战略顾问：独立计划评审（`plan-review`）、代码/设计/测试/交付物独立评审（`review`）、战略风险建议 | **禁止**制定计划、**禁止**生产、**禁止**整改任何节点 |
| **Human** | — | 项目所有者：L1/L2 重大决策、目标与硬约束变更、预算/范围审批、发版/推送/激活与最终验收 | — |

#### 1.2.2 插件内旧 DeepSeek 生产/回退规则的冲突清单与移除方案

经逐文件核查候选仓库基线，以下位置存在与 R4 硬约束直接冲突的旧规则，必须在 v3.4.2 中彻底移除并保持门禁不降级：

1. **`scripts/role_policy.py`**：
   - **冲突点**：`PRODUCTION_OWNERS = ("gemini", "deepseek")`（L22）；`ROLE_OWNERS["deepseek"]` 中 `"secondary_role": "specialist_development_and_integration_engineer"`、`"can_produce": True`、`"can_remediate": True`（L34-41）；`can_remediate()`（L155-169）与 `validate_transition()`（L172-270）允许将 `work`/`integrate` 或 `rework` 节点通过 `--fallback-reason` 改派给 `deepseek`。
   - **改造**：
     - 将 `PRODUCTION_OWNERS` 收紧为 `("gemini",)`；
     - `ROLE_OWNERS["deepseek"]` 改为 `"primary_role": "execution_supervisor"`、`"secondary_role": None`、`"can_plan": True`、`"can_produce": False`、`"can_remediate": False`、`"can_delivery_check": True`、`"can_review": False`；
     - 在 `validate_transition()` 与 `can_remediate()` 中：当 `kind in WORK_NODE_KINDS`（`work`/`integrate`）时，**同时禁止 `gpt` 和 `deepseek`** 作为 owner（新增拒绝码 `deepseek_production_forbidden`），即使传入合法的 `fallback_reason` 也不允许将生产/整改改派给 DeepSeek 或 GPT；当 Gemini 不可用时，节点状态保持原 owner 并标记阻塞（`blocked`），由 DeepSeek 上报用户决定。
     - `FALLBACK_REASONS` 仍保留用于审计记录与错误分类，但不得用于将生产/整改转移给 DeepSeek 或 GPT。

2. **`scripts/orchestration.py`**：
   - **冲突点**：`_validate_invariants()`（L471-473）仅拦截 `role_policy.is_gpt_assignee(node.get("assignee"))`，未拦截 DeepSeek（`lane == "dsh"` 或 `deepseek`）承担 `work`/`integrate`。
   - **改造**：在 `_validate_invariants()` 中增加强制不变量：所有 `kind in {"work", "integrate"}` 节点的已解析 owner 只能是 `gemini`（未解析时允许为空直到 `assign`/`pin`，但一旦解析必须为 `gemini`；若为 `gpt` 或 `deepseek`，直接抛出 `BoardError(4, ...)`）。

3. **`scripts/agent_sessions.py`**：
   - **冲突点**：`task_owner_for()`（L116-129）在 `role == "produce"` 时默认回退返回 `"deepseek"`。
   - **改造**：`role == "produce"` 仅允许 `gemini`（若传入非 `gemini` 的 producer 请求直接抛出 `AgentSessionError("policy_denied", ...)`）。

4. **`scripts/run_gpt.py`**：
   - **冲突点**：`role_policy_problem()`（L360-366）提示语称 `"while Gemini/DeepSeek produce"`。
   - **改造**：更新拒绝提示为 `"Gemini is the sole producer; DeepSeek is the pure execution supervisor; GPT does not plan, produce or remediate"`。

5. **`scripts/model_config.py`、`scripts/model_route.py` 与 `scripts/models.py`（V342-D01）**：
   - **冲突点**：
     - `scripts/model_config.py:69-79, 114-123` 中 `DEFAULT_CONFIG["model_profiles"]["deepseek"]` 仍声明 `"role": "executive_supervisor+secondary_production_engineer"`、`"secondary_role": "specialist_development_and_integration_engineer"` 与 `"production_share": 0.30`，且 `ROLE_LANES["produce"] = ("gemini", "dsh")`、`ROLE_LANES["vision"] = ("gemini", "dsh")`；
     - `scripts/model_route.py:494-516` 消费 `ROLE_LANES` 进行策略校验、pin 与通道默认选择；
     - `scripts/models.py:2105` 仍存在 `if effective_role == "produce" and links and links[0]["lane"] == "dsh" and args.role:` 提示“the quota tier assigns production to the lead; do the work in the session”。
   - **改造**：
     - `scripts/model_config.py`：将 `model_profiles["deepseek"]` 收紧为 `"role": "execution_supervisor"`、`"main_role": "execution_supervisor"`、`"secondary_role": None`、`"production_share": 0.0`（`gemini` 为 `1.0`）；将 `ROLE_LANES["produce"]` 与 `ROLE_LANES["vision"]` 收紧为 `("gemini",)`；
     - `scripts/model_route.py`：在 `route()`（L494-516）及配置加载兼容层中，确保**无论旧配置（如 `roles.produce.model` 为 `dsh:auto`）、显式 `--pin`/`--model`，还是 fallback 链**，均无法选择 `dsh`/DeepSeek 执行 `produce`；当 Gemini 不可用、配额耗尽或冷却中时，**禁止回退到 `dsh`**，保持原责任人 `gemini` 并返回阻塞（`RouteError` / `gemini_unavailable`）；
     - `scripts/models.py`：移除 L2105 旧 lead 生产分支，对任何试图通过 `--role produce`、省略 `--role`、`--model`、`--chain` 或 fallback 将生产路由到 `dsh` 的调用一律以 `policy_denied`（exit 2）硬拒绝。

6. **`lib/tools.js` & `lib/workflow.js`**：
   - **冲突点**：`lib/tools.js:60` 的 `coordination` 工具描述包含 `"DeepSeek execution supervisor + specialist development/integration"`；`lib/workflow.js` 需同步校验 DeepSeek 不得被指派为 `work`/`integrate` 节点。
   - **改造**：更新 `TOOL_PARAMETERS` / `description`，并在 `lib/workflow.js` 的 `assertAssignmentAllowed()` 中对 `work`/`integrate` 指派 `dsh`/`deepseek` 或 `codex`/`gpt` 返回统一拒绝。

7. **40 条硬契约与规则检查机制（`SKILL.md`、`lib/rules.md`、`lib/rule-manifest.json`、`lib/contract.js`、`scripts/check_rules.py`）**：
   - **冲突点**：当前 `check_rules.py`（L18-20）与 `lib/contract.js`（L6-8）硬编码锁定了 v3.3.0 父基线和 v3.4.0 仅允许修改的 8 条规则（`1, 9, 11, 17, 20, 21, 22, 25`）。而在现行规则中：
     - **规则 1**：`One lead — the DeepSeek execution supervisor — owns the deliverable`（需明确纯主管边界，不生产）；
     - **规则 9**：提及 `"DeepSeek planning, supervision and production stay in the DSH host session"`（需删除 `and production`）；
     - **规则 11**：提及 `"never silently replaces Gemini or DeepSeek production"`（需改为仅 Gemini 生产）；
     - **规则 17**：提及 `produce and vision may use gemini:* or dsh:*`（需收紧为 `produce` 仅 `gemini:*`）；
     - **规则 21**：提及 DeepSeek `"may produce directly for specialist development, complex logic..."`（必须删除 DeepSeek 生产与回退）；
     - **规则 25**：提及 `"DeepSeek host-session production is evidenced by..."`（必须移除 DeepSeek 生产豁免，仅保留轻量 `delivery-check` 职责）。
   - **合规演进方案（不降级门禁）**：
     - 严格遵循现有受信任父基线链条：以已批准的 `v3.4.0`（或 `v3.4.1`）规则快照作为新受信任父基线 `assets/rule-parent-v341.json` + `assets/rule-baseline.v341.sha256`；
     - 保留 `V24_BASELINE_SHA256`（1–38 条历史锚点校验）与 39–40 条不可篡改校验；
     - 归档 `assets/rule-amendment-approval.v342.md`（引用 `_work/governance/approvals/v342-role-supervisor-request.md` 用户原文授权）与 `assets/rule-amendments.v342.json`（明确仅允许修订 `[1, 9, 11, 17, 21, 25]`，其余规则哈希必须与父基线 100% 一致）；
     - 同步更新 `scripts/check_rules.py` 与 `lib/contract.js`，使源目录与已安装包均对 v3.4.2 锚点执行同强度硬校验。

---

## 2. DeepSeek 轻量交付检查与 GPT review 串联（R1 & V342-07）

### 2.1 设计目标与核心原则

DeepSeek 的初审仅作**形式与完整性交付检查（`delivery_check`）**，绝不替代、重复或预判 GPT 的技术方案评审、架构分析、代码审查与深度质量评估。

```text
[Gemini work/integrate: running]
        │  (orchestration result: 绑定 artifact + commit + evidence)
        ▼
[work/integrate: status = "review", delivery_check = null]
        │
        ├──► DeepSeek 执行 `delivery-check` (仅4项轻量核验)
        │       ├── FAIL ──► 退回 Gemini (status = "rework")，清除 result 并作废旧检查
        │       └── PASS ──► 写入绑定当前 attempt/hash/evidence 的 delivery_check
        │                       │
        │                       ▼ (依赖满足且 delivery_check 有效，review 节点立即 ready)
        │               [GPT review: start -> running -> review(pass/fail)]
        │                       ├── FAIL ──► 直接回流原生产者 Gemini (status = "rework")
        │                       │            (DeepSeek 仅转交与跟踪，不接管)
        │                       └── PASS ──► review=done & producer=done
        │                                    (直接可交付，禁止 DeepSeek 再次同深度审核)
```

### 2.2 `delivery_check` 数据结构、权限与防伪造机制

#### 2.2.1 落盘位置与严格 Schema

`delivery_check` 仅作为工作节点（`kind in {"work", "integrate"}`）上的独立字段 `node["delivery_check"]` 存储，**绝不写入 `review` 节点的 `node["review"]` 字段**，从结构上杜绝被当作独立评审结论。

```json
{
  "schema": 1,
  "verdict": "pass",
  "checked_by": "deepseek",
  "checked_at": "2026-12-28T20:10:00+08:00",
  "task_id": "v342-impl",
  "node_id": "wp1-core",
  "attempt": 1,
  "artifact": "scripts/role_policy.py",
  "artifact_sha256": "<64-hex-sha256>",
  "commit": "<git-head-or-declared-commit>",
  "evidence_id": "E20261228-001",
  "evidence_sha256": "<64-hex-sha256>",
  "checks": {
    "task_completed": true,
    "artifacts_complete": true,
    "basic_requirements_covered": true,
    "verification_evidence_submitted": true
  },
  "note": "4/4 delivery checks passed; ready for independent GPT review."
}
```

#### 2.2.2 允许字段、禁止字段与权限/信任边界（V342-D02）

- **允许字段白名单**：`schema`、`verdict`（`"pass" | "fail"`，**由服务端推导**）、`checked_by`（必须恒为 `"deepseek"`）、`checked_at`、`supervisor_session`（经校验的当前主管会话 ID）、`task_id`、`node_id`、`attempt`、`artifact`、`artifact_sha256`、`commit`、`evidence_id`、`evidence_sha256`、`checks`（**必填**，必须且仅包含上述 4 个布尔键）、`note`（长度 ≤ 300 字符的简短事实说明）。
- **严格禁止字段黑名单**（出现任一即以 exit 4 拒绝）：`findings`、`severity`、`severity_basis`、`units_confirmed`、`challenges`、`architecture_review`、`code_review`、`quality_assessment`、`review_verdict`、`origin`、`reviewer_family`。
- **受控入口授权校验与直接 CLI 信任边界**：
  - **受控入口（`lib/tools.js` → `lib/workflow.js` → `orchestration.py`）**：`lib/tools.js`（L66-100）不能仅检查 `sid` 是否在本地 `ackContract` 登记过，还必须核验 `sid` 为当前活跃的**主管会话凭据**（在 `contract` / 宿主治理初始化时绑定 `supervisor_session_id` 与治理凭据/令牌，拒绝非主管会话或未授权会话）；`lib/workflow.js` 将已验明的 `--supervisor-session <sid>` 与治理凭据透传给 `orchestration.py`。
  - **直接 CLI 信任边界**：直接运行 `python scripts/orchestration.py delivery-check` 属于**本地操作员/CLI 信任边界**；若 board 已记录 `supervisor_session` 或启用受控模式，直接 CLI 必须提供匹配的 `--supervisor-session` / 治理凭据，且无论何种入口均不得通过自报 `--checked-by` 或 `--verdict` 绕过服务端推导。
  - **不可伪造与隔离**：`validate_result.py` 与 `review_budget.py adopt` 永远不读取 `delivery_check` 作为评审记录；`review` 节点的 `assignee` 仍强制要求 `family != producer_family`（即 GPT/`codex`），DeepSeek 永远无法成为 `review` 节点 owner。

### 2.3 服务端推导通过、版本绑定与 GPT 串联门禁（V342-D02 & V342-D03）

1. **服务端推导 `verdict`（禁止独立 `--verdict` 覆写）**：
   - `delivery-check` **不接受独立的 `--verdict` 覆写**（若传入 `--verdict` 与四项检查及服务端核验结果不一致，直接 exit 4 `verdict_mismatch` 拒绝）；`--checks-json` 为**必填参数**且必须包含全部 4 个布尔键。
   - **唯一通过条件**：服务端实时核对 (a) `node["status"] == "review"` 且 `node["result"]` 有效；(b) 磁盘 `artifact` 实时 `sha256` 与 `node["result"]` / 声明一致；(c) 存在**适用于当前工作包的实际验证证据**；(d) `checks` 中四项全部为 `true`。**仅当 (a)–(d) 全部满足时，服务端才生成 `verdict = "pass"`**；若任一检查项为 `false`，服务端生成 `verdict = "fail"` 并将工作节点退回 `rework`。缺检查项、无适用证据或越权会话一律 exit 4 拒绝。
2. **适用验证证据的定义**：
   - 必须提供磁盘可核验的 `evidence_id` 与 `evidence_sha256`（实时计算比对）：
     - 含测试/代码变更的工作包：须为对应当前 `work_package` / `artifact` / `commit` 的 `test_evidence.py` 收据或实际测试执行记录；
     - 纯文档/设计/静态配置等无测试日志的工作包：必须提交**实际存在的替代验证证据**（如绑定当前 `artifact_sha256` 与 `status == "ok"` 的生产调用记录 `_work/calls/<request_id>.json`，或 `check_docs.py` / `check_rules.py` / `plan_gate.py` 的实际校验输出文件及哈希）。**严禁仅凭口头/参数声明“无测试日志”而跳过证据核验**。
3. **四重版本绑定与全链路贯通（`delivery_check` → `run_gpt.py` → `review` 回写）**：
   - `delivery_check` 绑定：`task_id` + `node_id` + `attempt` + `artifact` 实时 `artifact_sha256` + `commit` + `evidence_id`/`evidence_sha256`。
   - **GPT 信封与 `run_gpt.py` 派发校验（V342-D03）**：GPT `review` 信封（`--envelope`）须携带该交付的 `artifact_sha256`、`evidence_sha256` 与看板节点绑定（`board_task` / `board_node` / `attempt`）；`run_gpt.py --role review` 在实际派发 Codex 前，必须核验对应看板工作节点持有有效且未失效的 `delivery_check == "pass"`，且信封中的产物哈希、证据哈希与磁盘实时一致，否则拒绝启动 GPT。
   - **看板结论回写校验（`orchestration.py:968-999`）**：`orchestration.py review` 回写结论时，除核对 `attempt` 外，**必须消费已验证的独立 GPT 调用记录**（校验 `--request-id` 对应的 `_work/calls/<request_id>.json` 为 `task_owner == "gpt"`、`role == "review"`、`status == "ok"`，且其绑定的 `artifact_hash` / `evidence_sha256` 与 `producer["delivery_check"]` 及磁盘实时文件一致），否则以 exit 4 拒绝。
4. **自动失效规则**：
   - 节点进入 `rework` 并 `start` 下一轮（`attempt` 递增，清空旧 `delivery_check` 与 `result`）；
   - 磁盘产物 `artifact_sha256` 与 `delivery_check.artifact_sha256` 不一致；
   - 证据标识/哈希变化、`node["result"]` 被替换、或重新发起评审时必须重新核验；
   - `delivery_check.verdict == "fail"`（退回原生产者 Gemini）。
5. **GPT Review 强制等待与立即就绪**：
   - `orchestration.py` `_ready_condition(board, node)` 与 `op == "start"` 校验 `producer` 拥有有效且未失效的 `delivery_check`（`verdict == "pass"`、绑定当前 `attempt`、实时 `artifact_sha256` 匹配）；
   - `delivery_check` 通过后立即推进 GPT `review` 节点为 `ready`；GPT `fail` 直接回流 Gemini `rework`；GPT `pass` 后 `review` 与 `producer` 直接置 `done`，禁止 DeepSeek 二次同深度审核。

### 2.4 旧 Board 兼容与迁移策略（V342-07 & V342-D03）

针对历史运行中遗留的 `_work/orchestration/<task_id>.json`（无 `delivery_check` 字段）：

1. **有切换前依据的已完结/已启动评审保留（`legacy_exempt`）**：
   - **严禁仅凭 `status` 和 `attempt` 给予豁免**。仅当同时满足：(a) `producer.status == "done"` 或 `review.status in {"running", "done"}` 且 `review.attempt == producer.attempt`；且 (b) 存在**v3.4.2 切换时间戳之前的有效 GPT 调用记录（`_work/calls/<id>.json`）与收据/事件依据（`events.jsonl` / `receipts`）**时，才允许 `legacy_exempt`。
   - 一旦发生产物/证据哈希变更、进入 `rework` 或重启评审（`attempt` 递增），`legacy_exempt` 立即失效，必须重新执行 `delivery-check` 与版本绑定的 GPT 评审。
2. **尚未启动 GPT Review 的待审任务强制补检**：
   - 若 `producer.status == "review"` 且对应的 `review` 节点仍为 `pending` / `ready`（尚未 `start` 进入 GPT 评审），或缺少切换前有效 GPT 调用/收据依据，则：
     - `snapshot()` 中该 `review` 节点的 `ready` 派生字段显示 `false`（附带 `blocked_reason: "delivery_check_required"`）；
     - 尝试对 `review` 节点执行 `start` 时，以 exit 4 拒绝（`"delivery_check_required: run delivery-check before starting GPT review"`）；
     - DeepSeek 补做 `delivery-check` 并通过后，该 `review` 节点立即变为 `ready` 并提交 GPT 评审。

### 2.5 具体改动接口

- **`scripts/orchestration.py`**：
  - `MUTATING_OPS` 新增 `"delivery-check"`；
  - 新增 CLI 子命令 `delivery-check --project <dir> --task <id> --node <id> --artifact <path> --commit <sha> --evidence-id <id> --evidence-sha256 <sha> --checks-json <file|json> [--supervisor-session <sid>] [--note <str>] --expected-revision <n> --receipts <path>`（服务端依据四项检查与实时证据推导 `verdict`）；
  - `review` 回写操作新增 `--request-id <gpt_call_id>`（或从 `node["review"]["request_id"]` 校验），强制核验独立 GPT 调用记录及产物/证据哈希绑定；
  - `_ready_condition()` 与 `start` 校验 `_delivery_check_valid(root, producer)`；
  - `_validate_invariants()` 校验若存在 `delivery_check`，其不能包含任何评审黑名单字段、`checked_by == "deepseek"` 且四项检查与 `verdict` 一致。
- **`scripts/run_gpt.py`**：
  - `--role review` 派发受看板管辖的交付物时，校验关联工作节点已通过 `delivery-check` 且 `envelope` / 磁盘产物哈希 / 证据哈希一致。
- **`lib/tools.js` & `lib/workflow.js`**：
  - `lib/tools.js` 在 `contract` 阶段绑定并校验当前主管会话凭据；`TOOL_PARAMETERS.properties.op.enum` 新增 `'delivery-check'`；新增参数 `evidence_id`、`evidence_sha256`、`checks`（必填 4 项布尔对象）；
  - `workflow.js` 透传 `delivery-check` 与已验明的主管会话标识到 `orchestration.py`（不透传独立 `--verdict`）。

---

## 3. Gemini 后台非交互执行（R2 & V342-03）

### 3.1 平台事实严格分层（不混用、不虚报）

基于对本机安装的 Antigravity `2.43.1`（`dist/main.js`、`dist/languageServer.js`、`language_server.exe agentapi --help`）及环境预检的独立核查，将能力严格划分为三层：

| 证据层级 | 具体观察事实 | 权限/隔离/认证影响 | 是否可作生产路径 |
|---|---|---|---|
| **1. 安装包内置分支（Built-in Branch）** | `main.js` L118-156：`ELECTRON_OZONE_PLATFORM_HINT=headless` 跳过 `createWindow()`，追加 `--ozone-platform=headless`、`--headless`、`--disable-gpu`、`--no-sandbox`，并向语言服务器传 `--headless` 及转发 `stdin` | **重大负例**：(1) 强制追加 `--no-sandbox` 降低进程沙箱边界；(2) 本机实测进入 file-based token 存储并要求终端交互输入 OAuth 授权码，无法自动复用现有 GUI 登录，未生成有效 hub | **禁止采用**（仅作负例与阻断测试对象） |
| **2. 公开受支持 API（Public Supported API）** | Connect `product.v1.ConversationService` 暴露 `ListConversations`、`CreateConversation`、`GetConversation`、`UpdateConversation`、`DeleteConversation`、`CancelCascadeSteps`；结果通过 `transcript_full.jsonl` 读取；`agentapi send-message --as-user` 帮助明确仅 sidecar 可用且需 `ANTIGRAVITY_LS_ADDRESS` | 不包含向既有会话追加用户消息的公开 RPC；不得伪造 sidecar 或改写 AppData 绕过 | **采用**（公开 RPC 负责提交、轮询、取消与取回；如实声明 `reuse_supported: false`） |
| **3. 本机已验证能力（Host-Verified Env）** | 清除 `ELECTRON_RUN_AS_NODE` 后，以正常模式但隐藏窗口（`-WindowStyle Hidden`）启动 `Antigravity.exe`，进程 `MainWindowHandle == 0`，自动复用已有登录（`valid=true`）并生成有效 `daemon/hub_*.json`；`antigravity_local.py --bootstrap` 返回 `ok:true`、`country:US`；probe 返回 `GEMINI_BACKGROUND_READY` | 不使用 `--no-sandbox`，不触发终端 OAuth，不占用前台交互窗口；但仅属于**环境连通性验证**，尚未完成生产开发任务验收 | **作为候选自动化启动方案**，需通过真实受控生产任务完成 WP2 验收 |

### 3.2 后台非交互启动与连接方案

在 `scripts/antigravity_local.py` 中新增受控后台启动与状态管理能力，并在 `scripts/run_gemini.py` 中自动接入（支持 `--no-auto-launch` 开关用于纯探测或测试阻断）：

1. **优先复用已有健康 Hub，严格区分“无活实例”与“无效/不可验证实例”（V342-D07）**：
   - 修正 `scripts/antigravity_local.py:209-248` 的 `discover_runtime()`：现有实现将解析/进程/版本/端口/时效异常汇总后统一抛出 `not_running`，导致混杂或无效 hub 仍可能触发自动启动。
   - 改造后必须明确区分：
     - **真正无活实例（`not_running`）**：`daemon/hub_*.json` 不存在，或所有 hub 对应的 PID 均已退出；**仅此情况允许触发受控自动启动**。
     - **存在无效/无法验证实例（`instance_invalid`）**：存在任一活进程或异常 hub（如文件名端口与 payload `httpPort` 不一致、非 `language_server.exe`、版本不匹配、存活 PID 端口不匹配、reparse 链异常或时间错位），`discover_runtime()` **必须保留并直接抛出 `instance_invalid`**，不得折叠为 `not_running`。
   - 先调用 `discover_runtime()` + `startup_check()` + `client.handshake()`；若已有活实例且认证、出口（非 CN）均健康，直接复用，不重复启动进程。
2. **受控自动后台启动（`ensure_background_runtime()`）**：
   - **仅当 `discover_runtime()` 精确返回 `not_running` 时**，获取跨进程启动互斥锁（防止并发启动竞争）并再次确认 `not_running` 后触发启动；若错误为 `location_cn`、`egress_unverified`、`auth_required` 或 `instance_invalid`，**立即阻断**，严禁重复拉起。
   - **启动前安全前置校验**：
     - 确认 OS 为 Windows 且运行时定位到合法的 `Antigravity.exe`（严禁硬编码版本路径）；
     - 确认本地代理出口非 CN（`egress_probe()` 返回非 `CN`）；
     - **显式清理子进程环境变量**：移除 `ELECTRON_RUN_AS_NODE` 与 `ELECTRON_OZONE_PLATFORM_HINT`（绝不传入 `headless`，绝不使用 `--no-sandbox`）；
     - 使用 Windows 隐藏窗口标志（`STARTUPINFO` `dwFlags |= STARTF_USESHOWWINDOW`, `wShowWindow = SW_HIDE`，以及 `CREATE_NO_WINDOW` / 无控制台抢占）后台拉起 `Antigravity.exe`。
   - **就绪轮询与运行中交互/授权失效闭合**：
     - 在限定超时（默认 30s，可配置）内轮询 `discover_runtime()` + `handshake()` + `startup_check()`；
     - 若检测到进程存活但出现可见交互窗口（`MainWindowHandle != 0`）、超时未生成有效 hub、或运行中/日志出现需要人工登录/OAuth 提示/授权失效，立即停止并返回明确错误码 `auth_required`、`interactive_window_detected` 或 `background_launch_failed`，**绝不弹出终端交互提示或降级到 headless**。
3. **非阻塞异步提交与状态查询分离**：
   - 保留 `run_gemini.py` 的同步等待能力，同时在 `antigravity_local.py` 与 `run_gemini.py` 中支持：
     - 立即持久化 `conversation_id` 到派发意图文件（见第 4 节），避免崩溃丢失会话句柄；
     - 新增 `antigravity_local.py --status [--conversation-id <cid>]` 与 `run_gemini.py --poll-conversation <cid>`，允许在不重新创建会话的前提下查询远端 `runState` 并在 `RUN_STATE_IDLE` 时取回 `transcript_full.jsonl` 结果。

### 3.3 上下文复用与诚实边界（`reuse_supported: false`）

- 鉴于 Antigravity 2.43.1 公开 `ConversationService` 无续聊 RPC，**严禁伪造 sidecar、注入内部协议或篡改 AppData 数据库**。
- `scripts/agent_sessions.py` 与 `scripts/run_gemini.py` 继续在调用记录与 `session.json` 中诚实写入：
  - `"reuse_supported": false`
  - `"reuse_limitation": "Antigravity 2.43.1 public ConversationService exposes Create/Get/List/Update/Delete only; agentapi send-message --as-user is restricted to sidecars."`
- **上下文与进度迁移**：每次因新建或中断重启 Gemini 会话时，自动构建结构化上下文胶囊（`_work/agents/gemini/context.md` + 中断恢复胶囊），包含：前序 `conversation_id`、当前 `work_package` 与目标产物路径、已完成步骤摘要、已知部分改动文件列表及哈希、以及 GPT 评审/约束要点。

### 3.4 真实受控任务验收与失败闭合标准（V342-03）

WP2 实现后，必须执行至少一项**候选工作树内的真实受控 Gemini 后台生产任务**（非 `--probe`）作为验收证据：
1. **无人工交互**：全过程无前台可见窗口（`MainWindowHandle == 0`）、无终端人工输入；
2. **精确模型核验**：请求 `gemini:auto` / `gemini-4-hydrogen-medium`，调用后 `transcript_full.jsonl` 中本轮全部 `PLANNER_RESPONSE.model` 均精确等于 `gemini-4-hydrogen-medium`；
3. **持续授权与工具/代码能力**：在任务中实际使用文件读写/编辑工具修改候选工作区目标文件并执行命令/测试验证，记录 `tool_calls` 存在且产物哈希、git diff 与预期一致；
4. **状态与结果取回**：验证 `GetConversation` 状态查询与最终结果落盘、`runner_binding` 生成；
5. **失败闭合**：若认证失效（`auth_required`）、代理为 CN（`location_cn`）、工具不可用或型号不匹配，runner 必须非零退出、不生成 `ok` 证据并明确报告阻塞项。

---

## 4. 多模型中断恢复与幂等（R3 & V342-04 / V342-05 / V342-06）

### 4.1 持久化派发意图（Dispatch Intent）与互斥认领

为彻底消除“远端提交前后崩溃”导致的重复派发与状态撕裂，引入持久化派发意图目录 `<project>/_work/dispatch/`：

```text
<project>/_work/dispatch/
├── recover.lock                            # 整个工作流恢复的跨进程互斥锁
└── <task_id>/
    ├── <node_id>.lock                      # 单节点尝试的跨进程互斥认领锁
    └── <node_id>.intent.json               # 当前最新尝试的持久化派发意图
```

#### `<node_id>.intent.json` 核心字段

| 字段 | 说明 |
|---|---|
| `schema` | `1` |
| `intent_id` | 唯一意图 ID（如 `I20261228-wp1-a1`） |
| `task_id` / `node_id` / `attempt` | 绑定的看板任务、节点与尝试次数 |
| `owner` | 合法责任模型（`"gemini"` 或 `"gpt"`，与 `node.assignee` 一致） |
| `lane` / `model` / `effort` | 精确通道与解析型号 |
| `request_id` / `binding_nonce` | 唯一请求 ID 与全局唯一 nonce（同时注入远端 prompt trailer 与 title） |
| `phase` | `"claimed"` → `"submitting"` → `"dispatched"` → `"completed"` → `"recorded"` \| `"interrupted"` \| `"failed"` \| `"blocked"` |
| `remote_session_id` | GPT 为 `thread_id`，Gemini 为 `conversation_id`（获取后立即原子落盘） |
| `rollout_path` / `rollout_offset` | **GPT 当前 turn 专属边界**（继承 `run_gpt.py:727-745` 行边界字节偏移，避免将复用线程上的历史 turn 当成本轮证据，V342-D04） |
| `base_head` / `allowed_paths` | 派发时的基线 git HEAD 与允许写入的产物路径范围 |
| `checkpoint_files` / `known_partial_files` | 可归属于原 `owner` + `attempt` 的可信检查点与核对确认后的部分产物清单（路径 + SHA-256） |
| `call_record_path` | 关联的 `_work/calls/<request_id>.json` 路径 |
| `error_code` / `blocked_reason` | 阻塞或失败时的机器可读原因 |
| `updated_at` | ISO-8601 更新时间 |

**共享认领协议（首次派发、重试、恢复统一执行）**：
`run_gemini.py`、`run_gpt.py` 与 `recovery.py` 共享同一套原子认领协议：
1. 获取 `<node_id>.lock`；
2. 检查现有 `intent.json`（若已有 `remote_session_id` 或处于 `submitting`/`dispatched`/`completed`，严禁重提）；
3. 先原子写入 `phase = "claimed"`（此时尚未发起任何远端请求，**可证明尚未发送**）；
4. 若复用 GPT 线程，在锁内记录 `rollout_path` 与行边界 `rollout_offset`；
5. 紧接着在发起远端创建/进程调用前原子更新 `phase = "submitting"`；
6. 获得远端会话 ID 后立即原子更新 `remote_session_id` 与 `phase = "dispatched"`。

### 4.2 覆盖五大崩溃窗口的对账状态机（V342-04）

每次恢复执行前，对所有未终结节点严格区分**“可证明尚未发送”**与**“可能已发送”**，按以下确定性对账规则处理：

| 崩溃窗口 / 现场特征 | 判定状态 | 确定性恢复动作 | 幂等与防重保证 |
|---|---|---|---|
| **窗口 1a：远端提交前崩溃（可证明尚未发送）**<br>`phase == "claimed"` 且 `remote_session_id == null` | `interrupted`（可证明未提交） | 安全接管该意图，保留原 `attempt` 与原 `owner`，通过共享认领协议重新提交 | 尚未进入 `submitting`，远端零请求，绝无重复计费 |
| **窗口 1b：提交通道中崩溃（可能已发送，本地无句柄）**<br>`phase == "submitting"` 且 `remote_session_id == null` | `reconciling` / `blocked`（**可能已发送**） | **绝不因列表/查询暂未发现而重提**！先按 `binding_nonce`、`request_id` 与 GPT `rollout_offset` 之后的新增行进行有界对账轮询（等待列表/rollout 落盘延迟）；若仍未获得唯一远端证据或权威未受理结论，转入 `blocked`（`ambiguous_submission`）并上报，禁止自动重提 | 严禁在结果不明时重提，彻底杜绝列表延迟或连接中断导致的重复执行/计费/写入 |
| **窗口 2：远端已接收但本地未落盘**<br>`phase == "submitting"`，`remote_session_id == null`，但对账在 Gemini `ListConversations`/`transcript_full.jsonl`（匹配 `nonce`）或 GPT `rollout_path` `>= rollout_offset` 之后的新增行中找回唯一匹配会话 | `running` 或 `completed` | 立即将找回的 `remote_session_id` 回写 `intent.json` 并推进到 `dispatched`，然后按窗口 3/4 处理 | 通过 `binding_nonce` + `rollout_offset` 唯一反查本轮句柄，**绝不重复创建会话，也不误认旧 turn** |
| **窗口 3：远端仍在运行**<br>Gemini `GetConversation` 为 `RUN_STATE_RUNNING`；或 GPT 关联进程存活且 `rollout_offset` 之后尚未出现本轮 `turn.completed` | `running` | **仅等待与轮询取结果**（`--poll-conversation` / 等待 rollout 完成），完成后落盘 call record 与 board | **绝不重复派发** |
| **窗口 4：远端已完成但 call record / board 未写**<br>远端会话已完成（Gemini `RUN_STATE_IDLE` + 完整 transcript，或 GPT `rollout_offset` 之后已出现本轮 `turn.completed`），但 `_work/calls/<request_id>.json` 缺失或 board 节点仍为 `running` | `completed`（待补写） | 从远端 transcript/rollout（仅限 `>= rollout_offset`）重建并校验模型与 schema，补写 call record + binding，再以 `request_id` + `attempt` 幂等调用 `orchestration.py result` / `review` | call record 与 board 均按 `(request_id, attempt)` 去重，不重复采纳 |
| **窗口 5：并发或重复“继续”**<br>两个恢复请求同时到达，或节点已 `done`/已更新 | `locked` / `done` | 第二请求获取 `recover.lock` 超时或检测到 `phase == "recorded"` / `node.status == "done"`，直接跳过（`skipped`）或返回 `already_in_progress` | 跨进程文件锁 + `expected_revision` 乐观并发控制 |

### 4.3 状态分类与上下文迁移策略

- **`done`**：跳过（`skipped`），绝不重复执行。
- **`running`**：只等待或轮询取回结果，绝不重派。
- **`interrupted`**：
  - **GPT (`review`/`plan-review`)**：优先通过 `codex -a never exec ... resume <thread_id>` 恢复原会话；若 rollout 损坏或不可恢复（`session_error`），迁移 `context.md` 与进度并新建同精确型号 GPT 会话，**原 owner 不变**。
  - **Gemini (`work`/`integrate`)**：因 `reuse_supported: false` 无法续聊原 `conversation_id`，将原会话摘要、已完成步骤、未完成目标及已知部分产物清单写入恢复上下文胶囊，**以原 owner（Gemini）新建会话重启**，绝不由 DeepSeek 接管。
- **`unknown`**：远端会话存在不可解冲突（如多个同 `nonce` 会话、rollout 损坏且无明确状态、board 收据链断裂）→ 标记 `blocked`，保留现场并上报，绝不猜测或重置。

### 4.4 带有未提交部分产物的合法续做方案（V342-06 & V342-D05）

针对“Gemini 写入部分代码/文档后中断，工作区存在未提交改动，而基线 `run_gemini.py:309` 遇到脏工作区会直接以 exit 4 拒绝”的问题：

1. **保留一般写入门禁**：常规 `produce` 调用（未处于受控恢复模式）**继续严格要求** `git status --porcelain` 为空，门禁零降级。
2. **恢复模式下的脏工作区归属证明与完整范围检查（`reconcile_dirty_workspace()`）**：
   - 仅当通过受控恢复入口传入 `--resume-intent <intent_id>` 时，触发归属证明与前后全量写入范围核对：
     1. 获取当前工作区全部变更/未跟踪/重命名/删除文件列表（`git status --porcelain`）；
     2. 核对前置条件：存在有效且 `owner == "gemini"`、`status in {"interrupted", "failed"}` 的 `intent.json`，且当前 `HEAD == intent.base_head`；
     3. 核对路径白名单：所有未提交改动路径（含重命名源/目标、删除路径）必须全部落在该节点所属 WP 的声明产物范围（`allowed_paths`）内，且不属于受保护治理/迭代目录；
     4. **可信归属证明（禁止仅凭同 HEAD + 路径白名单直接将现场当前哈希记为已知产物）**：
        - 必须使用可归因于原 `owner` 与原 `attempt` 的**可信检查点或隔离证据**核对实际差异——例如：(a) 原尝试运行期间由受控调度/工具轨迹或 `intent.checkpoint_files` 记录的先前部分文件哈希/补丁快照，或 (b) 专属于该 `attempt` 的隔离工作树/分支；
        - 核对当前磁盘文件实际内容与可信检查点是否一致（或确认在中断前由原 `attempt` 写入）；若**缺少可信检查点/隔离证据**，或**同路径上存在与检查点不一致的外部修改**，视为归属不明。
     5. **完整写入范围检查（修复 `run_gemini.py:467-473` 仅检查声明产物是否缺失的缺陷）**：
        - 续做启动前记录所有 `known_partial_files` 基线哈希；
        - 续做调用结束后，对工作区执行**全量 `git status --porcelain` 差异核对**：除 `allowed_paths` 内的合法修改外，若出现任何越界文件写入、非预期重命名或删除（含目标产物被重命名/删除），立即标记 `scope_violation` 并以非 0 退出。
     6. **归属不明或冲突阻断**：若存在 `HEAD != base_head`、任何越界改动、缺少可信归属证据、同路径外部修改、或冲突标记（`UU`/`AA`），**立即阻断**（`exit 4`, `unknown_dirty_workspace` / `ambiguous_dirty_attribution`），**绝不执行 `git checkout`、`git reset` 或 `git stash`**，完整保留现场供用户排查。

### 4.5 一次“继续”的公开受控入口、宿主交接与调度闭环（V342-05 & V342-D06）

#### 4.5.1 公开受控入口、宿主交接与结束条件

在 DSH 宿主工具 `coordination` 中扩展 `workflow` 的公开受控操作 `op: "recover"`（同时提供 CLI `python scripts/recovery.py recover --project <dir> [--task <id>] [--json]`），并持久化恢复进度（`<project>/_work/dispatch/<task_id>/recover_state.json`）：

- **工具调用 Schema（`lib/tools.js`）**：
  - `action: "workflow"`, `op: "recover"`
  - 可选参数：`project`（默认当前工程）、`task`（指定单个 `task_id`，省略则扫描当前项目所有未交付活跃 board）
- **状态交接与结束条件（`status` 字段）**：
  - `"needs_delivery_check"`：存在已产出待检工作节点（`pending_checks` 列表）。DeepSeek 宿主在**同一用户轮次**内对这些节点执行 `coordination({action: "workflow", op: "delivery-check", ...})`，随后**立即再次调用 `op: "recover"`** 继续推进依赖它的 GPT `review` 节点与后续解锁分支；
  - `"progressed"`：本轮已推进新节点或尚有可继续推进的已就绪分支；
  - `"completed"` / `"blocked"`：**结束条件**——当前所有活跃分支均已交付、全部处于等待/运行中、或明确进入 `blocked`（无任何可继续推进或待检查的就绪节点），由 DeepSeek 向用户一次汇报结果。
  - 为防止异常循环，单次用户“继续”轮次内宿主交接设置安全上限（如 `max_handoffs = max(8, len(nodes) * 2)`）。
- **返回值 Schema**：
  ```json
  {
    "ok": true,
    "code": 0,
    "op": "recover",
    "status": "needs_delivery_check | progressed | completed | blocked",
    "recovered_tasks": ["v342-impl"],
    "pending_checks": [{"task_id": "...", "node_id": "...", "artifact": "..."}],
    "actions": {
      "waited": [{"task_id": "...", "node_id": "...", "owner": "gpt", "result": "collected"}],
      "skipped": [{"task_id": "...", "node_id": "...", "reason": "already_done"}],
      "resumed": [{"task_id": "...", "node_id": "...", "owner": "gpt", "thread_id": "..."}],
      "restarted_with_migration": [{"task_id": "...", "node_id": "...", "owner": "gemini", "new_conversation_id": "..."}],
      "newly_dispatched": [{"task_id": "...", "node_id": "...", "kind": "review", "owner": "gpt"}],
      "blocked": [{"task_id": "...", "node_id": "...", "code": "authority_l1_required", "reason": "..."}]
    }
  }
  ```

#### 4.5.2 一次“继续”的完整推进闭环与非阻塞调度

当用户在 DSH 中向 DeepSeek 发送一次“继续”时：
1. DeepSeek 调用 `coordination({action: "workflow", op: "recover"})`（受规则 40 契约守卫保护）。
2. `lib/workflow.js` 桥接调用 `scripts/recovery.py recover`：
   - **阶段 A（非阻塞对账与优先放行）**：扫描活跃 board 与 `_work/dispatch/`，使用**单节点锁**分别对账；对 `done` 节点跳过；对 `interrupted` 节点恢复 GPT 会话或迁移上下文后以原 owner 重启 Gemini 任务；对 `running` 节点做短时轮询/状态检查，**等待中的慢分支绝不持有全局锁阻塞其他已就绪且已获授权的分支前进**。
   - **阶段 B（依赖重算与同轮交接循环）**：收取在途/恢复结果后，调用 `orchestration.py` 重算依赖：
     - 若解锁的是 `work`/`integrate` 节点且通过 `plan_gate`、`facts_pack`、`authority.py guard`、`workspace_guard`，自动派发给 Gemini；
     - 若解锁的是待检查的 `review` 前置工作节点，返回 `status: "needs_delivery_check"` 与 `pending_checks`，由 DeepSeek 在**同一用户轮次**完成轻量 `delivery-check` 后再次调用 `op: "recover"`，进而立即派发就绪的 GPT `review` 节点（受 `review_budget` 与 `authority.py guard` 约束），直至多级依赖全部推进到稳定态（`completed` / `blocked`）。
   - **阶段 C（局部阻塞不拖垮全局）**：若某分支因缺少 L1/L2 授权（`authority.py guard` 拒绝）、配额耗尽、或存在 `unknown` 状态/未知脏文件而阻塞，**保留该节点原 owner 与当前进度**并写入 `blocked` 列表，同时继续推进其他依赖就绪且已获授权的分支。
3. 当 `recover` 返回终态（`completed` / `blocked`）后，DeepSeek 将完整结构化结果向用户一次汇报（含已恢复、已新推进与被阻塞项）。

---

## 5. 接口与实现清单

### 5.1 建议后续实现工作包（WP）规划（V342-02 & V342-D08）

为严格满足 `review_budget.py:289-301` 的精确表头解析（必须包含 `id`、`output`、`DoD`，且每个 `output` 仅对应**单一精确文件路径**）与单责任人原则，WP0 之后的编码、测试与契约/文档迁移拆分为以下按依赖顺序执行的单文件 WP（**全部由 Gemini 生产**）：

| id | output | owner | deps | DoD |
|---|---|---|---|---|
| **WP1a** | `scripts/role_policy.py` | Gemini | WP0 | 收紧 `PRODUCTION_OWNERS=("gemini",)`，移除 DeepSeek 生产/整改/回退权限，新增 `deepseek_production_forbidden`，保留 `FALLBACK_REASONS` 仅作审计 |
| **WP1b** | `scripts/model_config.py` | Gemini | WP1a | 收紧 `model_profiles["deepseek"]` 为纯主管（`production_share=0.0`），`ROLE_LANES["produce"]=("gemini",)`、`ROLE_LANES["vision"]=("gemini",)` |
| **WP1c** | `scripts/model_route.py` | Gemini | WP1b | 阻塞旧配置/显式 pin/fallback 将 `produce` 路由到 `dsh`；Gemini 不可用时保持原 owner 并报错阻塞 |
| **WP1d** | `scripts/models.py` | Gemini | WP1c | 移除 L2105 lead 生产分支，任何 `dsh` 生产/fallback 请求一律 `policy_denied` 拒绝 |
| **WP1e** | `scripts/orchestration.py` | Gemini | WP1a | 新增 `delivery-check` 服务端推导、主管会话校验、4 重绑定与失效、review 回写校验 GPT 调用与产物/证据哈希、紧缩 `legacy_exempt`、禁止 DeepSeek/GPT 拥有 `work`/`integrate` |
| **WP1f** | `scripts/agent_sessions.py` | Gemini | WP1a | `task_owner_for` 禁止 `produce` 回退 `deepseek`；新增恢复上下文胶囊生成辅助 |
| **WP2a** | `scripts/antigravity_local.py` | Gemini | WP0 | `discover_runtime()` 区分真无活实例 `not_running` 与 `instance_invalid`；新增 `ensure_background_runtime()`（清理 `ELECTRON_RUN_AS_NODE`、隐藏窗口、禁 `--no-sandbox`/headless、启动锁）、`--status` 与 `nonce` 反查 |
| **WP2b** | `scripts/run_gemini.py` | Gemini | WP1f, WP2a | 接入自动后台启动、共享认领意图落盘 `conversation_id`、`--poll-conversation`、可信检查点脏工作区核对与全量范围检查、真实受控任务验收 |
| **WP2c** | `scripts/run_gpt.py` | Gemini | WP1e, WP1f | 更新 R4 提示词；`--role review` 校验 `delivery_check` 与信封绑定；接入共享认领意图与 `rollout_offset` 当前 turn 边界 |
| **WP3** | `scripts/recovery.py` | Gemini | WP1e, WP2b, WP2c | 新增中断恢复引擎：区分可证明未发送与可能已发送、互斥认领、可信检查点归属核对、`recover` 多步交接与非阻塞局部推进 |
| **WP4a** | `lib/workflow.js` | Gemini | WP1e, WP3 | 桥接 `delivery-check`（透传已验明主管会话）与 `recover`；`assertAssignmentAllowed` 禁止 DeepSeek 承担 `work`/`integrate` |
| **WP4b** | `lib/tools.js` | Gemini | WP4a | 校验主管会话/治理凭据；更新 `coordination` 描述与 schema（新增 `delivery-check`、`recover` 及对应参数） |
| **WP4c** | `scripts/review_budget.py` | Gemini | WP1e | 实现当前迭代证据选择条件（排除旧迭代如 `candidate-v35` 调用但保留审计记录）及阶段切换后按原请求/哈希/评审/采纳验证 WP0 |
| **WP5a-1** | `assets/rule-parent-v341.json` | Gemini | WP1a | 固定受信任父快照（由已批准的 v3.4.1/v3.4.0 规则快照生成） |
| **WP5a-2** | `assets/rule-baseline.v341.sha256` | Gemini | WP5a-1 | 记录并锁定受信任父基线 `rule-parent-v341.json` 的 SHA-256 摘要 |
| **WP5a-3** | `assets/rule-amendments.v342.json` | Gemini | WP5a-2 | 定义 v3.4.2 仅允许修订规则 `[1, 9, 11, 17, 21, 25]`，其余规则哈希与父基线 100% 一致 |
| **WP5a-4** | `assets/rule-amendment-approval.v342.md` | Gemini | WP5a-3 | 归档引用 `_work/governance/approvals/v342-role-supervisor-request.md` 的规则修订审批说明 |
| **WP5a-5** | `scripts/check_rules.py` | Gemini | WP5a-4 | 同步 Python 端规则与父基线锚点校验，验证拒绝未经批准的规则改动 |
| **WP5a-6** | `lib/contract.js` | Gemini | WP5a-4 | 同步 JS 端规则与父基线锚点校验，验证拒绝未经批准的规则改动 |
| **WP5b-1** | `SKILL.md` | Gemini | WP5a-5, WP5a-6 | 同步 40 条规则正文 `[1, 9, 11, 17, 21, 25]` 与 `3.4.2` 纯主管角色边界 |
| **WP5b-2** | `lib/rules.md` | Gemini | WP5b-1 | 同步插件内规则正文与 v3.4.2 锚点 |
| **WP5b-3** | `lib/rule-manifest.json` | Gemini | WP5b-2 | 更新规则清单摘要与 v3.4.2 契约哈希 |
| **WP5b-4** | `README.md` | Gemini | WP5b-3 | 更新角色矩阵、`delivery-check` / `recover` 命令说明与版本文档 |
| **WP5b-5** | `package.json` | Gemini | WP5b-4 | 更新版本号至 `3.4.2` 与相关元数据（**严禁修改 `docs/hotpatch-v342-design.md`**） |
| **WP6-1** | `scripts/selftest_hotpatch.py` | Gemini | WP1-WP5 | 覆盖 R1–R4、路由边界、轻量检查、后台失败闭合与交付门回归的 Python 自测 |
| **WP6-2** | `scripts/selftest_gemini.py` | Gemini | WP2b, WP5 | 覆盖 Gemini 隐藏窗口后台启动、精确模型与真实受控任务验收测试 |
| **WP6-3** | `tests/v342_recovery.test.mjs` | Gemini | WP3, WP4b | 覆盖 5 类崩溃窗口、列表延迟/断连/旧 turn、多级解锁交接、可信检查点与局部阻塞 |
| **WP6-4** | `tests/workflow.test.mjs` | Gemini | WP4a | 覆盖 `delivery-check`、`recover` 桥接与纯主管分配拒绝逻辑 |
| **WP6-5** | `tests/tools.test.mjs` | Gemini | WP4b | 覆盖主管会话凭据校验、越权会话拒绝与 `coordination` 工具 schema |
| **WP6-6** | `tests/contract.test.mjs` | Gemini | WP5a-5, WP5a-6, WP5b-3 | 验证 Python 与 JS 双端规则校验均拒绝未经批准的规则改动及版本号一致性 |

### 5.2 门禁、历史证据隔离与 WP0 跨阶段绑定（V342-01 & V342-D09）

为确保 v3.4.2 的计划门与交付门既不会被旧迭代（如 v3.5.0 / `candidate-v35` / `R20261227-221603`）记录误放行，也不会在切换至实施计划后丢失 WP0 验证：

1. **计划门默认路径强绑定**：`plan_gate.py check`、`run_gpt.py`、`run_gemini.py` 默认读取 `<project>/_work/plan/plan.md`、`_work/plan/env_plan.yaml`、`_work/plan/result.json`、`_work/plan/review_ledger.md` 与 `_work/facts_pack.md`。`plan_gate.py` 校验 `plan.md` 实时 SHA-256/`mtime` 与 `facts_version`（v27+），旧迭代 `R20261227-221603`（v24 事实与旧 plan 哈希）必然以 exit 4 拒绝。
2. **交付门（`review_budget.py deliver`）当前迭代证据选择条件（V342-D09）**：
   - **保留历史审计记录**：`_work/calls/` 与 `_work/gates/events.jsonl` 中的旧迭代记录（包括指向 `candidate-v35` 的成功生产调用）**完整保留、绝不删除或改写**；
   - **迭代作用域过滤**：`review_budget.py deliver`（L352-384, L471-485）在收集有效生产/评审调用时，必须依据当前活跃迭代元数据（`_work/iteration/` / `iteration_summary()` 中的 `iteration_id`、`target.root` 或 `started_at` 及调用记录上的 `iteration_id` / `produce_artifact` 归属工作树）进行过滤——凡指向非当前工作树（如 `candidate-v35`）或早于当前迭代起点的历史记录，**仅保留审计不计入当前 v3.4.2 交付门集合**。
3. **阶段切换后的 WP0 跨阶段验证绑定（V342-D09）**：
   - 当 `_work/plan/plan.md` 从阶段 0 设计计划切换为实施调度计划（含 `WP1a..WP6-6`）后，WP0 不再位于当前实施 `plan.md` 表中；
   - `review_budget.py` 通过**阶段交接冻结记录 / 历史 WP0 溯源验证**继续承认 WP0：依据 (a) 原 `WP0` 生产调用记录（`work_package == "WP0"`、`produce_artifact == docs/hotpatch-v342-design.md`、`produce_artifact_hash`）；(b) 绑定该 `artifact_hash` 的独立 GPT 设计评审结果；(c) `_work/gates/events.jsonl` 中对应的 `adopt`（`decision == "adopted"`）记录。只要上述四重证据链完整且当前磁盘 `docs/hotpatch-v342-design.md` 哈希未漂移，WP0 在实施阶段交付门中继续判定为已验证通过；若设计文档被篡改或缺少采纳记录，则交付门阻断。

### 5.3 代码强制 vs 调度/治理边界（规则 38）

- **代码强制（Code-Enforced）**：
  - `role_policy.py` & `orchestration.py`：硬禁止 DeepSeek/GPT 承担 `work`/`integrate`/整改节点；硬限制 `delivery_check` 字段白/黑名单与 `checked_by == "deepseek"`；`delivery_check` 未通过/过期时拒绝启动 GPT `review`。
  - `run_gemini.py` / `antigravity_local.py`：硬拒绝 `--no-sandbox`、headless 终端 OAuth、`location_cn`、`egress_unverified`、未知脏工作区、以及型号不匹配。
  - `recovery.py`：通过文件锁、派发意图与 `nonce` 对账强制幂等，防止重复派发与越界篡改。
  - `plan_gate.py`、`authority.py guard`、`review_budget.py`、`check_rules.py`：在脚本入口强制执行。
- **仍依赖 DeepSeek 调度与人类治理（Rule 38 边界）**：
  - DSH 宿主自身自带的文件编辑与 Shell 工具不在插件 Python 门禁拦截范围内；若 DeepSeek 违背纯主管约束擅自在宿主内直接修改业务代码，插件无法从 OS 层物理阻断，需依赖 `orchestration.py` 节点归属审计、git commit 归属核查、GPT 独立评审与人类监督（L1 问责）。
  - 用户是否只在 DSH 发出一句“继续”以及 DeepSeek 是否如实调用 `coordination({action:"workflow", op:"recover"})` 而非自行拆解重跑，依赖规则 40 契约约束与宿主调度配合。

---

## 6. 测试矩阵、风险、替代方案与限制

### 6.1 完整测试矩阵（覆盖 R1–R4 与 V342-01～07）

| 用例 ID | 覆盖项 | 类型 | 测试场景与输入 | 预期结果 |
|---|---|---|---|---|
| **T-V01** | V342-01 / V342-D09 / 门禁与交付门回归 | 负例+正例 | 默认路径保留旧迭代 `R20261227-221603`（v24 事实）过 `plan_gate.py`；混合 `candidate-v35` 历史调用 + v3.4.2 WP0 调用 + 切换至实施计划后的实现调用执行 `review_budget.py deliver` | 旧计划记录以 exit 4 拒绝；`deliver` 保留历史审计但不计入 `candidate-v35`，且在切换至实施计划后仍能按原生产请求/哈希/评审/采纳记录正确验证 WP0 |
| **T-V02** | V342-02 / V342-D08 / 产物与双端契约 | 正例+负例 | 声明多文件到同一 WP 产物 vs 单一精确路径；在 Python（`check_rules.py`）与 JS（`contract.js`）两端尝试未批准规则改动 | 多文件聚合路径被 `review_budget.py` 拒绝；单文件精确路径与最终哈希采纳通过；双端均拒绝未批准规则改动 |
| **T-R1-01** | R1 / V342-07 / V342-D02 / D03 | 正例 | 主管会话通过受控入口提交 4 项均为 true 的 `--checks-json` 及有效磁盘证据，服务端推导 `pass` 并绑定信封与 GPT 调用记录、最终回写 `review` | `review` 节点立即就绪，`run_gpt.py` 与 `orchestration.py review` 核验绑定后 `done`，无二次 DeepSeek 审核 |
| **T-R1-02** | R1 / V342-07 / V342-D02 | 负例（攻击性） | (a) 非主管/未授权会话调用；(b) 缺少检查项或未提供适用证据；(c) `--verdict` 与四项检查值不一致；(d) 传入 `findings`/`severity` 等评审字段 | 全部以 exit 4 拒绝；`validate_result.py` 拒绝将 `delivery_check` 当作评审结论 |
| **T-R1-03** | R1 / V342-07 / V342-D03 | 负例 | (a) 未做 `delivery-check` 直接 `start` 或 `run_gpt.py --role review`；(b) 产物/证据哈希变化；(c) `review` 回写缺少或错配独立 GPT 调用记录；(d) 旧 board 无切换前 GPT 调用/收据却试图走 `legacy_exempt` | 全部被拦截（exit 4，`delivery_check_required` / `delivery_check_stale` / `gpt_call_unverified`）；仅带切换前有效调用与收据的旧已完结/已启动评审保持兼容 |
| **T-R2-01** | R2 / V342-03 | 正例（真实受控） | 无活 hub 时清除 `ELECTRON_RUN_AS_NODE` 后台隐藏窗口启动 Antigravity，执行真实候选内开发任务（编辑文件+跑测试） | `MainWindowHandle == 0`，无人工输入，模型精确等于 `gemini-4-hydrogen-medium`，`tool_calls` 与产物哈希核验通过，`reuse_supported: false` |
| **T-R2-02** | R2 / V342-03 / V342-D07 | 负例 | 模拟：(a) `headless` / `--no-sandbox` / `location_cn` / `auth_required` / 模型不匹配；(b) 混杂或无效 hub（`instance_invalid` 不得折叠为 `not_running`）；(c) 并发启动竞争；(d) 运行中出现交互窗口或授权失效 | 全部 fail-closed 阻断（非 0 退出），不拉起新实例、不产生 `ok` 证据，绝不降级到 headless |
| **T-R3-01** | R3 / V342-04 / V342-D04 | 故障注入 | 分别注入：(a) `claimed` 提交前崩溃；(b) `submitting` 连接中断或列表/rollout 延迟（可能已发送）；(c) 复用 GPT 线程且 `rollout_offset` 前已有旧 turn 完成；(d) 远端已 idle 但 call record / board 未写；(e) 并发两次 `recover` | (a) 安全重提；(b) 仅对账/等待/转 `ambiguous_submission` 阻断，绝不重提；(c) 仅检查 `>= rollout_offset`，不误认旧 turn；(d) 补写不重跑；(e) 互斥锁拦截并发 |
| **T-R3-02** | R3 / V342-05 / V342-D06 | 端到端 | 用户发一次“继续”触发 `recover`：包含多级解锁链（A→review→B→review）、1 个慢分支运行中、1 个已完结节点、1 个中断 Gemini work、1 个受 L1 阻塞节点 | 慢分支不阻塞其他就绪分支；`recover` 返回 `needs_delivery_check` 后 DeepSeek 在同一用户轮次完成轻量检查并继续调 `recover` 推进多级解锁，保留 L1 阻塞进度并汇报 |
| **T-R3-03** | R3 / V342-06 / V342-D05 | 正例+负例 | (a) 带可信检查点与 `--resume-intent` 续做部分产物；(b) 同路径存在外部修改（与检查点不符）；(c) 部分产物被重命名/删除；(d) 越界写入其他文件或无归属检查点 | (a) 核对可信检查点与全量范围后成功续做；(b)(c)(d) 以 `unknown_dirty_workspace` / `ambiguous_dirty_attribution` / `scope_violation` 阻断并完整保留现场 |
| **T-R4-01** | R4 / V342-D01 / 角色边界 | 负例+正例 | 尝试将 `work`/`integrate`/rework 指派给 `dsh`/`deepseek` 或 `codex`/`gpt`（含 `--fallback-reason`）；在 `model_config.py`/`model_route.py`/`models.py` 中测试旧配置 `roles.produce=dsh:auto`、显式 `--pin dsh:...` 与 Gemini 不可用 fallback；运行 `check_rules.py` 与 `check_docs.py` | 全部被拒绝且无法选择 DeepSeek 生产（Gemini 不可用时保持原 owner 并报阻塞）；规则锚点与 `3.4.2` 文档检查全过 |

### 6.2 被否决的替代方案说明

1. **否决 `ELECTRON_OZONE_PLATFORM_HINT=headless` + `--no-sandbox`**：实测会触发终端交互式 OAuth 登录且削弱进程沙箱，违背 R2“无人工输入”与“不通过降低权限换自动化”原则。
2. **否决伪造 sidecar 调用 `agentapi send-message --as-user` 或直接修改 AppData SQLite/文件**：违反安全边界与禁止私自写入内部存储的要求。
3. **否决恢复时自动 `git stash` / `git checkout` 未知未提交改动**：极易丢失用户或并行任务的未提交成果，且会掩盖真实冲突；必须阻断并保留现场。
4. **否决 Gemini 不可用时由 DeepSeek 回退生产**：直接违反 2026-12-28 用户新增硬约束（`v342-role-supervisor-request.md`）。

### 6.3 当前限制与未验证项诚实声明

1. **Antigravity 2.43.1 物理同会话续聊不支持**：公开 Connect `ConversationService` 无用户消息追加接口，本版本仍诚实标记 `reuse_supported: false`，通过上下文与部分产物胶囊迁移后新建会话重启。
2. **后台真实生产任务尚未在本 WP0 阶段运行**：本机隐藏窗口启动目前仅完成环境连通性验证（`--bootstrap` + probe），真实编码/工具调用与 5 类崩溃注入验收将在 WP2/WP3/WP6 实现后实测并出具证据。
3. **宿主原生工具越权边界（规则 38）**：插件代码门禁无法阻止 DSH 宿主自身直接调用文件/终端工具，该边界依赖契约守卫、审计链与独立评审。

---

## WP0 自检：V342-01 ～ V342-07 对应章节索引

| 问题编号 | 问题主题 | 本设计文档对应章节 |
|---|---|---|
| **V342-01** | WP0/实现阶段门禁与默认路径绑定（防止旧 v3.5.0/R20261227-221603 放行） | 第 **5.2** 节（门禁与生产绑定方案）、第 **6.1** 节 `T-V01` |
| **V342-02** | WP 单一精确输出、共享文件修改顺序与最终哈希评审/采纳绑定 | 第 **5.1** 节（WP1a–WP6 单文件拆分与依存顺序）、第 **6.1** 节 `T-V02` |
| **V342-03** | 区分内置分支/公开 API/环境验证；headless 沙箱与认证阻断；真实受控后台任务验收 | 第 **3.1** 节、第 **3.2** 节、第 **3.3** 节、第 **3.4** 节、第 **6.1** 节 `T-R2-01` / `T-R2-02` |
| **V342-04** | 恢复幂等性、持久化派发意图、互斥认领与 5 类提交/落盘崩溃窗口对账 | 第 **4.1** 节、第 **4.2** 节、第 **6.1** 节 `T-R3-01` |
| **V342-05** | 一次“继续”的公开受控入口（`coordination workflow recover`）、同轮推进与局部授权阻塞处理 | 第 **4.5** 节（4.5.1–4.5.2）、第 **6.1** 节 `T-R3-02` |
| **V342-06** | 带有未提交部分产物的 Gemini 生产恢复（保留一般写入门禁、归属核对与未知改动阻断） | 第 **4.4** 节、第 **6.1** 节 `T-R3-03`、第 **6.2** 节第 3 条 |
| **V342-07** | DeepSeek 轻量交付检查与当前尝试/产物/证据绑定、失效规则及旧 board 兼容迁移 | 第 **2.2** 节、第 **2.3** 节、第 **2.4** 节、第 **6.1** 节 `T-R1-01` / `T-R1-02` / `T-R1-03` |

### GPT 独立设计评审意见（V342-D01 ～ V342-D09）关闭索引

| Finding ID | 问题主题 | 本设计文档关闭位置 |
|---|---|---|
| **V342-D01** | Gemini 唯一生产者的路由与模型元数据约束（`model_config.py`/`model_route.py`/`models.py`） | 第 **1.2.2** 节第 5 条、第 **5.1** 节（`WP1b`–`WP1d`）、第 **6.1** 节 `T-R4-01` |
| **V342-D02** | 轻量交付检查的主管会话/凭据授权、CLI 信任边界、服务端推导通过与适用证据定义 | 第 **2.2.2** 节、第 **2.3** 节（第 1–2 条）、第 **2.5** 节、第 **6.1** 节 `T-R1-01` / `T-R1-02` |
| **V342-D03** | `delivery_check` 到 GPT 信封、`run_gpt.py` 派发与 `orchestration.py review` 回写的版本绑定及紧缩旧评审豁免 | 第 **2.3** 节（第 3–4 条）、第 **2.4** 节、第 **2.5** 节、第 **6.1** 节 `T-R1-03` |
| **V342-D04** | 区分可证明未发送与可能已发送（`submitting` 不重提）、共享认领协议与 GPT `rollout_offset` 当前 turn 边界 | 第 **4.1** 节（含共享认领协议）、第 **4.2** 节（窗口 1a/1b/2/3/4）、第 **6.1** 节 `T-R3-01` |
| **V342-D05** | 部分改动续做的可信检查点/隔离证据归属核对与 `run_gemini.py` 完整前后写入范围检查 | 第 **4.4** 节、第 **6.1** 节 `T-R3-03` |
| **V342-D06** | 一次“继续”中宿主与 `recovery.py` 的同轮 `delivery-check` 交接、持久化进度、结束条件与慢分支非阻塞 | 第 **4.5.1** 节、第 **4.5.2** 节、第 **6.1** 节 `T-R3-02` |
| **V342-D07** | `discover_runtime()` 区分真正无活实例 `not_running` 与 `instance_invalid` 失败闭合、启动锁与运行中授权/窗口失效 | 第 **3.2** 节（第 1–2 条）、第 **6.1** 节 `T-R2-02` |
| **V342-D08** | 门禁可解析的 `id \| output \| DoD` 单文件 WP 表（含 `WP1b`–`WP1d`、`WP5a-1`–`WP5a-6`、`assets/rule-baseline.v341.sha256`、`WP5b-1`–`WP5b-5`、`WP6-1`–`WP6-6`） | 第 **5.1** 节、第 **6.1** 节 `T-V02` |
| **V342-D09** | `review_budget.py deliver` 当前迭代证据选择条件（保留旧审计、排除 `candidate-v35`）与切换实施计划后的 WP0 跨阶段绑定 | 第 **5.1** 节（`WP4c`）、第 **5.2** 节（第 2–3 条）、第 **6.1** 节 `T-V01` |
