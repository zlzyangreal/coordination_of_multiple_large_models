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

5. **`lib/tools.js` & `lib/workflow.js`**：
   - **冲突点**：`lib/tools.js:60` 的 `coordination` 工具描述包含 `"DeepSeek execution supervisor + specialist development/integration"`；`lib/workflow.js` 需同步校验 DeepSeek 不得被指派为 `work`/`integrate` 节点。
   - **改造**：更新 `TOOL_PARAMETERS` / `description`，并在 `lib/workflow.js` 的 `assertAssignmentAllowed()` 中对 `work`/`integrate` 指派 `dsh`/`deepseek` 或 `codex`/`gpt` 返回统一拒绝。

6. **40 条硬契约与规则检查机制（`SKILL.md`、`lib/rules.md`、`lib/rule-manifest.json`、`lib/contract.js`、`scripts/check_rules.py`）**：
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

#### 2.2.2 允许字段与禁止字段（防越界与防伪造）

- **允许字段白名单**：`schema`、`verdict`（`"pass" | "fail"`）、`checked_by`（必须恒为 `"deepseek"`）、`checked_at`、`task_id`、`node_id`、`attempt`、`artifact`、`artifact_sha256`、`commit`、`evidence_id`、`evidence_sha256`、`checks`（必须且仅包含上述 4 个布尔键）、`note`（长度 ≤ 300 字符的简短事实说明）。
- **严格禁止字段黑名单**（出现任一即以 exit 4 拒绝）：`findings`、`severity`、`severity_basis`、`units_confirmed`、`challenges`、`architecture_review`、`code_review`、`quality_assessment`、`review_verdict`、`origin`、`reviewer_family`。
- **谁可写入**：仅允许 `orchestration.py` 的新操作 `delivery-check` 写入，且 `checked_by` 强制固定为 `"deepseek"`；`validate_result.py` 与 `review_budget.py adopt` 永远不读取 `delivery_check` 作为评审记录；`review` 节点的 `assignee` 仍强制要求 `family != producer_family`（即 GPT/`codex`），DeepSeek 永远无法成为 `review` 节点 owner。

### 2.3 版本绑定、失效条件与 GPT 串联门禁

1. **四重绑定**：`delivery_check` 必须同时绑定：
   - `task_id` + `node_id` + 当前 `node["attempt"]`；
   - `artifact` 路径（与 `node["result"]["artifact"]` 一致）及执行检查瞬间实时计算的 `artifact_sha256`；
   - `commit`（与 `node["result"]["commit"]` 一致）；
   - `evidence_id` 与 `evidence_sha256`（来自 `test_evidence.py` 或产出的关联调用记录；若无测试日志则要求显式声明且与 `result` 绑定一致）。
2. **自动失效规则**：以下任一情况发生时，既有 `delivery_check` 立即失效（`delivery_check_stale` / `delivery_check_missing`）：
   - 节点进入 `rework` 并 `start` 下一轮（`attempt` 递增，自动清空旧 `delivery_check` 与 `result`）；
   - 产物文件在磁盘上的实时 SHA-256 与 `delivery_check.artifact_sha256` 不一致；
   - 证据标识/哈希发生变化或 `node["result"]` 被替换；
   - `delivery_check.verdict == "fail"`（此时工作节点退回 `rework` 等待原生产者 Gemini 整改）。
3. **GPT Review 强制等待与立即就绪**：
   - 在 `orchestration.py` 的 `_ready_condition(board, node)` 与 `op == "start"` 中，当 `node["kind"] == "review"` 时，除要求 `producer.status == "review"` 外，还必须校验 `producer` 拥有有效且未失效的 `delivery_check`（`verdict == "pass"`、绑定当前 `attempt`、实时 `artifact_sha256` 匹配）；
   - `delivery_check` 通过写入 board 后，`_promote_ready_nodes()` 立即将依赖该工作节点的 GPT `review` 节点推进为 `ready`，DeepSeek 即可立即派发 GPT 独立评审；
   - GPT 评审 `verdict == "fail"` 时，工作节点直接转 `rework` 回流原生产者 Gemini 整改；整改重提后必须重新执行 `delivery-check` 方可再次进入 GPT 复审；
   - GPT 评审 `verdict == "pass"` 时，`review` 与 `producer` 节点直接置为 `done`，板状态可直接进入 `deliver`，**不再设置、也不允许任何 DeepSeek 同深度复核阶段**。

