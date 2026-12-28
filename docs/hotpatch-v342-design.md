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
        │       └── PASS ──► 写入待确认状态 (pending_confirm)，待证明通道清理确认后
        │                      调用 delivery-check-confirm 正式发布为 pass
        │                       │
        │                       ▼ (依赖满足且已正式发布有效 pass，review 节点立即 ready)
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
  "supervisor_session": "dsh-sup-001",
  "task_id": "v342-impl",
  "node_id": "wp1-core",
  "attempt": 1,
  "request_id": "R20261228-DC-001",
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
  "confirmed_at": "2026-12-28T20:10:01+08:00",
  "note": "4/4 delivery checks passed; ready for independent GPT review."
}
```

#### 2.2.2 允许字段、禁止字段与权限/信任边界（V342-D02 & V342-D12）

- **允许字段白名单**：`schema`、`verdict`（`"pending_confirm" | "pass" | "fail" | "aborted"`，**完全由服务端推导**）、`checked_by`（必须恒为 `"deepseek"`）、`checked_at`、`supervisor_session`（经校验的当前主管会话 ID）、`task_id`、`node_id`、`attempt`、`request_id`（本次交付检查唯一请求 ID）、`supersedes_request_id`（可选，仅当本次授权重检合法替代前序 `aborted` 记录时由服务端写入）、`artifact`、`artifact_sha256`、`commit`、`evidence_id`、`evidence_sha256`、`checks`（**必填**，必须且仅包含上述 4 个布尔键）、`note`（长度 ≤ 300 字符的简短事实说明），以及受状态约束的迁移审计字段 `confirmed_at`（仅两阶段确认发布为 `"pass"` 时允许）、`aborted_at` 与 `abort_reason`（仅 `"aborted"` 状态必填，且 `abort_reason` ≤ 120 字符）。
- **严格禁止字段黑名单**（出现任一即以 exit 4 拒绝）：
  - 评审越权字段：`findings`、`severity`、`severity_basis`、`units_confirmed`、`challenges`、`architecture_review`、`code_review`、`quality_assessment`、`review_verdict`、`origin`、`reviewer_family`；
  - 确认/证明隔离字段（严禁写入看板 `board` 或出现在 `snapshot()` 公开快照中）：`confirm_token`、`confirm_token_sha256`、`cleanup_proof`、`supervisor_proof`、`nonce`。
- **主管绑定建立与缺省拒绝（`lib/tools.js` → `lib/workflow.js` → `orchestration.py`）**：
  - **主管绑定只能由可信宿主或现有治理授权建立**：主管会话与凭据只能由可信宿主（如 DSH 宿主在插件初始化/会话创建时注入的主管身份与签名凭据）或现有治理授权（如 `authority.py` 签发的治理授权记录）建立；**普通会话调用 `coordination({action:"contract"})` 仅确认规则契约，绝不得自行绑定或取得主管身份**。
  - **全入口缺省拒绝（Fail-Closed）**：所有能写入 `delivery_check` 或生成 `verdict == "pass"` 的入口（包括 `lib/tools.js`、`lib/workflow.js` 与 `orchestration.py delivery-check`）均执行缺省拒绝——只要项目/看板的主管绑定缺失（含未绑定主管会话的旧看板）、治理凭据缺失或失效、或会话与当前绑定不匹配，**一律以 exit 4 拒绝**，绝不因看板尚无主管记录而放行。
  - **直接 CLI 信任边界与可认证实际消费者的受控宿主通道（V342-D10）**：直接运行 `python scripts/orchestration.py delivery-check` 同样受主管绑定与治理凭据约束，不再因为是直接 CLI 或看板未绑定而豁免，且任何入口均不得通过自报 `--checked-by` 或 `--verdict` 绕过服务端推导。针对现有 `lib/engine.js:68-95` 中 Windows 宿主分支（`ctx.get('subprocess').spawn`）固定配置 `stdio: { stdin: 'ignore' }` 且后备 `execFileAsync` 不支持匿名管道写入的现状，**不再使用临时文件作为证明通道**（因为同账号其他进程可能先于目标子进程读取同一文件，文件 ACL/签名/请求绑定/短有效期均无法认证实际消费者）；改为在 `WP4d`（`lib/engine.js`）中为两条 Windows 启动分支建立**可认证“实际消费者”的受控传输**：
    1. `lib/workflow.js` / `lib/engine.js` 仅在当前会话已通过可信宿主或治理授权绑定为主管时，由可信宿主侧在内存中通过 CSPRNG 生成一次性高熵 `confirm_token`（原始值仅驻留于当次受控宿主调用内存，绝不落盘或外泄），并签发绑定 `issuer`、`supervisor_session`、`project_root`、`op="delivery-check"`、`task_id`、`node_id`、**当前 `request_id`**（及 `expected_revision`）、`confirm_token_sha256 = SHA256(confirm_token)`、单次 `nonce` 与短有效期（`issued_at` / `expires_at` ≤ 60s）的证明载荷；
    2. **双分支受控传输与消费者身份认证（禁止降级到临时文件）**：
       - **后备分支（`child_process.spawn` 替换 `execFileAsync`）**：以 `stdio: ['pipe', 'pipe', 'pipe']` 启动目标 Python 子进程，仅向该子进程内核隔离的**匿名 `stdin` 管道**写入一次性证明并立即 `stdin.end()`（`orchestration.py` 通过 `--supervisor-proof-stdin` 读取）。匿名管道句柄仅由父进程与该目标子进程持有，同账号其他进程无法从文件系统或命名空间抢先读取；
       - **宿主分支（`ctx.get('subprocess').spawn`）**：`lib/engine.js` 必须通过受支持的宿主能力提供以下任一可认证边界：(a) **受控 `stdin` 管道/输入**（仅交付给该次 `spawn` 的目标子进程），或 (b) **暴露目标子进程 `handle.pid` 并配合单实例命名管道（`FILE_FLAG_FIRST_PIPE_INSTANCE`、`maxConnections = 1`）+ Windows `GetNamedPipeClientProcessId` 对端进程身份核验**（连接建立后先校验对端 PID 严格等于 `handle.pid`，非目标进程连入立即断开并拒写证明，`orchestration.py` 通过 `--supervisor-proof-pipe <pipe_name>` 读取）。**若当前公开宿主 `subprocess.spawn` 通道既不支持受控 `stdin` 也不支持 `handle.pid` 对端认证，则 `lib/engine.js` 必须直接缺省拒绝（返回 `proof_channel_unavailable`），严禁降级到临时文件**；
       - 两条分支在 `argv`、工具响应、日志、`stderr` 与收据中**严禁泄露任何可复用证明或签名载荷**；
    3. **服务端校验与原子单次消费**：`orchestration.py delivery-check` 仅从受控 `stdin`（`--supervisor-proof-stdin`）或经对端 PID 认证的命名管道（`--supervisor-proof-pipe`）读取证明载荷，校验可信签发签名与 `supervisor_session` / `project_root` / `op` / `task_id` / `node_id` / **当前 `request_id`** / 短有效期绑定，并在项目锁或 `O_CREAT | O_EXCL` 一次性标记 `_work/gates/nonces/<nonce>.used` 下**原子消费 `nonce`**，防止并发与重放；由于非授权进程无法接入匿名 `stdin` 管道且在命名管道侧会被 `GetNamedPipeClientProcessId != handle.pid` 拒写，即使同账号非授权进程先到也无法取得证明或消费 `nonce`；
    4. **清理成功证明、两阶段待确认发布与快照隔离（V342-D11 & V342-D12）**：由于 `scripts/orchestration.py` 在子进程返回前即落盘看板与收据，而 `lib/engine.js` 的通道关闭/资源清理在 `finally` 中执行，**禁止在证明通道清理成功被服务端认证前发布有效 `pass`**：
       - **是否要求确认由服务端决定**：`orchestration.py delivery-check` 不信任调用方通过 CLI 开关自行豁免确认，而是根据可信签名证明中的 `channel_mode` / `requires_cleanup_confirm` 与通道类型由服务端裁决：凡经 `lib/engine.js` 受控桥接或使用外部命名管道（`--supervisor-proof-pipe`）的调用，**服务端强制要求两阶段确认**；
       - **第一阶段（`pending_confirm`）与确认令牌安全交接**：四项检查与证明核验通过后，服务端校验 `supervisor_proof` 中携带的 `confirm_token_sha256`（若要求两阶段确认但缺失或格式非法，**直接以 exit 4 `confirm_token_missing` 缺省拒绝**，不写入 `pending_confirm`），随后向看板写入**合法但不可用于派发、不可被 GPT 启动门消费的待确认记录** `verdict: "pending_confirm"`（绑定 `task_id` / `node_id` / `attempt` / `request_id`），此时 `_delivery_check_valid()` 返回 `false`，`review` 节点保持 `ready: false`（`blocked_reason: "delivery_check_pending_confirm"`），`run_gpt.py` 与 `orchestration.py start` 均拒绝启动 GPT。**服务端第一阶段仅将 `confirm_token_sha256` 与待确认绑定状态（`task_id`、`node_id`、`attempt`、`request_id`、`pending_revision`）写入独立内部门禁存储 `_work/gates/delivery_confirm/<task_id>__<node_id>__a<attempt>.json`；原始 `confirm_token` 仅保存在获授权的宿主侧当次调用内存中，绝不写入 `board` 节点、公开快照、`argv`、工具响应、日志、`stderr`、收据或异常诊断输出；`orchestration.py snapshot()` 公开看板快照绝不包含任何确认令牌或清理证明材料**；
       - **第二阶段（`delivery-check-confirm` 校验原始令牌与可信清理成功证明）**：仅当 `lib/engine.js` 在 `finally` 中确认所有证明通道资源（命名管道/匿名 `stdin` 句柄）清理与释放全部成功后，可信宿主从其当次调用内存中取出原始 `confirm_token`（若宿主侧令牌不可得或已丢失，**缺省拒绝确认并触发作废，严禁降级放行**），签发绑定 **`op="delivery-check-confirm"`、`supervisor_session`、`project_root`、`task_id`、`node_id`、`attempt`、`request_id`、`pending_revision`（待确认看板版本号）、原始 `confirm_token` 及 `cleanup_status="cleaned"`** 的清理成功证明（`cleanup_proof`，附单次 `cleanup_nonce` 与短有效期），再经一条**新的消费者可认证受控通道**（匿名 `stdin` 管道或 `GetNamedPipeClientProcessId == handle.pid` 认证的单实例命名管道）提交至 `orchestration.py delivery-check-confirm`。服务端核验主管身份、清理证明签名与全部绑定字段一致，校验 **`SHA256(cleanup_proof.confirm_token) == 隔离门禁记录.confirm_token_sha256`**，并原子消费 `cleanup_nonce` 与销毁隔离门禁记录后，才将 `pending_confirm` 原子提升为正式生效的 `verdict: "pass"`（记录 `confirmed_at`）并推进 `review` 就绪；**清理前确认、清理失败后确认、令牌不可得/不匹配、重放旧 `cleanup_proof` 或缺少/错绑清理证明一律以 exit 4 拒绝**；
       - **作废路径（`delivery-check-abort`）**：若通道创建失败、认证失败、令牌不可得或清理失败（`proof_cleanup_failed`），绝不调用 `delivery-check-confirm`，而由授权主管/宿主调用 `orchestration.py delivery-check-abort`（校验主管身份、`expected_revision` 与绑定 `request_id`）将 `pending_confirm` 原子迁移为 `verdict: "aborted"`（写入 `aborted_at` 与 `abort_reason`，并销毁隔离门禁记录），确保看板无有效 `pass` 且 GPT 无法启动；作废记录作为审计依据保留（后续授权重检时归档至 `delivery_check_history` / `events.jsonl` 并由新记录通过 `supersedes_request_id` 关联，不覆盖旧审计）；
       - **免确认直接调用路径的清理前置验证**：任何不走两阶段确认的合规直接调用，必须同时满足 (a) 服务端从可信签名证明中确认 `requires_cleanup_confirm == false`（严禁用于 `--supervisor-proof-pipe` 等外部管道模式），且 (b) `orchestration.py` 在写入 `pass` 前实地验证证明通道已完成清理与关闭（如 `--supervisor-proof-stdin` 为匿名管道/流且已读至 `EOF` 并关闭句柄，且不存在与该 `request_id`/`nonce` 关联的残留命名管道或临时文件）；**无法向服务端证明通道已完成清理的直接调用一律以 exit 4 拒绝，不得写入 `pass`**。

#### 2.2.3 `delivery_check` 状态结构、合法迁移与统一严格校验（V342-D12）

- **一致的记录结构**：`pending_confirm`、`pass`、`fail`、`aborted` 共用同一份 `node["delivery_check"]` 字段白名单与黑名单（见 2.2.2），状态差异仅体现在 `verdict` 枚举与受控迁移字段：
  - `pending_confirm`：`checks` 全为 `true`，含 `request_id`，不含 `confirmed_at` / `aborted_at` / `abort_reason`；
  - `pass`：`checks` 全为 `true`，不含 `aborted_at` / `abort_reason`（经两阶段确认发布的附 `confirmed_at`）；
  - `fail`：`checks` 至少一项为 `false`，不含 `confirmed_at` / `aborted_at` / `abort_reason`；
  - `aborted`：含 `aborted_at` 与 `abort_reason`，不含 `confirmed_at`。
- **合法状态迁移矩阵与入口条件**：
  - `delivery-check` 允许的入口状态：仅当工作节点 `node["status"] == "review"` 且当前 `node["delivery_check"]` 为 `null` **或** `verdict == "aborted"`（授权重检）时允许进入；
  1. `null`（或 `rework` 重做清空后） → `pending_confirm`：仅经授权 `delivery-check`、携带有效 `confirm_token_sha256` 且 4 项核验全为 `true`（服务端裁定需确认）；
  2. `null` → `pass`：仅经授权免确认直接 `delivery-check` 且 4 项核验全为 `true` 并验证通道已清理；
  3. `null` → `fail`：仅经授权 `delivery-check` 且核验未全通过（工作节点同步退回 `rework`）；
  4. `pending_confirm` → `pass`：仅经授权 `delivery-check-confirm` 且可信 `cleanup_proof`（含原始 `confirm_token` 与 `confirm_token_sha256` 匹配）、`cleanup_nonce` 与隔离门禁记录全部核验通过；
  5. `pending_confirm` → `aborted`：仅经授权 `delivery-check-abort`（如清理失败或令牌不可得），保留 `aborted` 审计记录并销毁隔离门禁记录；
  6. `aborted` → `pending_confirm` / `pass` / `fail`（**授权重检迁移**）：通道恢复后，授权主管/宿主可重新执行 `delivery-check` 为当前检查建立合法新记录——必须使用**全新 `request_id`（不得等于旧作废 `request_id`）、全新单次 `nonce`（及新 `confirm_token_sha256`）**，并重新核对当前 `attempt`、磁盘实时 `artifact_sha256`、`commit`、`evidence_sha256` 与 4 项 `checks`。服务端将旧 `aborted` 记录归档保留至只读审计历史（`node["delivery_check_history"]` 与 `events.jsonl`），并在新 `delivery_check` 记录写入 `supersedes_request_id`，**绝不覆盖旧审计、绝不直接复用旧 `pass`/旧确认材料/旧 `nonce`**；`start` 与 `run_gpt.py` 仍只在当前有效 `pass` 后放行；
  7. **禁止迁移**（全部以 exit 4 拒绝）：`pending_confirm` 不经授权确认与清理证明直接变为 `pass`；`aborted` 不可经 `delivery-check-confirm` 直接复活为 `pass`（旧确认材料与旧 `pending_confirm` 均不可复活为 `pass`）；`pending_confirm` 不可在未作废/未确认前被另一 `delivery-check` 静默覆盖；普通读取/派发/人工改写均不得修改 `delivery_check`。
- **统一严格不变量校验（`_validate_invariants()`）**：所有变更操作共用同一套 `_validate_invariants()`，同时验证：第一阶段写入 `pending_confirm` 可合法保存并通过严格白名单校验、在 `pending_confirm` 与 `aborted` 状态下绝对不可用于派发 GPT（`_delivery_check_valid()` 返回 `false`），且 `pending_confirm` 只能经授权 `delivery-check-confirm` 或 `delivery-check-abort` 迁移。
  - **不可伪造与隔离**：`validate_result.py` 与 `review_budget.py adopt` 永远不读取 `delivery_check` 作为评审记录；`review` 节点的 `assignee` 仍强制要求 `family != producer_family`（即 GPT/`codex`），DeepSeek 永远无法成为 `review` 节点 owner。

### 2.3 服务端推导通过、版本绑定与 GPT 串联门禁（V342-D02 & V342-D03）

1. **服务端推导 `verdict`（禁止独立 `--verdict` 覆写）**：
   - `delivery-check` **不接受独立的 `--verdict` 覆写**（若传入 `--verdict` 与四项检查及服务端核验结果不一致，直接 exit 4 `verdict_mismatch` 拒绝）；`--checks-json` 为**必填参数**且必须包含全部 4 个布尔键。
   - **唯一通过条件**：服务端实时核对 (a) `node["status"] == "review"` 且 `node["result"]` 有效；(b) 磁盘 `artifact` 实时 `sha256` 与 `node["result"]` / 声明一致；(c) 存在**适用于当前工作包的实际验证证据**；(d) `checks` 中四项全部为 `true`。**仅当 (a)–(d) 全部满足时**：是否需要两阶段确认由服务端依据可信证明通道类型裁决——受控桥接或外部管道模式先写入不可派发的 `verdict = "pending_confirm"`（确认材料存于隔离门禁文件，不进入看板快照），待可信宿主出具清理成功证明后再由 `delivery-check-confirm` 正式发布 `verdict = "pass"`；仅当服务端确认属免确认直接调用且已实地验证证明通道完成清理关闭时，才可直写 `pass`；若任一检查项为 `false`，服务端生成 `verdict = "fail"` 并将工作节点退回 `rework`。缺检查项、无适用证据、通道未清理或越权会话一律 exit 4 拒绝。
2. **适用验证证据的定义**：
   - 必须提供磁盘可核验的 `evidence_id` 与 `evidence_sha256`（实时计算比对）：
     - 含测试/代码变更的工作包：须为对应当前 `work_package` / `artifact` / `commit` 的 `test_evidence.py` 收据或实际测试执行记录；
     - 纯文档/设计/静态配置等无测试日志的工作包：必须提交**实际存在的替代验证证据**（如绑定当前 `artifact_sha256` 与 `status == "ok"` 的生产调用记录 `_work/calls/<request_id>.json`，或 `check_docs.py` / `check_rules.py` / `plan_gate.py` 的实际校验输出文件及哈希）。**严禁仅凭口头/参数声明“无测试日志”而跳过证据核验**。
3. **四重版本绑定与全链路贯通（`delivery_check` → `run_gpt.py` → `review` 回写）**：
   - `delivery_check` 绑定：`task_id` + `node_id` + `attempt` + `artifact` 实时 `artifact_sha256` + `commit` + `evidence_id`/`evidence_sha256`。
   - **GPT 信封与 `run_gpt.py` 派发校验（V342-D03）**：GPT `review` 信封（`--envelope`）须携带该交付的 `artifact_sha256`、`evidence_sha256` 与看板节点绑定（`board_task` / `board_node` / `attempt` / `produce_request_id`）；`run_gpt.py --role review` 在实际派发 Codex 前，必须核验对应看板工作节点持有有效且未失效的 `delivery_check == "pass"`，且信封中的产物哈希、证据哈希与磁盘实时一致，否则拒绝启动 GPT。
   - **看板结论回写校验与服务端推导（`orchestration.py:968-999`，V342-D03）**：
     - `orchestration.py review` 回写结论时，**禁止调用方独立给定 `--verdict` 决定通过与否**（若传入 `--verdict` 与服务端推导结果不一致直接 exit 4 拒绝）；
     - 必须强制消费 `--request-id <gpt_call_id>` 对应的独立 GPT 调用记录（`_work/calls/<gpt_call_id>.json`），核验：(a) `task_owner == "gpt"`、`role == "review"`、`status == "ok"`；(b) 该调用产出**通过 `validate_result.py` 校验的 schema-valid 结构化评审结果**及其**信封绑定**；(c) 精确核对看板节点（`board_task` / `board_node`）、**当前 `attempt` 与原生产请求（`produce_request_id`）**，以及 `artifact_hash` / `evidence_sha256` 与 `producer["delivery_check"]` 及磁盘实时文件一致（防止旧 `attempt` 沿用同哈希顶替）；
     - **基于 `assets/result.schema.json` 的可执行结论推导规则（V342-D03）**：`assets/result.schema.json` 不包含 `verdict` 字段，其 `findings[].severity` 合法枚举仅为 `high`、`medium`、`low`、`notice`，且可附带 `challenges[]`。服务端必须结合**经绑定且 schema-valid 的评审结果**与**可信关闭记录**（如当前评审对应 ledger/closure 记录中的 `closed_finding_ids`），按既有门禁（对齐 `scripts/plan_gate.py:234-258`）计算未关闭阻塞项 `open_items`：
       1. `findings` 中所有 `severity in ("high", "medium")` 且缺少非空 `id` 或其 `id` 不在可信关闭记录中的条目；
       2. `challenges` 中所有缺少非空 `id`（`prior_id`）或其绑定实例 `C-<request_id>-<prior_id>` 不在可信关闭记录中的条目；
       3. `low` 与 `notice` 级别不构成阻塞项。
       **仅当 `open_items` 为空（无未关闭 `high`、无未关闭 `medium` 且无未关闭 `challenge`）时，服务端才推导 `verdict = "pass"`**；只要 `open_items` 非空，即使 GPT 调用本身 `status == "ok"`，也必须推导为 `verdict = "fail"`（退回 Gemini `rework`）。缺结果绑定、缺当前 `attempt`/原生产请求匹配或任一核对不匹配一律以 exit 4 拒绝。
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
  - `MUTATING_OPS` 新增 `"delivery-check"`、`"delivery-check-confirm"`、`"delivery-check-abort"`；
  - 新增 CLI 子命令 `delivery-check --project <dir> --task <id> --node <id> --artifact <path> --commit <sha> --evidence-id <id> --evidence-sha256 <sha> --checks-json <file|json> --supervisor-session <sid> (--supervisor-proof-stdin | --supervisor-proof-pipe <pipe_name>) [--note <str>] --expected-revision <n> --receipts <path>`（主管证明仅经受控 `stdin` 或经对端 PID 认证的命名管道读入，不进入普通 `argv`/日志/收据；校验可信签发、会话+项目+操作+节点+当前 `request_id` 绑定与短有效期，并原子消费一次性 `nonce` 防竞争/重放；**是否进入 `pending_confirm` 由服务端依据可信证明通道类型裁决**，两阶段模式下强制校验 `confirm_token_sha256` 并将待确认绑定信息与 `confirm_token_sha256` 写入隔离目录 `_work/gates/delivery_confirm/`，绝不写入 `board` 或 `snapshot()`；支持从 `aborted` 授权重检迁移：归档旧 `aborted` 记录到 `delivery_check_history`/`events.jsonl` 并写入 `supersedes_request_id`；免确认直接调用须在写 `pass` 前验证通道已关闭清理）；
  - 新增 `delivery-check-confirm`（经受控通道读入可信宿主出具的 `cleanup_proof`，核验主管授权、清理状态 `cleaned`、当前 `node_id`/`attempt`/`request_id`/`pending_revision`、原始 `confirm_token` 与门禁 `confirm_token_sha256` 一致性及单次 `cleanup_nonce` 后，将 `pending_confirm` 原子提升为正式 `verdict = "pass"` 并记录 `confirmed_at`）与 `delivery-check-abort`（校验主管授权、`expected_revision` 与 `request_id` 后，将 `pending_confirm` 原子迁移为 `verdict = "aborted"` 并记录 `aborted_at`/`abort_reason`，销毁隔离门禁记录）；
  - `review` 回写操作强制 `--request-id <gpt_call_id>`，校验 schema-valid 结构化评审结果、信封绑定、看板节点、当前 `attempt`、原生产请求及产物/证据哈希，并结合可信关闭记录按未关闭 `high`/`medium` 及未关闭 `challenges` 推导 `pass`/`fail`（禁止调用方独立给 verdict）；
  - `_ready_condition()` 与 `start` 校验 `_delivery_check_valid(root, producer)`（`pending_confirm` 与 `aborted` 一律视为无效，`ready: false`），`snapshot()` 公开看板快照绝不输出任何确认令牌或清理证明字段；
  - `_validate_invariants()` 使用同一严格白名单校验 `delivery_check`（允许 `verdict in {"pending_confirm", "pass", "fail", "aborted"}` 与对应状态审计字段，禁止评审黑名单字段与令牌/证明字段，并强制校验状态迁移合法性与 `pending_confirm`/`aborted` 不可派发不变量）。
- **`scripts/run_gpt.py`**：
  - `--role review` 派发受看板管辖的交付物时，校验关联工作节点已正式发布 `delivery_check.verdict == "pass"`（`pending_confirm` 或已作废均拒绝）且 `envelope`（含 `board_task` / `board_node` / `attempt` / `produce_request_id`）/ 磁盘产物哈希 / 证据哈希一致。
- **`lib/tools.js`、`lib/workflow.js` & `lib/engine.js`（V342-D10 & V342-D11）**：
  - `lib/tools.js` 仅允许可信宿主或治理授权建立主管绑定（`contract` 仅确认契约不授予主管身份）；`TOOL_PARAMETERS.properties.op.enum` 新增 `'delivery-check'`；新增参数 `evidence_id`、`evidence_sha256`、`checks`（必填 4 项布尔对象）；
  - `lib/engine.js`（`PythonEngine`）新增可认证实际消费者的受控证明通道：后备分支改用 `child_process.spawn` 匿名 `stdin` 管道（`stdio: ['pipe', 'pipe', 'pipe']`）交付证明；宿主 `subprocess.spawn` 分支要求受支持的受控 `stdin` 或 `handle.pid` + 单实例命名管道 `GetNamedPipeClientProcessId` 对端 PID 认证，**无法建立边界时直接拒绝（`proof_channel_unavailable`），严禁降级到临时文件**；宿主侧在内存生成高熵一次性 `confirm_token`，第一阶段仅将其 `confirm_token_sha256` 随 `supervisor_proof` 提交，且在 `finally` 确认清理完成后从内存取出原始 `confirm_token` 签发绑定当前节点/`attempt`/`request_id`/`pending_revision` 的 `cleanup_proof` 经新受控通道提交 `delivery-check-confirm`，清理失败或令牌不可得则返回 `proof_cleanup_failed` / `confirm_token_unavailable` 并触发 `delivery-check-abort` 且全程零泄露；
  - `lib/workflow.js` 桥接 `delivery-check` 时在宿主内存中生成 `confirm_token` 并将其 `confirm_token_sha256` 随绑定可信签发、会话/项目/操作/节点/**当前 `request_id`**、通道模式（由服务端裁决需两阶段确认）、单次 `nonce` 与短有效期的主管证明载荷交由 `lib/engine.js` 受控通道传递，清理确认后由宿主内存取出原始 `confirm_token` 签入 `cleanup_proof` 经受控通道自动执行 `delivery-check-confirm`（清理失败或令牌不可得则执行 `delivery-check-abort`），绝不将凭据、确认令牌或清理证明拼接进 `argv`、工具响应、日志、收据、公开快照或异常/启动失败诊断输出中（也不透传独立 `--verdict`）。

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

1. **优先复用已有健康 Hub，启动锁内联合核对进程、安装/Profile 与 Hub 状态（V342-D07）**：
   - 修正 `scripts/antigravity_local.py:209-248` 的 `discover_runtime()`：现有实现将解析/进程/版本/端口/时效异常汇总后统一抛出 `not_running`，导致混杂或无效 hub 仍可能触发自动启动。
   - 改造后必须在**跨进程启动互斥锁（`launch.lock`）**内同时核对三项事实：**(a) 目标应用进程**（`Antigravity.exe` 与 `language_server.exe`）、**(b) 安装版本与 profile/`app_root` 身份**、**(c) `daemon/hub_*.json` 状态**，明确区分三类状态：
     - **真正无活实例（`not_running`）**：**同时满足**“无匹配当前安装与 `app_root` 的存活 `Antigravity.exe`/`language_server.exe` 进程”且“无有效 hub（hub 文件不存在或对应 PID 均已退出）”。**仅此情况允许触发一次受控冷启动**；
     - **启动中实例（`starting`）**：检测到匹配当前安装与 `app_root` 的存活 `Antigravity.exe`（外部已启动或正在启动）但 `daemon/hub_*.json` 尚未生成时，**严禁再次启动新实例**，进入有界等待轮询（最多 30s）直至有效 hub 出现（超时仍未生成或出现异常则阻断）；
     - **存在无效/无法验证实例（`instance_invalid`）**：存在异常 hub（文件名端口与 `httpPort` 不一致、非 `language_server.exe`、版本不匹配、存活 PID 端口不匹配、reparse 链异常或时间错位）或无法验证身份的冲突进程时，`discover_runtime()` **必须保留并直接抛出 `instance_invalid`**，不得折叠为 `not_running`。
   - 先调用 `discover_runtime()` + `startup_check()` + `client.handshake()`；若已有活实例且认证、出口（非 CN）均健康，直接复用，不重复启动进程。
2. **受控自动后台启动（`ensure_background_runtime()`）**：
   - 获取跨进程启动互斥锁 `launch.lock` 后，按上述三项联合核对再次确认仍为 `not_running` 后方可执行**唯一一次**冷启动（并发请求在锁内等待首次启动完成并直接复用生成的健康 hub，确保并发真正冷启动仅拉起一次）；若状态为 `starting` 则等待而不重复启动，若为 `location_cn`、`egress_unverified`、`auth_required` 或 `instance_invalid` 则**立即阻断**。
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
    ├── <node_id>.intent.json               # 当前最新尝试的持久化派发意图
    └── history/                            # 已证实终结的旧意图归档（保留审计与关联）
        └── <request_id>.intent.json
```

#### `<node_id>.intent.json` 核心字段（区分 `attempt` 与 `request_id`，V342-D04）

| 字段 | 说明 |
|---|---|
| `schema` | `1` |
| `intent_id` | 唯一意图 ID（如 `I20261228-wp1-a1`） |
| `task_id` / `node_id` / `attempt` | 绑定的看板任务、节点与工作节点轮次（`rework` 递增 `attempt`；同轮中断后重启保持原 `attempt`） |
| `owner` | 合法责任模型（`"gemini"` 或 `"gpt"`，与 `node.assignee` 一致） |
| `lane` / `model` / `effort` | 精确通道与解析型号 |
| `request_id` / `binding_nonce` | **单次实际派发调用**的唯一请求 ID 与全局唯一 nonce（同时注入远端 prompt trailer 与 title） |
| `supersedes_intent_id` / `supersedes_request_id` | 若为整改重提或确认中断后迁移的新请求，关联被替代的旧意图与旧 `request_id` |
| `termination_proof` | 按通道绑定到旧 `request_id`（及 `binding_nonce` / `remote_session_id`）的远端终结证据：`never_sent`、`remote_terminated` 或 `remote_cancelled_confirmed`；**看板 `rework` 或本地进程退出仅触发核查，不是终结证明** |
| `phase` | `"claimed"` → `"submitting"` → `"dispatched"` → `"completed"` → `"recorded"` \| `"interrupted"` \| `"failed"` \| `"blocked"` |
| `remote_session_id` | GPT 为 `thread_id`，Gemini 为 `conversation_id`（获取后立即原子落盘） |
| `rollout_path` / `rollout_offset` | **GPT 当前 turn 专属边界**（继承 `run_gpt.py:727-745` 行边界字节偏移，避免将复用线程上的历史 turn 当成本轮证据，V342-D04） |
| `base_head` / `allowed_paths` | 派发时的基线 git HEAD 与允许写入的产物路径范围 |
| `checkpoint_files` / `known_partial_files` | 可归属于原 `owner` + `attempt` 的可信检查点与核对确认后的部分产物清单（路径 + SHA-256） |
| `call_record_path` | 关联的 `_work/calls/<request_id>.json` 路径 |
| `error_code` / `blocked_reason` | 阻塞或失败时的机器可读原因 |
| `updated_at` | ISO-8601 更新时间 |