### 2.4 旧 Board 兼容与迁移策略（V342-07）

针对历史运行中遗留的 `_work/orchestration/<task_id>.json`（无 `delivery_check` 字段）：

1. **已完结/已启动评审保留（`legacy_exempt`）**：
   - 若 `producer.status == "done"`，或依赖它的 `review` 节点已处于 `running` / `done` 且 `review.attempt == producer.attempt`，视为在 v3.4.2 规则生效前已合法启动或完成 GPT 评审，保持原状态不变，不破坏历史审计链与收据链。
2. **尚未启动 GPT Review 的待审任务强制补检**：
   - 若 `producer.status == "review"` 且对应的 `review` 节点仍为 `pending` / `ready`（尚未 `start` 进入 GPT 评审），且 `producer` 缺少有效 `delivery_check`，则：
     - `snapshot()` 中该 `review` 节点的 `ready` 派生字段显示 `false`（附带 `blocked_reason: "delivery_check_required"`）；
     - 尝试对 `review` 节点执行 `start` 时，以 exit 4 拒绝（`"delivery_check_required: run delivery-check before starting GPT review"`）；
     - DeepSeek 补做 `delivery-check` 并通过后，该 `review` 节点立即变为 `ready` 并提交 GPT 评审。

### 2.5 具体改动接口

- **`scripts/orchestration.py`**：
  - `MUTATING_OPS` 新增 `"delivery-check"`；
  - 新增 CLI 子命令 `delivery-check --project <dir> --task <id> --node <id> --verdict pass|fail --artifact <path> --commit <sha> --evidence-id <id> --evidence-sha256 <sha> [--checks-json <file|json>] [--note <str>] --expected-revision <n> --receipts <path>`；
  - `_ready_condition()` 与 `start` 校验 `_delivery_check_valid(root, producer)`；
  - `_validate_invariants()` 校验若存在 `delivery_check`，其不能包含任何评审黑名单字段且 `checked_by == "deepseek"`。
- **`lib/tools.js` & `lib/workflow.js`**：
  - `TOOL_PARAMETERS.properties.op.enum` 新增 `'delivery-check'`；新增参数 `evidence_id`、`evidence_sha256`、`checks`（或 `checks_json`）；
  - `workflow.js` 透传 `delivery-check` 到 `orchestration.py`。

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

1. **优先复用已有健康 Hub**：
   - 先调用 `discover_runtime()` + `startup_check()` + `client.handshake()`；若已有活实例且认证、出口（非 CN）均健康，直接复用，不重复启动进程。