**共享认领协议（首次派发、整改重提、中断迁移统一执行）**：
`run_gemini.py`、`run_gpt.py` 与 `recovery.py` 共享同一套原子认领协议：
1. 获取 `<node_id>.lock`；
2. 检查现有 `intent.json`：
   - **区分触发核查与远端终结证明**：看板进入 `rework`（或 `fail`）或本地进程退出**仅允许发起重试核查，绝不构成远端终结证明**；
   - **按通道定义的旧 `request_id` 终结证据**（必须绑定旧 `request_id` / `binding_nonce` / `remote_session_id`）：
     - **从未发送（`never_sent`）**：`phase == "claimed"` 且 `remote_session_id == null`（提交前崩溃，未发出远端请求）；
     - **Gemini 通道（Antigravity `ConversationService`）**：仅当 `GetConversation(remote_session_id)` 明确返回**已确认终态**时方可认定终结：
       - `RUN_STATE_CANCELLED` → `remote_cancelled_confirmed`（调用 `CancelCascadeSteps(remote_session_id)` 后必须再次 `GetConversation` 确认状态已变为 `RUN_STATE_CANCELLED`，**绝不将 `RUN_STATE_CANCELLING` 或其他模糊非运行状态判为取消完成**）；
       - `RUN_STATE_IDLE` → **仅当**绑定旧 `binding_nonce` 的 `transcript_full.jsonl` 通过 `parse_transcript_full(..., nonce=old_binding_nonce)` 完整落稳验证时，方认定为 `remote_terminated`（若返回 `incomplete` 表示结果尚未落稳，必须继续轮询/保持对账，**严禁**归档或重提）；
       - `RUN_STATE_FAILED` → `remote_terminated`（仅限通道明确返回该 `runState`，通用 RPC/网络/超时错误不构成终结）。
     - **GPT 通道（Codex）**：仅当 `remote_session_id`（`thread_id`）与 `rollout_path` 已确定、在 `>= rollout_offset` 处出现绑定本轮 `binding_nonce` / 当前 turn 的明确终结事件（`turn.completed` / `turn.failed` / `turn.aborted` / 终态 `error`）**且**关联本地 `codex` 进程已退出时，方认定为 `remote_terminated`；**由于 Codex 无权威“未受理”查询接口，若 `phase == "submitting"` 无句柄且有界对账在 `~/.codex/sessions` 中未查到匹配 `binding_nonce` 记录（对账超时无记录），绝不判定为未受理或 `never_sent`，必须保持 `blocked`（`ambiguous_submission`），严禁归档或重提**；
   - **未证实终结一律阻断**：若旧远端仍处于运行中（`RUN_STATE_RUNNING`、关联 `codex` 进程仍存活或未见终结事件）、取消进行中（`RUN_STATE_CANCELLING`）、结果尚未落稳（`RUN_STATE_IDLE` 但 transcript `incomplete`）、通道返回通用错误（`unreachable` / RPC 异常）或**有界对账查询无匹配记录（含 Codex 对账超时无记录）**，**即使看板已进入 `rework` 或本地进程已退出，也继续保持对账或严格阻断**，绝不归档或重提；
   - **仅当已证实旧 `request_id` 为 `never_sent`、`remote_terminated` 或 `remote_cancelled_confirmed` 时**，方可在锁内将旧 `intent.json` 原子归档至 `history/<old_request_id>.intent.json`，并创建新 `intent_id` + 新 `request_id`（写入 `supersedes_intent_id`、`supersedes_request_id` 与 `termination_proof`）；
3. 先原子写入 `phase = "claimed"`（此时尚未发起任何远端请求，**可证明尚未发送**）；
4. 若复用 GPT 线程，在锁内记录 `rollout_path` 与行边界 `rollout_offset`；
5. 紧接着在发起远端创建/进程调用前原子更新 `phase = "submitting"`；
6. 获得远端会话 ID 后立即原子更新 `remote_session_id` 与 `phase = "dispatched"`。

### 4.2 覆盖五大崩溃窗口的对账状态机（V342-04）

每次恢复执行前，对所有未终结节点严格区分**“可证明尚未发送”**与**“可能已发送”**，按以下确定性对账规则处理：

| 崩溃窗口 / 现场特征 | 判定状态 | 确定性恢复动作 | 幂等与防重保证 |
|---|---|---|---|
| **窗口 1a：远端提交前崩溃（可证明尚未发送）**<br>`phase == "claimed"` 且 `remote_session_id == null` | `interrupted`（可证明未提交） | 安全接管该意图，保留原 `attempt` 与原 `owner`，通过共享认领协议重新提交 | 尚未进入 `submitting`，远端零请求，绝无重复计费 |
| **窗口 1b：提交通道中崩溃（可能已发送，本地无句柄）**<br>`phase == "submitting"` 且 `remote_session_id == null` | `reconciling` / `blocked`（**可能已发送**） | **绝不因列表/查询暂未发现而重提**！先按 `binding_nonce`、`request_id` 与 GPT `rollout_offset` 之后的新增行进行有界对账轮询（等待列表/rollout 落盘延迟）；若仍未获得唯一远端运行或终结证据（含 Codex 对账超时无记录），转入 `blocked`（`ambiguous_submission`）并上报，禁止归档或自动重提 | 严禁在结果不明或无权威否定接口时重提，彻底杜绝列表延迟、对账超时或连接中断导致的重复执行/计费/写入 |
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
     5. **续做前后可信快照与完整写入范围核验（修复仅检查 `git status --porcelain` 与声明产物的缺陷，V342-D05）**：
        - **续做前基线快照**：记录 `pre_head = git rev-parse HEAD`、工作区与暂存区状态（`git status --porcelain=v1 -uall` + `git diff HEAD`）、`known_partial_files` 哈希快照，以及授权范围内须监控的被忽略路径（如 `.gitignore` 覆盖的 `_work/` 受治理监控路径）的基线文件清单与 SHA-256 快照；
        - **续做后完整差异来源核对**：
          1. **HEAD 移动与逐提交范围核对**：对比 `post_head = git rev-parse HEAD` 与 `pre_head`：
             - 若本次续做**无提交授权**：**直接拒绝任何 `HEAD` 移动**（只要 `post_head != pre_head` 立即判定为 `scope_violation`）；
             - 若本次续做**允许提交**且 `post_head != pre_head`：先验证基线与新 `HEAD` 的历史关系（`git merge-base --is-ancestor <pre_head> <post_head>`，拒绝任何历史改写/回退/非快进移动），再**逐提交核对授权路径**（通过 `git rev-list <pre_head>..<post_head>` 遍历每个新增提交并执行 `git diff-tree --no-commit-id --name-status -r -m --root <commit>`），确保**每一中间提交的每一条改动路径**均落在 `allowed_paths` 内；**绝不可仅用 `git diff --name-status <pre_head>..<post_head>` 比较两端点树**（防止中间提交越界修改后在后续提交恢复原样而被漏检）；
          2. **暂存、工作区与未跟踪文件核对**：通过 `git status --porcelain=v1 -uall` 与 `git diff --cached --name-status` 核对全部已暂存、未暂存、未跟踪、重命名与删除路径；
          3. **授权范围内须监控的忽略路径核对**：通过 `git status --ignored --porcelain=v1` 及对比续做前忽略路径 SHA-256 快照，检出被忽略路径（如 `_work/`）上的未经授权新增、修改或删除；
          4. **范围合规才生成成功证据**：仅当上述全部差异来源均确认落在 `allowed_paths` 与授权范围内后，才允许生成 `status == "ok"` 的成功证据与 `runner_binding`；任何范围违规立即以非 0 退出并标记 `scope_violation`。
     6. **归属不明或冲突阻断**：若存在 `HEAD != base_head`、任何越界改动、缺少可信归属证据、同路径外部修改、或冲突标记（`UU`/`AA`），**立即阻断**（`exit 4`, `unknown_dirty_workspace` / `ambiguous_dirty_attribution`），**绝不执行 `git checkout`、`git reset` 或 `git stash`**，完整保留现场供用户排查。