2. **受控自动后台启动（`ensure_background_runtime()`）**：
   - 仅当 `discover_runtime()` 报 `not_running` 时触发自动启动；若错误为 `location_cn`、`egress_unverified` 或 `instance_invalid`，**立即阻断**，禁止重复拉起。
   - **启动前安全前置校验**：
     - 确认 OS 为 Windows 且运行时定位到合法的 `Antigravity.exe`（严禁硬编码版本路径）；
     - 确认本地代理出口非 CN（`egress_probe()` 返回非 `CN`）；
     - **显式清理子进程环境变量**：移除 `ELECTRON_RUN_AS_NODE` 与 `ELECTRON_OZONE_PLATFORM_HINT`（绝不传入 `headless`，绝不使用 `--no-sandbox`）；
     - 使用 Windows 隐藏窗口标志（`STARTUPINFO` `dwFlags |= STARTF_USESHOWWINDOW`, `wShowWindow = SW_HIDE`，以及 `CREATE_NO_WINDOW` / 无控制台抢占）后台拉起 `Antigravity.exe`。
   - **就绪轮询与认证校验**：
     - 在限定超时（默认 30s，可配置）内轮询 `discover_runtime()` + `handshake()` + `startup_check()`；
     - 若检测到进程存活但超时未生成有效 hub，或日志出现需要人工登录/OAuth 提示，立即停止并返回明确错误码 `auth_required` 或 `background_launch_failed`，**绝不弹出终端交互提示或降级到 headless**。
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
| `base_head` / `allowed_paths` | 派发时的基线 git HEAD 与允许写入的产物路径范围 |
| `known_partial_files` | 中断后核对确认的已知部分产物清单（路径 + SHA-256） |
| `call_record_path` | 关联的 `_work/calls/<request_id>.json` 路径 |
| `error_code` / `blocked_reason` | 阻塞或失败时的机器可读原因 |
| `updated_at` | ISO-8601 更新时间 |

### 4.2 覆盖五大崩溃窗口的对账状态机（V342-04）

每次恢复执行前，对所有未终结节点按以下确定性对账规则处理：

| 崩溃窗口 / 现场特征 | 判定状态 | 确定性恢复动作 | 幂等与防重保证 |
|---|---|---|---|
| **窗口 1：远端提交前崩溃**<br>`phase in {"claimed", "submitting"}`，`remote_session_id == null`，且按 `nonce`/`request_id` 未查到远端会话 | `interrupted`（未提交） | 安全释放/接管该意图，保留原 `attempt` 与原 owner，重新执行提交 | 远端确认无此 `nonce` 会话，绝无重复计费 |
| **窗口 2：远端已接收但本地未落盘**<br>`phase == "submitting"`，`remote_session_id == null`，但远端通过 `ListConversations`（Gemini 匹配 title/tag 中的 `request_id` 或 `transcript_full.jsonl` 中的 `nonce`）或 `~/.codex/sessions/**`（GPT 扫描包含 `nonce` 的 rollout）找到了匹配会话 | `running` 或 `completed` | 立即将找到的 `remote_session_id` 回写 `intent.json` 并推进到 `dispatched`，然后按窗口 3/状态分类处理 | 通过 `binding_nonce` 唯一反查远端句柄，**绝不重复创建会话** |
| **窗口 3：远端仍在运行**<br>Gemini `GetConversation` 为 `RUN_STATE_RUNNING`；或 GPT 关联进程存活且 rollout 未出现 `turn.completed` | `running` | **仅等待与轮询取结果**（`--poll-conversation` / 等待 rollout 完成），完成后落盘 call record 与 board | **绝不重复派发** |
| **窗口 4：远端已完成但 call record / board 未写**<br>远端会话已完成（`RUN_STATE_IDLE` + 完整 transcript，或 rollout 已 `turn.completed`），但 `_work/calls/<request_id>.json` 缺失或 board 节点仍为 `running` | `completed`（待补写） | 从远端 transcript/rollout 重建并校验模型与 schema，补写 call record + binding，再以 `request_id` + `attempt` 幂等调用 `orchestration.py result` / `review` | call record 与 board 均按 `(request_id, attempt)` 去重，不重复采纳 |
| **窗口 5：并发或重复“继续”**<br>两个恢复请求同时到达，或节点已 `done`/已更新 | `locked` / `done` | 第二请求获取 `recover.lock` 超时或检测到 `phase == "recorded"` / `node.status == "done"`，直接跳过（`skipped`）或返回 `already_in_progress` | 跨进程文件锁 + `expected_revision` 乐观并发控制 |

### 4.3 状态分类与上下文迁移策略