### 4.5 一次“继续”的公开受控入口、宿主交接与调度闭环（V342-05 & V342-D06）

#### 4.5.1 公开受控入口、宿主交接与结束条件

在 DSH 宿主工具 `coordination` 中扩展 `workflow` 的公开受控操作 `op: "recover"`（同时提供 CLI `python scripts/recovery.py recover --project <dir> [--task <id>] [--json]`），并持久化恢复进度（`<project>/_work/dispatch/<task_id>/recover_state.json`）：

- **工具调用 Schema（`lib/tools.js`）**：
  - `action: "workflow"`, `op: "recover"`
  - 可选参数：`project`（默认当前工程）、`task`（指定单个 `task_id`，省略则扫描当前项目所有未交付活跃 board）
- **状态交接、暂时等待与真正终止条件（`status` 字段，V342-D06）**：
  - `"needs_delivery_check"`：存在已产出待检工作节点（`pending_checks` 列表）。DeepSeek 宿主在**同一用户轮次**内对这些节点执行 `coordination({action: "workflow", op: "delivery-check", ...})`，随后**立即再次调用 `op: "recover"`** 继续推进依赖它的 GPT `review` 节点与后续解锁分支；
  - `"progressed"`：本轮已推进新节点或尚有可继续推进的已就绪分支；
  - `"waiting_in_flight"`：**暂时等待（非终态）**——当前无立即可执行或待 `delivery-check` 的节点，但**仍有需要收取或回写结果的受控在途（`running`）任务，无论其是否有下游依赖**（既包括会解锁后续依赖的任务，也包括无后继的最后一个评审或收尾节点）。不得在此状态下直接返回 `completed` 或 `blocked`；约定由**同一主管轮次继续受控监听等待**（或受控后台机制在结果到达后重新进入调度），一旦在途任务完成即自动收取结果、回写看板并推进新解锁任务（或完成收尾），**用户无需再发第二条“继续”指令**；
  - `"completed"` / `"blocked"`：**真正终止条件**——仅当所有活跃分支均已交付（`completed`），或剩余未交付节点全部处于明确 `blocked`（且**不存在任何仍需收取或回写结果的受控在途任务**；若等待超时仍未完成则持久化 `recover_state.json` 并报超时阻塞），才返回终态并由 DeepSeek 向用户一次汇报。
  - 为防止异常循环，单次用户“继续”轮次内宿主交接设置安全上限（如 `max_handoffs = max(8, len(nodes) * 2)`）。