- **`done`**：跳过（`skipped`），绝不重复执行。
- **`running`**：只等待或轮询取回结果，绝不重派。
- **`interrupted`**：
  - **GPT (`review`/`plan-review`)**：优先通过 `codex -a never exec ... resume <thread_id>` 恢复原会话；若 rollout 损坏或不可恢复（`session_error`），迁移 `context.md` 与进度并新建同精确型号 GPT 会话，**原 owner 不变**。
  - **Gemini (`work`/`integrate`)**：因 `reuse_supported: false` 无法续聊原 `conversation_id`，将原会话摘要、已完成步骤、未完成目标及已知部分产物清单写入恢复上下文胶囊，**以原 owner（Gemini）新建会话重启**，绝不由 DeepSeek 接管。
- **`unknown`**：远端会话存在不可解冲突（如多个同 `nonce` 会话、rollout 损坏且无明确状态、board 收据链断裂）→ 标记 `blocked`，保留现场并上报，绝不猜测或重置。

### 4.4 带有未提交部分产物的合法续做方案（V342-06）

针对“Gemini 写入部分代码/文档后中断，工作区存在未提交改动，而基线 `run_gemini.py:309` 遇到脏工作区会直接以 exit 4 拒绝”的问题：

1. **保留一般写入门禁**：常规 `produce` 调用（未处于受控恢复模式）**继续严格要求** `git status --porcelain` 为空，门禁零降级。
2. **恢复模式下的脏工作区归属核对（`reconcile_dirty_workspace()`）**：
   - 仅当通过受控恢复入口传入 `--resume-intent <intent_id>` 时，触发归属核对：
     1. 获取当前工作区全部变更文件列表（`git status --porcelain`）；
     2. 核对前置条件：存在有效且 `owner == "gemini"`、`status in {"interrupted", "failed"}` 的 `intent.json`，且当前 `HEAD == intent.base_head`；
     3. 核对路径白名单：所有未提交改动路径必须全部落在该节点所属 WP 的声明产物范围（`allowed_paths`）内，且不属于受保护治理/迭代目录（`_work/governance/`、`_work/iteration/`）；
     4. 若全部符合：记录 `known_partial_files`（路径 + 当前 SHA-256）到 `intent.json`，在恢复胶囊中告知 Gemini 这些已知部分产物的位置与当前状态，放行本次同 owner 续做；调用结束后仍执行 `produce_artifact` 哈希校验与 `scope_violation` 检查（不得超出 `allowed_paths`）。
     5. **未知或冲突改动阻断**：若存在 `HEAD != base_head`、任何越界文件、无对应中断意图、或存在冲突标记（`UU`/`AA`）的未知改动，**立即阻断**（`exit 4`, `unknown_dirty_workspace`），**绝不执行 `git checkout`、`git reset` 或 `git stash`**，完整保留现场供用户排查。

### 4.5 一次“继续”的公开受控入口与调度闭环（V342-05）

#### 4.5.1 公开受控入口定义

在 DSH 宿主工具 `coordination` 中扩展 `workflow` 的公开受控操作 `op: "recover"`（同时提供 CLI `python scripts/recovery.py recover --project <dir> [--task <id>] [--json]`）：

- **工具调用 Schema（`lib/tools.js`）**：
  - `action: "workflow"`, `op: "recover"`
  - 可选参数：`project`（默认当前工程）、`task`（指定单个 `task_id`，省略则扫描当前项目所有未交付活跃 board）