- **返回值 Schema**：
  ```json
  {
    "ok": true,
    "code": 0,
    "op": "recover",
    "status": "needs_delivery_check | progressed | waiting_in_flight | completed | blocked",
    "recovered_tasks": ["v342-impl"],
    "pending_checks": [{"task_id": "...", "node_id": "...", "artifact": "..."}],
    "in_flight_nodes": [{"task_id": "...", "node_id": "...", "owner": "gpt", "unlocks": ["..."]}],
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
     - 若解锁的是待检查的 `review` 前置工作节点，返回 `status: "needs_delivery_check"` 与 `pending_checks`，由 DeepSeek 在**同一用户轮次**完成轻量 `delivery-check` 后再次调用 `op: "recover"`，进而立即派发就绪的 GPT `review` 节点（受 `review_budget` 与 `authority.py guard` 约束），直至多级依赖全部推进到稳定态（`completed` / `blocked`）；
     - 若当前已无就绪节点，但**仍有受控在途任务需要收取或回写结果（无论其是否有下游依赖）**，返回 `status: "waiting_in_flight"`，由同一主管轮次继续监听等待直至该在途任务完成并自动收取结果、回写看板及推进新解锁任务（或无后继时直接结束流程）。
   - **阶段 C（局部阻塞不拖垮全局）**：若某分支因缺少 L1/L2 授权（`authority.py guard` 拒绝）、配额耗尽、或存在 `unknown` 状态/未知脏文件而阻塞，**保留该节点原 owner 与当前进度**并写入 `blocked` 列表，同时继续推进其他依赖就绪且已获授权的分支。
3. 当且仅当 `recover` 返回真正终态（`completed` / `blocked`，且无任何仍需收取或回写结果的受控在途任务）后，DeepSeek 将完整结构化结果向用户一次汇报（含已恢复、已新推进与被阻塞项）。

---

## 5. 接口与实现清单

### 5.1 建议后续实现工作包（WP）规划（V342-02 & V342-D08）

为严格满足 `gate_common.parse_table`、`authority.py:1586-1593` 与 `review_budget.py:289-301` 的精确表头及 ID 解析（必须包含 `id`、`output`、`DoD`，`id` **禁止使用任何 Markdown 加粗/反引号装饰**，每个 `output` 仅对应**单一精确文件路径**，且 `deps` 仅引用本表已定义精确 ID 或明确阶段门禁 `WP0`），WP0 之后的编码、测试与契约/文档迁移拆分为以下按依赖顺序执行的单文件 WP（**全部由 Gemini 生产**）：

| id | output | owner | deps | DoD |
|---|---|---|---|---|
| WP1a | `scripts/role_policy.py` | Gemini | WP0 | 收紧 `PRODUCTION_OWNERS=("gemini",)`，移除 DeepSeek 生产/整改/回退权限，新增 `deepseek_production_forbidden`，保留 `FALLBACK_REASONS` 仅作审计 |
| WP1b | `scripts/model_config.py` | Gemini | WP1a | 收紧 `model_profiles["deepseek"]` 为纯主管（`production_share=0.0`），`ROLE_LANES["produce"]=("gemini",)`、`ROLE_LANES["vision"]=("gemini",)` |
| WP1c | `scripts/model_route.py` | Gemini | WP1b | 阻塞旧配置/显式 pin/fallback 将 `produce` 路由到 `dsh`；Gemini 不可用时保持原 owner 并报错阻塞 |
| WP1d | `scripts/models.py` | Gemini | WP1c | 移除 L2105 lead 生产分支，任何 `dsh` 生产/fallback 请求一律 `policy_denied` 拒绝 |
| WP1e | `scripts/orchestration.py` | Gemini | WP1a | 新增 `delivery-check`（受控 `stdin`/对端 PID 认证管道读入证明、可信签发与 `request_id` 绑定、原子单次 `nonce` 消费、服务端裁决两阶段 `pending_confirm` 及隔离门禁存储）、`delivery-check-confirm`（校验可信宿主 `cleanup_proof` 与全量绑定后发布 `pass`）/`delivery-check-abort`（授权作废为 `aborted`）、`snapshot()` 令牌/证明隔离、统一 `_validate_invariants()` 状态与字段白名单校验、4 重绑定与失效、review 回写校验 schema-valid 结果与信封绑定并推导 verdict、紧缩 `legacy_exempt`、禁止 DeepSeek/GPT 拥有 `work`/`integrate` |
| WP1f | `scripts/agent_sessions.py` | Gemini | WP1a | `task_owner_for` 禁止 `produce` 回退 `deepseek`；新增恢复上下文胶囊生成辅助 |
| WP2a | `scripts/antigravity_local.py` | Gemini | WP0 | 启动锁内联合核对进程、安装/profile 与 hub 状态，区分 `not_running`/`starting`/`instance_invalid`；新增 `ensure_background_runtime()`（清理 `ELECTRON_RUN_AS_NODE`、隐藏窗口、禁 `--no-sandbox`/headless）、`--status` 与 `nonce` 反查 |
| WP2b | `scripts/run_gemini.py` | Gemini | WP1f, WP2a | 接入自动后台启动、共享认领意图落盘与归档替代、可信检查点与前后完整范围核对（含 HEAD/暂存/未跟踪/忽略路径）、真实受控任务验收 |
| WP2c | `scripts/run_gpt.py` | Gemini | WP1e, WP1f | 更新 R4 提示词；`--role review` 校验 `delivery_check` 与信封绑定；接入共享认领意图与 `rollout_offset` 当前 turn 边界 |
| WP3 | `scripts/recovery.py` | Gemini | WP1e, WP2b, WP2c | 新增中断恢复引擎：区分可证明未发送与可能已发送、归档终结意图与关联新请求、可信检查点归属核对、`waiting_in_flight` 监听续推与非阻塞局部推进 |
| WP4d | `lib/engine.js` | Gemini | WP1e | 新增可认证实际消费者的受控证明通道：后备分支改用 `child_process.spawn` 匿名 `stdin` 管道；宿主 `subprocess.spawn` 分支要求受支持 `stdin` 或 `handle.pid` + 单实例命名管道 `GetNamedPipeClientProcessId` 核验，无法建立时缺省拒绝且严禁降级临时文件；`finally` 清理成功后签发绑定节点/`attempt`/`request_id`/`pending_revision`/`confirm_token` 的 `cleanup_proof`，清理失败按失败闭合且零泄露 |
| WP4a | `lib/workflow.js` | Gemini | WP1e, WP3, WP4d | 桥接 `delivery-check`（经 `lib/engine.js` 受控通道传递证明，由服务端裁决两阶段确认，清理确认后经受控通道提交 `cleanup_proof` 执行 `delivery-check-confirm`，清理失败执行 `delivery-check-abort`）与 `recover`；`assertAssignmentAllowed` 禁止 DeepSeek 承担 `work`/`integrate` |
| WP4b | `lib/tools.js` | Gemini | WP4a | 仅允许可信宿主/治理授权建立主管绑定（`contract` 不授主管权）；更新 `coordination` 描述与 schema（新增 `delivery-check`、`recover` 及对应参数） |
| WP4c | `scripts/review_budget.py` | Gemini | WP1e | 实现当前迭代与同迭代替代关系证据选择（保留被替代/旧迭代审计记录但不计入当前交付），及阶段切换后按冻结 WP0 请求/哈希/评审/采纳验证 |
| WP5a-1 | `assets/rule-parent-v341.json` | Gemini | WP1a | 固定受信任父快照（由已批准的 v3.4.1/v3.4.0 规则快照生成） |
| WP5a-2 | `assets/rule-baseline.v341.sha256` | Gemini | WP5a-1 | 记录并锁定受信任父基线 `rule-parent-v341.json` 的 SHA-256 摘要 |
| WP5a-3 | `assets/rule-amendments.v342.json` | Gemini | WP5a-2 | 定义 v3.4.2 仅允许修订规则 `[1, 9, 11, 17, 21, 25]`，其余规则哈希与父基线 100% 一致 |
| WP5a-4 | `assets/rule-amendment-approval.v342.md` | Gemini | WP5a-3 | 归档引用 `_work/governance/approvals/v342-role-supervisor-request.md` 的规则修订审批说明 |
| WP5a-5 | `scripts/check_rules.py` | Gemini | WP5a-4 | 同步 Python 端规则与父基线锚点校验，验证拒绝未经批准的规则改动 |
| WP5a-6 | `lib/contract.js` | Gemini | WP5a-4 | 同步 JS 端规则与父基线锚点校验，验证拒绝未经批准的规则改动 |
| WP5b-1 | `SKILL.md` | Gemini | WP5a-5, WP5a-6 | 同步 40 条规则正文 `[1, 9, 11, 17, 21, 25]` 与 `3.4.2` 纯主管角色边界 |
| WP5b-2 | `lib/rules.md` | Gemini | WP5b-1 | 同步插件内规则正文与 v3.4.2 锚点 |
| WP5b-3 | `lib/rule-manifest.json` | Gemini | WP5b-2 | 更新规则清单摘要与 v3.4.2 契约哈希 |
| WP5b-4 | `README.md` | Gemini | WP5b-3 | 更新角色矩阵、`delivery-check` / `recover` 命令说明与版本文档 |
| WP5b-5 | `package.json` | Gemini | WP5b-4 | 更新版本号至 `3.4.2` 与相关元数据（**严禁修改 `docs/hotpatch-v342-design.md`**） |
| WP6-1 | `scripts/selftest_hotpatch.py` | Gemini | WP1d, WP1e, WP1f, WP2b, WP2c, WP3, WP4a, WP4b, WP4c, WP5b-5 | 覆盖 R1–R4、路由边界、轻量检查、后台失败闭合与交付门回归的 Python 自测 |
| WP6-2 | `scripts/selftest_gemini.py` | Gemini | WP2b, WP5b-5 | 覆盖 Gemini 隐藏窗口后台启动、精确模型与真实受控任务验收测试 |
| WP6-3 | `tests/v342_recovery.test.mjs` | Gemini | WP3, WP4b | 覆盖 5 类崩溃窗口、列表延迟/断连/旧 turn、多级解锁与最后在途延迟续推、可信检查点与完整范围核对 |
| WP6-4 | `tests/workflow.test.mjs` | Gemini | WP4a | 覆盖 `delivery-check`、`recover` 桥接与纯主管分配拒绝逻辑 |
| WP6-5 | `tests/tools.test.mjs` | Gemini | WP4b | 覆盖主管会话凭据校验、未绑定/非主管先确认契约拒绝与 `coordination` 工具 schema |
| WP6-6 | `tests/contract.test.mjs` | Gemini | WP5a-5, WP5a-6, WP5b-3 | 验证 Python 与 JS 双端规则校验均拒绝未经批准的规则改动及版本号一致性 |
| WP6-7 | `tests/engine.test.mjs` | Gemini | WP4d | 覆盖 Windows 宿主 `subprocess.spawn` 与 `child_process.spawn` 分支的受控证明通道：合法主管通过、宿主通道不支持受控传输时缺省拒绝不降级临时文件、同账号非授权进程先到/竞争无法取得证明或消费 `nonce`（不产生通过记录、不启动 GPT）、过期/错绑定/重放拒绝、Python 已成功但宿主清理失败的端到端负例（看板无有效 `pass`、GPT 无法启动）及零泄露 |

> **实施计划表生成前置校验（V342-D08）**：将上述 WP 表写入实施计划 `_work/plan/plan.md` 后，必须使用现有 `gate_common.parse_table()` 与 `review_budget._plan_work_packages()` 双入口实测解析全部 32 行 `id` 与 `output` 路径，并执行**依赖完整性校验**（每条 `deps` 项必须为本表已定义精确 `id` 或已冻结阶段门禁 `WP0`）与**有向无环图（DAG）无环校验**。

### 5.2 门禁、历史证据隔离与 WP0 跨阶段绑定（V342-01 & V342-D09）

为确保 v3.4.2 的计划门与交付门既不会被旧迭代（如 v3.5.0 / `candidate-v35` / `R20261227-221603`）记录误放行，也不会在切换至实施计划后丢失 WP0 验证：

1. **计划门默认路径强绑定**：`plan_gate.py check`、`run_gpt.py`、`run_gemini.py` 默认读取 `<project>/_work/plan/plan.md`、`_work/plan/env_plan.yaml`、`_work/plan/result.json`、`_work/plan/review_ledger.md` 与 `_work/facts_pack.md`。`plan_gate.py` 校验 `plan.md` 实时 SHA-256/`mtime` 与 `facts_version`（v27+），旧迭代 `R20261227-221603`（v24 事实与旧 plan 哈希）必然以 exit 4 拒绝。
2. **交付门（`review_budget.py deliver`）当前迭代与同迭代重提证据选择（V342-D09）**：
   - **保留历史审计记录**：`_work/calls/` 与 `_work/gates/events.jsonl` 中的旧迭代记录（包括指向 `candidate-v35` 的成功生产调用）及同迭代内被替代的旧尝试记录**完整保留、绝不删除或改写**；
   - **迭代作用域过滤**：`review_budget.py deliver`（L352-384, L471-485）依据当前活跃迭代元数据（`iteration_id`、`target.root`、`started_at` 及 `produce_artifact` 归属工作树）过滤，凡指向非当前工作树（如 `candidate-v35`）的历史记录仅保留审计不计入当前交付门集合；
   - **同迭代内重提产物的当前交付尝试与可审计替代关系**：当同一迭代内同一 WP 存在多次 `status == "ok"` 的生产提交（例如 `R20261228-WP0-001`、`R20261228-WP0-002` 与后续被采纳请求）时，由独立评审与 `events.jsonl` 中的 `adopt` 采纳记录确定该 WP **唯一的当前交付尝试（`current_request_id`）**，并在事件/索引中记录可审计替代关系（`superseded_by` / `supersedes`）。**被替代的调用保留历史审计但不计入当前交付证据集合**（不因旧修订哈希已过时而阻断交付）；**当前有效交付尝试**仍须 100% 通过完整磁盘哈希、独立 GPT 评审与采纳门禁。
3. **阶段切换后的 WP0 跨阶段绑定与冻结（V342-D09）**：
   - 当 `_work/plan/plan.md` 从阶段 0 设计计划切换为实施调度计划（含 `WP1a..WP6-6`）后，阶段交接记录（如 `_work/plan/wp0_handoff.json` 或 `events.jsonl` 冻结事件）**明确冻结唯一被采纳的 WP0 生产请求 ID**（`frozen_wp0_request_id`）及其 `produce_artifact_hash`、绑定该哈希的独立 GPT 评审与 `adopt`（`decision == "adopted"`）记录；
   - 实施阶段交付门仅对该被冻结的 WP0 请求执行完整哈希、评审与采纳四重校验，被替代的早期 WP0 调用（如 `R20261228-WP0-001` / `R20261228-WP0-002`）保留历史但不再参与当前交付门哈希比对；若冻结请求对应的 `docs/hotpatch-v342-design.md` 哈希漂移或缺少采纳记录，则交付门阻断。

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
| **T-V01** | V342-01 / V342-D09 / 门禁与交付门回归 | 负例+正例 | 默认路径保留旧迭代 `R20261227-221603`（v24 事实）过 `plan_gate.py`；混合 `candidate-v35` 历史调用 + **同迭代两次 WP0 提交（`R20261228-WP0-001` / `R20261228-WP0-002` 与最新被采纳冻结 WP0 请求）** + 切换至实施计划后的实现调用执行 `review_budget.py deliver` | 旧计划记录以 exit 4 拒绝；`deliver` 保留历史审计但不计入 `candidate-v35` 与被替代的旧 WP0 调用，且在切换至实施计划后按冻结的 WP0 生产请求/哈希/评审/采纳记录正确验证 WP0 |
| **T-V02** | V342-02 / V342-D08 / 产物与双端契约 | 正例+负例 | 声明多文件到同一 WP 产物 vs 单一精确路径；用 `gate_common.parse_table` 与 `review_budget` 解析入口校验 WP 表（含 Markdown 装饰 ID、未定义依赖 `WP1-WP5`/`WP5`、依赖环负例）；在 Python 与 JS 双端尝试未批准规则改动 | 多文件聚合路径、装饰性 ID、未定义依赖及依赖环均被拒绝；精确无装饰单文件表与最终哈希采纳通过；双端均拒绝未批准规则改动 |
| **T-R1-01** | R1 / V342-07 / V342-D02 / D03 | 正例 | 可信宿主/治理授权建立主管绑定后，提交 4 项均为 true 的 `--checks-json` 及有效磁盘证据，服务端推导 `pass` 并绑定信封与 GPT 调用记录、由已验证结构化评审结果推导并回写 `review` | `review` 节点立即就绪，`run_gpt.py` 与 `orchestration.py review` 核验绑定后 `done`，无二次 DeepSeek 审核 |
| **T-R1-02** | R1 / V342-07 / V342-D02 / D10 / D11 / D12 | 负例（攻击性+脱敏）+正例（通道+状态迁移） | (a) **未绑定主管会话的旧看板**直接执行 `delivery-check`；(b) **非主管普通会话先调用 `contract` 确认契约后再尝试 `delivery-check`**；(c) 不可信签发/过期/跨项目或会话/`request_id`/节点不匹配、重放 `nonce`、缺少检查项/证据；(d) `--verdict` 不一致或传入评审字段；(e) **合法宿主 `host -> Python` 两阶段令牌交接与确认正例**：可信宿主内存生成 `confirm_token`，第一阶段经 `lib/workflow.js` → `lib/engine.js` 受控通道（后备 `child_process.spawn` 匿名 `stdin` 管道，以及宿主 `subprocess.spawn` 受控 `stdin` 或 `handle.pid` + `GetNamedPipeClientProcessId` 命名管道）提交 `confirm_token_sha256` 写入 `pending_confirm`，`finally` 清理成功后宿主从内存取出原始 `confirm_token` 签入 `cleanup_proof` 经受控通道提交 `delivery-check-confirm` 发布 `pass`；(f) **同账号非授权进程先到/抢先连接命名管道或试图消费证明**、宿主通道不支持消费者认证时试图降级临时文件；(g) **Python `delivery-check` 核验已成功（写入 `pending_confirm`），但宿主/`engine.js` `finally` 清理失败（`proof_cleanup_failed`）的端到端负例**；(h) **清理前确认**（通道未清理即调用 `delivery-check-confirm` 或缺少 `cleanup_proof`）；(i) **清理失败后确认**（清理失败后仍试图调用 `delivery-check-confirm` 或提交错绑节点/`attempt`/`request_id`/`pending_revision`/`confirm_token` 的证明）；(j) **无可信清理依据的直接调用**（直接调用试图免确认写 `pass` 但使用外部管道或无法验证通道已清理）；(k) **同一严格 `_validate_invariants()` 与 `snapshot()` 隔离验证**：验证 `pending_confirm` 可合法保存、不可用于派发（`start`/`run_gpt.py` 拒绝）、`confirm_token`/`confirm_token_sha256`/`cleanup_proof` 不进入 `snapshot()`/`board`/`argv`/工具响应/日志/收据；(l) **令牌不可得缺省拒绝与重放负例**：第一阶段缺 `confirm_token_sha256`、第二阶段宿主侧丢失原始 `confirm_token`、或重放已消费的 `confirm_token`/`cleanup_proof`；(m) **`aborted` 后合法重检正例**：`aborted` → 重新执行 `delivery-check`（新 `request_id`、新 `nonce`、新 `confirm_token_sha256`，保留旧 `aborted` 审计历史并写入 `supersedes_request_id`）→ `pending_confirm` → `delivery-check-confirm` → `pass`（及重检未全通过 → `fail`），随后 `start` 放行 GPT；(n) **旧确认材料/旧 `pending_confirm` 复活负例**：试图对 `aborted` 直接调用 `delivery-check-confirm`，或在新 `pending_confirm` 上复用旧 `confirm_token`/旧 `cleanup_proof`/旧 `request_id`/旧 `nonce` 发布 `pass` | (a)–(d) 全部以 exit 4 拒绝（`contract` 不授予主管身份）；`validate_result.py` 拒绝将 `delivery_check` 当作评审结论；(e) 合法宿主通过受控通道完成两阶段令牌交接、`cleanup_proof` 校验后正式发布 `pass` 且 `nonce`/`cleanup_nonce` 立即失效，令牌不进入看板、`snapshot()`、工具响应、`argv`、日志或收据；(f) 同账号非授权进程先到被对端 PID 认证拒写/无法接入匿名 `stdin`，无法消费 `nonce`、无法写入通过记录且无法启动 GPT，宿主不支持时直接 `proof_channel_unavailable` 拒绝不降级；(g) 清理失败触发 `delivery-check-abort` 写入 `aborted`，看板无任何有效 `pass`，`review` 节点不就绪且 `run_gpt.py`/`start` 均无法启动 GPT；(h)(i)(j)(l)(n) 全部以 exit 4 拒绝，**均不得发布 `pass`、复活旧确认材料或启动 GPT**；(k) 同一严格 `_validate_invariants()` 接受合法 `pending_confirm`/`pass`/`fail`/`aborted` 并阻断越权迁移与字段污染，全链路诊断与公开快照零泄露；(m) `aborted` 后合法重检保留旧审计历史并生成新 `pending_confirm`，最终仅在当前有效 `pass` 后由 `start` 放行 GPT |
| **T-R1-03** | R1 / V342-07 / V342-D03 | 负例+回归 | (a) 未做 `delivery-check` 直接 `start` 或 `run_gpt.py --role review`；(b) **仅含未关闭 `medium` finding（无 `high`）**；(c) **仅含未关闭 `challenge`（`C-<request_id>-<prior_id>` 未关闭，无 `high`/`medium`）**；(d) **无阻塞项回归（空列表、或仅 `low`/`notice`、或 `high`/`medium`/`challenge` 均已在可信关闭记录中关闭）**；(e) **旧 `attempt` 沿用同一 `artifact_sha256`/`evidence_sha256` 试图回写当前 `attempt`**；(f) **缺少 schema-valid 结果或信封/原生产请求绑定**；(g) 无切换前 GPT 调用/收据的旧 board 试图走 `legacy_exempt` | (b)(c) 均按既有门禁推导为 `fail`（退回 `rework`，绝不置 `done`）；(d) 推导为 `pass`（`done`）；(a)(e)(f)(g) 全部以 exit 4 拒绝；仅带切换前有效调用与收据的旧已完结/已启动评审保持兼容 |
| **T-R2-01** | R2 / V342-03 | 正例（真实受控） | 无活实例时清除 `ELECTRON_RUN_AS_NODE` 后台隐藏窗口启动 Antigravity，执行真实候选内开发任务（编辑文件+跑测试） | `MainWindowHandle == 0`，无人工输入，模型精确等于 `gemini-4-hydrogen-medium`，`tool_calls` 与产物哈希核验通过，`reuse_supported: false` |
| **T-R2-02** | R2 / V342-03 / V342-D07 | 负例+并发 | 模拟：(a) `headless` / `--no-sandbox` / `location_cn` / `auth_required` / 模型不匹配；(b) **外部已启动 `Antigravity.exe` 但 hub 尚未生成**；(c) 混杂或无效 hub（`instance_invalid` 不折叠为 `not_running`）；(d) **并发真正冷启动**；(e) 运行中出现交互窗口或授权失效 | 外部已启动但无 hub 时等待而不重复启动（超时阻断）；并发真正冷启动在锁内仅执行一次启动；异常场景全部 fail-closed 阻断 |
| **T-R3-01** | R3 / V342-04 / V342-D04 | 故障注入 | 分别注入：(a) `claimed` 提交前崩溃；(b) `submitting` 连接中断或列表/rollout 延迟；(c) 复用 GPT 线程且 `rollout_offset` 前已有旧 turn；(d) **已证实旧远端终结后的整改重提**（归档旧意图创建新 `request_id`）；(e) **已确认中断后迁移**（保留 `supersedes_*`）；(f) **看板已进入 `rework`（或本地进程退出）但旧远端仍活跃时试图重提**；(g) 并发两次 `recover`；(h) **取消未完成**（Gemini `CancelCascadeSteps` 后仍为 `RUN_STATE_CANCELLING`，或 `RUN_STATE_IDLE` 但 `transcript_full.jsonl` 尚未落稳返回 `incomplete`）；(i) **Codex 对账超时无记录**（`phase == "submitting"` 无句柄，有界查询 `~/.codex/sessions` 超时仍无匹配 `binding_nonce` 记录）；(j) 通道返回通用错误/RPC 超时 | (a) 安全重提；(b)(f)(h)(i)(j) 严格保持对账或阻断（`rework`/本地退出/取消进行中/结果未落稳/通用错误/Codex 对账超时无记录均不作终结证明，**不得归档旧意图、不得重提新请求**）；(c) 仅检查 `>= rollout_offset`；(d)(e) 归档旧意图并关联新请求；(g) 互斥锁拦截并发 |
| **T-R3-02** | R3 / V342-05 / V342-D06 | 端到端 | 用户发一次“继续”触发 `recover`：(a) 多级解锁链（A→review→B→review）、1 个慢分支、1 个已完结、1 个中断 Gemini work、1 个 L1 阻塞；(b) **仅剩最后一个无下游依赖的在途任务（如最终 `review`/收尾节点）延迟完成** | 慢分支不阻塞就绪分支；(b) 即使无下游依赖，只要仍需收取或回写结果也保持 `waiting_in_flight` 并在同轮等待，任务延迟完成后自动收取结果、回写并结束流程（`completed`），无需第二条用户“继续” |
| **T-R3-03** | R3 / V342-06 / V342-D05 | 正例+负例 | (a) 带可信检查点与 `--resume-intent` 续做部分产物；(b) 同路径存在外部修改；(c) **无提交授权时移动 `HEAD` 或允许提交时中间提交越界修改但后续提交恢复原样（最终树看似干净）**；(d) **被忽略路径（如 `_work/` 受监控路径）被越界改动**；(e) 无归属检查点或部分产物被重命名/删除 | (a) 核对前后完整快照、历史关系与逐提交路径后成功续做；(b)(c)(d)(e) 全部阻断（`scope_violation` / `unknown_dirty_workspace`），绝不生成成功证据并保留现场 |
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

### GPT 独立设计评审意见（V342-D01 ～ V342-D12）关闭索引

| Finding ID | 问题主题 | 本设计文档关闭位置 |
|---|---|---|
| **V342-D01** | Gemini 唯一生产者的路由与模型元数据约束（`model_config.py`/`model_route.py`/`models.py`） | 第 **1.2.2** 节第 5 条、第 **5.1** 节（`WP1b`–`WP1d`）、第 **6.1** 节 `T-R4-01` |
| **V342-D02** | 轻量交付检查的可信宿主/治理授权绑定、缺省拒绝、CLI 信任边界与未绑定/非主管负例 | 第 **2.2.2** 节、第 **2.3** 节（第 1–2 条）、第 **2.5** 节、第 **6.1** 节 `T-R1-01` / `T-R1-02` |
| **V342-D03** | 基于 `assets/result.schema.json` 的可执行结论推导（未关闭 `high`/`medium` 及 `challenges` 阻塞，保留 `attempt`/原生产请求校验） | 第 **2.3** 节（第 3–4 条）、第 **2.4** 节、第 **2.5** 节、第 **6.1** 节 `T-R1-03` |
| **V342-D04** | 按通道绑定旧 `request_id` 的远端终结证据（看板 `rework`/本地退出仅触发核查，未证实终结一律阻断） | 第 **4.1** 节（含 `history/` 与共享认领协议）、第 **4.2** 节、第 **6.1** 节 `T-R3-01` |
| **V342-D05** | 无提交授权直接拒绝 `HEAD` 移动；允许提交时先验历史关系再逐提交核对授权路径（覆盖中间提交越界后恢复） | 第 **4.4** 节（第 5 条）、第 **6.1** 节 `T-R3-03` |
| **V342-D06** | 只要仍有受控在途任务需收取或回写结果（无论有无下游依赖）即保持 `waiting_in_flight` 等待并自动收尾 | 第 **4.5.1** 节、第 **4.5.2** 节、第 **6.1** 节 `T-R3-02` |
| **V342-D07** | 启动锁内联合核对目标进程、安装/profile 与 hub 状态（`not_running`/`starting`/`instance_invalid`）、并发冷启动仅一次 | 第 **3.2** 节（第 1–2 条）、第 **6.1** 节 `T-R2-02` |
| **V342-D08** | 无 Markdown 装饰的精确 WP ID、已定义依赖与阶段门禁展开、`gate_common.parse_table` 与 `review_budget` 双入口及 DAG 无环校验 | 第 **5.1** 节、第 **6.1** 节 `T-V02` |
| **V342-D09** | 同迭代重提产物的当前交付尝试与可审计替代关系、阶段交接冻结 WP0 请求及 `R20261228-WP0-001/002` 切换回归 | 第 **5.1** 节（`WP4c`）、第 **5.2** 节（第 2–3 条）、第 **6.1** 节 `T-V01` |
| **V342-D10** | 两条 Windows 启动分支均采用可认证实际消费者的受控传输（后备 `child_process.spawn` 匿名 `stdin` 管道；宿主 `subprocess.spawn` 受控 `stdin` 或 `handle.pid` + `GetNamedPipeClientProcessId` 命名管道），无法建立边界时缺省拒绝不降级临时文件，含同账号非授权进程先到负例 | 第 **2.2.2** 节、第 **2.5** 节、第 **5.1** 节（`WP1e`/`WP4d`/`WP4a`/`WP6-7`）、第 **6.1** 节 `T-R1-02` |
| **V342-D11** | 两阶段确认令牌生成、安全交接与可信清理证明（宿主内存生成 CSPRNG `confirm_token`，第一阶段经受控通道提交 `confirm_token_sha256` 存隔离门禁，第二阶段清理成功后由宿主内存签入 `cleanup_proof` 经受控通道交接核验；令牌不可得缺省拒绝，零泄露与防重放） | 第 **2.1** 节、第 **2.2.2** 节（第 1、4 条）、第 **2.3** 节（第 1 条）、第 **2.5** 节、第 **5.1** 节（`WP1e`/`WP4d`/`WP4a`）、第 **6.1** 节 `T-R1-02` |
| **V342-D12** | `pending_confirm`/`pass`/`fail`/`aborted` 统一记录结构、合法状态迁移（含 `aborted` 后保留旧审计并使用新 `request_id`/`nonce` 授权重检、`supersedes_request_id` 关联、禁止旧确认材料复活）、隔离 `snapshot()` 与统一严格 `_validate_invariants()` | 第 **2.2.1** 节、第 **2.2.2** 节、第 **2.2.3** 节、第 **2.5** 节、第 **5.1** 节（`WP1e`）、第 **6.1** 节 `T-R1-02` |