- **返回值 Schema**：
  ```json
  {
    "ok": true,
    "code": 0,
    "op": "recover",
    "recovered_tasks": ["v342-impl"],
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

#### 4.5.2 一次“继续”的完整推进闭环与授权边界

当用户在 DSH 中向 DeepSeek 发送一次“继续”时：
1. DeepSeek 仅需调用一次 `coordination({action: "workflow", op: "recover"})`（受规则 40 契约守卫保护）。
2. `lib/workflow.js` 桥接调用 `scripts/recovery.py recover`：
   - **阶段 A（对账与收敛）**：获取 `recover.lock`，扫描活跃 board 与 `_work/dispatch/`，对所有 `running` 节点等待/取回结果并补写 board；对 `done` 节点跳过；对 `interrupted` 节点恢复 GPT 会话或迁移上下文后以原 owner 重启 Gemini 任务。
   - **阶段 B（依赖重算与同轮推进）**：收取在途/恢复结果后，调用 `orchestration.py` 重算依赖，将新解锁的 `ready` 节点推进：
     - 若解锁的是 `work`/`integrate` 节点且通过 `plan_gate`、`facts_pack`、`authority.py guard`、`workspace_guard`，自动派发给 Gemini；
     - 若解锁的是待检查节点，DeepSeek 执行 `delivery-check` 后立即派发给就绪的 GPT `review` 节点（受 `review_budget` 与 `authority.py guard` 约束）。
   - **阶段 C（局部阻塞不拖垮全局）**：若某分支因缺少 L1/L2 授权（`authority.py guard` 拒绝）、配额耗尽、或存在 `unknown` 状态/未知脏文件而阻塞，**保留该节点原 owner 与当前进度**并写入 `blocked` 列表，同时继续推进其他依赖就绪且已获授权的分支。
3. DeepSeek 将最终结构化结果向用户一次汇报（含已恢复、已新推进与被阻塞项）。

---

## 5. 接口与实现清单

### 5.1 建议后续实现工作包（WP）规划

为严格满足 `V342-02`（每个生产调用对应单一精确输出文件、明确共享文件写入顺序与最终哈希绑定、不覆盖 WP0 设计文档），建议将 WP0 之后的编码、测试与文档拆分为以下按依赖顺序执行的单文件 WP（**全部由 Gemini 生产**）：

| WP | 唯一输出文件 | 依赖 | 核心内容与门禁要点 |
|---|---|---|---|
| **WP1a** | `scripts/role_policy.py` | WP0 通过 & 实现计划通过 | 收紧 `PRODUCTION_OWNERS=("gemini",)`，移除 DeepSeek 生产/整改/回退权限，新增 `deepseek_production_forbidden` |
| **WP1b** | `scripts/orchestration.py` | WP1a | 新增 `delivery-check` 操作与数据结构、4 重绑定与失效逻辑、review 启动前检查、旧 board 兼容迁移、禁止 DeepSeek/GPT 拥有 `work`/`integrate` |
| **WP1c** | `scripts/agent_sessions.py` | WP1a | `task_owner_for` 禁止 `produce` 回退 `deepseek`；增加恢复上下文胶囊生成辅助 |
| **WP2a** | `scripts/antigravity_local.py` | WP0 通过 | 新增 `ensure_background_runtime()`（清理 `ELECTRON_RUN_AS_NODE`、隐藏窗口、禁 `--no-sandbox`/headless）、`--status` 查询与按 `nonce`/title 反查会话 |
| **WP2b** | `scripts/run_gemini.py` | WP1c, WP2a | 接入自动后台启动、派发意图立即落盘 `conversation_id`、`--poll-conversation`、受控脏工作区归属核对（`--resume-intent`）与真实受控任务验收 |
| **WP2c** | `scripts/run_gpt.py` | WP1c | 更新 R4 角色提示词、接入派发意图（`thread_id` 立即落盘与 `nonce` 反查）及恢复对账支持 |
| **WP3** | `scripts/recovery.py` | WP1b, WP2b, WP2c | 新增跨模型中断恢复引擎：5 类崩溃窗口对账、互斥认领、脏工作区安全核对、`recover` 一键推进所有已授权就绪动作 |
| **WP4a** | `lib/workflow.js` | WP1b, WP3 | 桥接 `delivery-check` 与 `recover` 操作；`assertAssignmentAllowed` 同步禁止 DeepSeek 承担 `work`/`integrate` |
| **WP4b** | `lib/tools.js` | WP4a | 更新 `coordination` 工具描述与参数 schema（新增 `delivery-check`、`recover` 及对应字段） |
| **WP5a** | `assets/rule-parent-v341.json`、`assets/rule-amendments.v342.json`、`assets/rule-amendment-approval.v342.md`、`scripts/check_rules.py`、`lib/contract.js` | WP1a | 按受信任父基线机制修订冲突规则 `[1, 9, 11, 17, 21, 25]`，同步 Python 与 JS 双端校验锚点 |
| **WP5b** | `SKILL.md`、`lib/rules.md`、`lib/rule-manifest.json`、`README.md`、`package.json` | WP5a | 同步 40 条规则文本、角色说明、命令说明与 `3.4.2` 版本元数据（**严禁修改 `docs/hotpatch-v342-design.md`**） |
| **WP6** | `scripts/selftest_hotpatch.py`、`scripts/selftest_gemini.py`、`tests/v342_recovery.test.mjs`、`tests/workflow.test.mjs`、`tests/tools.test.mjs`、`tests/contract.test.mjs` | WP1–WP5 | 覆盖 R1–R4 与 V342-01～07 的全部正例、负例、故障注入与全量回归测试 |

> **说明**：若后续实现计划需要将“单文件单 WP”微调为按模块打包，必须保证每次 `run_gemini.py --produce-artifact` 调用仅声明一个精确文件路径（或拆分为子包），且共享文件只由最终依赖它的 WP 持有最终哈希并做独立 GPT 评审与 `review_budget.py adopt`。

### 5.2 门禁与生产绑定方案（V342-01）

为确保 v3.4.2 的门禁不会被旧迭代（如 v3.5.0 / `R20261227-221603`）记录误放行：
1. **默认路径强绑定**：`plan_gate.py check`、`run_gpt.py`、`run_gemini.py` 与 `review_budget.py` 默认读取 `<project>/_work/plan/plan.md`、`_work/plan/env_plan.yaml`、`_work/plan/result.json`、`_work/plan/review_ledger.md` 与 `_work/facts_pack.md`。因此每次进入新迭代（包括本次 WP0 及后续实现计划），DeepSeek 必须先将当前已评审通过的 v3.4.2 计划、信封、结果、台账与 v27+ 事实包写入/绑定到上述默认路径。
2. **历史隔离证明**：`plan_gate.py` 校验 `plan.md` 的实时 SHA-256 与 `mtime` 必须等于 `result.json` 的 `artifact_hash` / `artifact_mtime`，且 `facts_version` 必须等于当前 `_work/facts_pack.md` 的版本号（v27）。因此旧迭代 `R20261227-221603`（绑定 v24 事实与旧 plan 哈希）在门禁校验时必然以 exit 4（`stale/mixed evidence`）被拒绝，无法放行 v3.4.2 生产。
3. **WP0 设计评审绑定**：WP0 产物 `docs/hotpatch-v342-design.md` 经 GPT 独立设计评审通过并 `adopt` 后，其产物哈希与评审 `request_id` 留存在 `_work/gates/events.jsonl` 与 `_work/calls/` 中；后续阶段切换 `_work/plan/plan.md` 为实现调度计划并重过 `plan_gate` 时，历史 WP0 评审与采纳证据仍可完整追溯，不会被覆盖或计入实现阶段交付误判。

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
| **T-V01** | V342-01 / 门禁绑定 | 负例+正例 | 默认路径保留旧迭代 `R20261227-221603`（v24 事实）尝试过 `plan_gate.py check`；随后切换为 v3.4.2 计划 + v27 事实 + 有效 GPT 评审 | 旧记录以 exit 4 拒绝放行；绑定 v3.4.2 默认路径后 exit 0 通过 |
| **T-V02** | V342-02 / 产物绑定 | 正例+负例 | 声明多文件到同一 WP 产物 vs 单一精确路径；共享文件按序修改后校验最终哈希 | 多文件聚合路径被 `review_budget.py` 拒绝；单文件精确路径与最终哈希采纳通过 |
| **T-R1-01** | R1 / V342-07 | 正例 | Gemini 产出通过 `delivery-check`（4 项均 true，绑定当前 attempt/hash/evidence） | `review` 节点立即变为 `ready`，允许 `start` 进入 GPT 评审；GPT 通过后直接 `done`，无二次 DeepSeek 审核 |
| **T-R1-02** | R1 / V342-07 | 负例（攻击性） | `delivery-check` 传入 `findings` / `severity` / `code_review` 字段，或试图把 `delivery_check` 写入 `review` 节点 | exit 4 拒绝；`validate_result.py` 拒绝将 `delivery_check` 当作评审结论 |
| **T-R1-03** | R1 / V342-07 | 负例 | (a) 未做 `delivery-check` 直接 `start` GPT review；(b) 产物文件被修改导致哈希变化；(c) 整改后 `attempt` 递增未重新检查；(d) 旧 board 未开始 review 的任务 | 全部被 `start` 拦截（exit 4，`delivery_check_required` / `delivery_check_stale`）；旧 board 已完成或已启动的 review 保持兼容通过 |
| **T-R2-01** | R2 / V342-03 | 正例（真实受控） | 无活 hub 时清除 `ELECTRON_RUN_AS_NODE` 后台隐藏窗口启动 Antigravity，执行真实候选内开发任务（编辑文件+跑测试） | `MainWindowHandle == 0`，无人工输入，模型精确等于 `gemini-4-hydrogen-medium`，`tool_calls` 与产物哈希核验通过，`reuse_supported: false` |
| **T-R2-02** | R2 / V342-03 | 负例 | 模拟 `ELECTRON_OZONE_PLATFORM_HINT=headless`、`--no-sandbox`、CN 出口（`location_cn`）、未登录（`auth_required`）或模型不匹配 | 全部 fail-closed 阻断（非 0 退出），不产生 `ok` 证据，绝不降级到 headless 或伪造 sidecar |
| **T-R3-01** | R3 / V342-04 | 故障注入 | 分别注入：(a) 远端提交前崩溃；(b) 远端已接收但 `intent.json` 未写 `remote_session_id`；(c) 远端已 idle 但 call record 未写；(d) call record 已写但 board 未更新；(e) 并发两次执行 `recover` | (a) 安全重提；(b) 通过 `nonce` 反查找回会话不重派；(c)(d) 补写结果与 board 不重复执行；(e) 互斥锁拦截并发不重复采纳 |
| **T-R3-02** | R3 / V342-05 | 端到端 | 用户仅触发一次 `coordination({action:"workflow", op:"recover"})`：含 1 个运行中 GPT review、1 个已完成节点、1 个中断 Gemini work、1 个受 L1 阻塞节点 | 等待并取回运行中 GPT 结果、跳过已完成节点、以 Gemini 迁移重启中断节点、保留 L1 阻塞节点进度、推进新解锁的已授权节点 |
| **T-R3-03** | R3 / V342-06 | 正例+负例 | (a) Gemini 写入 WP 范围内的部分产物后中断，带 `--resume-intent` 恢复；(b) 工作区存在未知文件改动或跨 WP 冲突改动 | (a) 核对归属与 `base_head` 后保留部分成果并成功续做；(b) 以 `unknown_dirty_workspace` 阻断并完整保留现场（不 stash/覆盖） |
| **T-R4-01** | R4 / 角色边界 | 负例+正例 | 尝试将 `work`/`integrate`/rework 节点指派给 `dsh`/`deepseek` 或 `codex`/`gpt`（含传入 `--fallback-reason unavailable`）；运行 `check_rules.py` 与 `check_docs.py` | 全部被 `role_policy.py`、`orchestration.py`、`workflow.js` 拒绝；规则锚点与 `3.4.2` 文档检查全过 |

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
