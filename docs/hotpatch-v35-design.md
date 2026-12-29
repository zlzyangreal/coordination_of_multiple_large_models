# 多模型协调插件 v3.4.1 热补丁候选设计文档

> **[历史归档说明]**：本文档为**历史 v3.4.1 设计，已被 v3.4.2 取代**（现行设计请参见 [`docs/hotpatch-v342-design.md`](./hotpatch-v342-design.md)）。以下正文完整保留历史设计原貌，仅供审计与溯源参考。

> **Work Package**: WP0（技术研究与候选方案设计）  
> **Target Workspace**: `D:\deepseek_workspace\coordination_of_multiple_large_models-candidate-v35`（`iteration/v3.4.1`，基于 `v3.4.0`）  
> **Author Role**: Gemini（主生产工程师 + 技术研究与方案设计工程师，`gemini-4-hydrogen-medium`）  
> **Baseline Facts**: `_work/facts_pack.md`（v24）& `_work/governance/approvals/user-hotpatch-20261227.md`

---

## English Abstract

This document presents the candidate design for the **v3.4.1 hotpatch** of `coordination_of_multiple_large_models`, addressing seven user-mandated requirements: (1) strict role separation across DeepSeek (execution supervisor & specialist/integration producer), Gemini (primary producer & researcher/designer), and GPT (independent supervisor & strategic advisor), with producer-owned remediation; (2) per-model isolated context workspaces (`_work/agents/<model>/`) and persistent session management via `scripts/agent_sessions.py`, supporting Codex `exec resume` for GPT (with closed `--new-session-reason` allowlist and ephemeral `--probe`) while honestly recording `reuse_supported: false` with context-capsule injection for local Antigravity 2.43.1 Gemini; (3) workspace-scoped persistent authorization (`-a never` + `--sandbox read-only` for GPT review while keeping GPT `produce` policy-denied, pre-execution `authority.py guard` and `workspace-write` for policy-allowed producers, and explicit reporting of Antigravity's app-owned permission boundary); (4) pre-call and post-call exact model verification against platform-reported models (uniquely bound current-turn `turn_context.model` for Codex, all nonce-bound `PLANNER_RESPONSE.model` steps for Antigravity) with fail-closed enforcement; (5) board-level rework ownership locks (`status == "rework"` or `attempt > 1`) and audited `--fallback-reason` transitions in `scripts/role_policy.py` and `scripts/orchestration.py`; (6) resolution of the Codex 0.180 alpha strict-schema rejection on `_runner_meta` in `scripts/schema_for_codex.py` without relaxing local validation; and (7) a positive/negative test matrix, explicit platform limitations, hard WP0-before-WP1–WP4 dispatch gating, and local-candidate-only delivery boundaries.

---

## 1. 用户热补丁 7 项需求与三角色职责

### 1.1 七项核心需求映射

根据用户热补丁授权（`user-hotpatch-20261227.md`）与 `facts_pack.md`（v24），v3.4.1 热补丁需落地的七项核心需求如下：

| 编号 | 需求主题 | 核心要求 | 目标落点 |
|---|---|---|---|
| R1 | 三角色职责边界 | 明确 DeepSeek / Gemini / GPT / 人类职责，不越权、不侵占生产/评审角色 | `SKILL.md`、`run_gpt.py`、`run_gemini.py`、`orchestration.py` |
| R2 | 谁生产、谁整改 | Gemini 产出经 GPT 评审后的缺陷必须由 Gemini 整改并复审；DeepSeek 在 Gemini 可用期间不得接管整改；GPT 永不整改 | `orchestration.py`、调度与返工流程 |
| R3 | 独立模型上下文目录与持久化会话 | 在 `_work/agents/<model>/` 建立独立上下文区（不复制代码库），优先复用会话，受限平台如实记录限制并注入上下文胶囊 | `scripts/agent_sessions.py`、`run_gpt.py`、`run_gemini.py` |
| R4 | 工作区级持续授权 | 一次性授予当前工作区职责所需权限，优先平台持续授权（如 GPT `-a never`），不绕过系统安全限制与 L1/L2 审批 | `run_gpt.py`、`run_gemini.py`、`authority.py` |
| R5 | 调用前后精确型号校验 | 调用前解析精确 Model ID / effort / 可用状态；调用后核验平台实际报告型号，不一致 fail-closed，不静默切换 | `run_gpt.py`、`run_gemini.py`、`antigravity_local.py` |
| R6 | 归属 / 返工 Board 策略 | `rework` 节点无允许原因不得改派；记录原因枚举与审计历史；禁止 GPT 成为生产/整改 owner；不弱化现有门禁 | `scripts/orchestration.py`、`lib/workflow.js` |
| R7 | 平台问题修复与诚实边界 | 修复 `schema_for_codex.py` 在 Codex 0.180 alpha 下因 `_runner_meta` 缺少 `properties` 被拒的问题；如实报告未支持能力 | `scripts/schema_for_codex.py`、设计文档与测试矩阵 |

### 1.2 三角色职责与协作原则

| 角色 | 默认模型 | 主责 | 辅责与边界 |
|---|---|---|---|
| **DeepSeek** | `V4.1 Flash`（复杂任务可开 Thinking） | 执行主管（需求、路线、计划、拆解、调度、配额、进度、整改组织、集成、交付汇总） | 专项开发与集成工程师（算法、复杂逻辑、底层/工具脚本、小模块、接口适配）；遇 Gemini/GPT 职责优先调用对应模型；**Gemini 可用期间不接管 Gemini 的整改** |
| **Gemini** | `4 Hydrogen`（默认 `gemini-4-hydrogen-medium`） | 主生产工程师（核心功能开发/重构、单测/功能/回归测试、调试修复、**自身成果整改**） | 技术研究与方案设计工程师（技术搜索/文档调研、代码库分析、选型、候选设计文档）；不承担 `plan` / `review` / `plan-review` |
| **GPT** | `6.2 Sol`（默认 `gpt-6.2-sol` Medium） | 独立监工（关键代码/架构/安全/质量审查、测试与验收证据复核、整改复审、验收评估） | 战略顾问（技术方向、可行性/风险评估、方案独立评审）；**不制定计划、不默认生产、永不接管整改** |
| **Human** | — | 项目所有者 | 保留目标、硬约束、范围、授权、重大变更（L1/L2）、发版、推送与最终验收审批权 |

**回退例外原则**：仅当责任模型出现**不可用**（`unavailable`）、**额度不足**（`quota_exhausted`）或**多次执行失败**（`repeated_failure`）三项法定原因之一时，才允许按回退机制重分配给符合角色约束的其他生产 owner，并必须在 Board 与调用记录中登记原因与审计历史；**无论任何原因，GPT/`codex` 都不得成为生产或整改节点 owner**。

### 1.3 插件硬约束 vs 调度/评审语义边界

为避免“用提示词替代门禁”或“宣称无法做到的全局强控”（符合 `SKILL.md` 规则 38），明确划分以下边界：

1. **可由插件/脚本硬约束（Code-Enforced）**：
   - **通道与角色硬隔离**：`run_gpt.py` 拒绝 `plan`/`produce`；`run_gemini.py` 拒绝 `plan`/`review`/`plan-review`；`models.py` 拒绝 `dsh:*` 及 HTTP 保护家族（`openai`/`deepseek`/`google`）。
   - **独立性门禁**：`families.py`、`eligibility.py`、`plan_gate.py`、`orchestration.py` 强制评审者与产出者家族不同，且未知家族不算独立。
   - **计划与授权门禁**：`plan_gate.py`、`authority.py guard`、`workspace_guard`（根目录/磁盘/commit 一致性）以及生产前后干净工作区与 `scope_violation`（git diff 越界）检查。
   - **返工归属锁与 GPT 禁令**：`role_policy.py` 与 `orchestration.py` 强制对 `status == "rework"` 或 `attempt > 1` 的工作节点改派必须携带 `--fallback-reason` 合法原因枚举（仅 `unavailable` / `quota_exhausted` / `repeated_failure`）并写入审计历史、保留原生产者；无论何种原因，均禁止 `codex` 成为 `work`/`integrate` 或整改节点 owner。
   - **型号前后校验与严格 Schema 派生**：runner 在调用前后校验型号并 fail-closed；`schema_for_codex.py` 派生符合 API 严格模式的输出契约。
2. **依赖调度/评审与人类治理的语义边界（Semantic / Governance-Dependent）**：
   - **宿主越权代写**：DSH 宿主会话自身拥有文件系统/终端工具（规则 38：宿主工具与非协作调用在插件控制路径之外），插件无法从 OS 层阻止 DeepSeek 在 Gemini 可用时直接修改业务代码；该边界依赖 `orchestration.py` 节点归属、commit/receipt 审计、GPT 独立评审及人类监督。
   - **需求拆分合理性与变相重提**：DeepSeek 是否优先调度 Gemini/GPT、是否把已拒绝方向换个表述重提（paraphrase），无法由静态规则完全判定，需依赖 `authority.py` 决策报告、GPT 独立评审与人类 L1/L2 裁决。
   - **Antigravity 内部工具权限**：桌面 App 自身控制其工具执行权限，插件仅做启动预检与事后产物/diff 核验，不声明 OS 级隔离。

---

## 2. 现状与方案：独立模型上下文目录与持久化会话

### 2.1 独立模型上下文目录设计（`scripts/agent_sessions.py`）

新增公共模块 `scripts/agent_sessions.py`，在 `<project>/_work/agents/<model>/`（首期核心目录为 `_work/agents/gpt/` 与 `_work/agents/gemini/`）维护各模型的独立上下文工作区与会话状态，**不复制代码库**：

```text
<project>/_work/agents/
├── gpt/
│   ├── workspace.json    # 工作区身份绑定、角色定位、共享代码库策略、隔离模式
│   ├── session.json      # 持久化 thread_id、模型/档位绑定、复用状态、重建原因与历史
│   └── context.md        # 上下文胶囊（目标、facts_version、关键约束/决议、近期评审摘要）
└── gemini/
    ├── workspace.json
    ├── session.json
    └── context.md
```

- **代码共享与隔离原则**：业务代码始终保留在当前候选工作树（`candidate-v35`）中；`workspace.json` 仅记录上下文归属与读写边界，只有当多模型并行编辑同一文件集合产生冲突时，才复用仓库既有的 git worktree 机制进行代码隔离。
- **跨进程锁与原子写**：复用 `orchestration.py` / `run_gemini.py` 的原子写模式（写 `.tmp` + `fsync` + `os.replace`）与文件锁，防止并发调用损坏 `session.json`。

#### `workspace.json` 核心字段

| 字段 | 说明 |
|---|---|
| `schema` | 结构版本（如 `1`） |
| `agent` | `"gpt"` 或 `"gemini"` |
| `lane` | `"codex"` 或 `"gemini"` |
| `project_root` | 绑定的项目绝对路径（与 `session.py pin` 一致） |
| `code_isolation` | `"shared_worktree"`（默认共享候选工作树，不复制代码库） |
| `context_dir` | 当前模型上下文目录绝对路径 |
| `updated_at` | ISO-8601 更新时间 |

#### `session.json` 核心字段

| 字段 | 说明 |
|---|---|
| `schema` | 结构版本（如 `1`） |
| `agent` / `lane` | 模型代理标识与通道 |
| `workspace_root` | 绑定的工作区根路径 |
| `session_id` | GPT 为 `thread_id`，Gemini 为最近一次 `conversation_id` |
| `reuse_supported` | GPT 为 `true`；Gemini 为 `false` |
| `reuse_limitation` | 仅当 `reuse_supported == false` 时必填（见 2.3） |
| `requested_model` / `resolved_model` / `actual_model` / `effort` | 绑定的精确模型与推理档位 |
| `status` | `"active"` / `"invalidated"` / `"none"` |
| `turn_count` | 累计轮次计数 |
| `last_request_id` | 最近一次关联的 `request_id` |
| `last_recreate_reason` | 最近一次新建会话的允许原因枚举（`initial`/`model_switch`/`context_full`/`session_error`/`task_isolation`） |
| `history` | 会话创建/复用/失效/切换的审计列表（含时间、旧/新 ID、原因） |

### 2.2 GPT 持久化会话与 `codex exec resume` 方案

**现状**：`scripts/run_gpt.py` 当前对所有非 probe 调用均执行 `codex exec --json ...`，虽然未传 `--ephemeral` 从而持久化了 rollout，但每次调用都会启动全新的 `thread_id`，未在同一工作区、同一精确模型下复用上下文。

**改造方案**：

1. **优先复用（Resume First）**：
   - 在 `run_gpt.py`（非 `--probe`）启动前，查询 `agent_sessions.load_session(project, "gpt")`。
   - **`--probe` 严格隔离**：`--probe` 必须使用 `--ephemeral` 模式运行，且**完全不读写任何持久会话状态**（不读取也不创建/更新 `_work/agents/gpt/` 下的 `session.json`、`context.md` 或 `workspace.json`）。
   - 当非 probe 调用满足以下全部条件时进入 `resume` 模式：
     1. `session.json` 存在且 `status == "active"`，`session_id`（`thread_id`）非空；
     2. `workspace_root` 与当前 canonical `cwd`/项目根目录一致；
     3. 绑定的 `resolved_model`、`actual_model` 及 `effort` 与本次请求完全一致（先读取并校验对应 rollout 的 `turn_context.model == resolved_model`）；
     4. 本地 `~/.codex/sessions/**/<thread_id>*.jsonl` rollout 文件存在且可读；
     5. 未显式传入 `--new-session-reason` 参数。
   - 复用命令形式：`codex -a never exec --json ... resume <thread_id>`（具体参数位置需在实现期针对本地 `codex.exe` 0.180 alpha 验证，确保 `--json`、`-C <cwd>`、`-m <model>`、`-c model_reasoning_effort=<effort>`、`-s <sandbox>`、`-o <output>`、`--output-schema <codex_schema>` 与 `resume` 子命令兼容；若 `resume` 不支持部分顶层标志则按实测规范调整顺序，恢复失败或 CLI 不兼容时归类为 `session_error` 并新建同模型 thread，绝不静默切换模型）。
2. **允许新建 Thread 的原因枚举（`--new-session-reason` 闭合白名单）**：
   - 仅允许以下 5 项枚举值（其他值一律拒绝）：
     - `initial`：首次调用或尚无持久化记录。
     - `model_switch`：请求型号或推理档位与原会话绑定不同（**严禁将绑定旧型号的 thread 复用于新型号**）。
     - `context_full`：上下文窗口接近上限或发生截断风险。
     - `session_error`：原会话上次 `timeout` / `incomplete` / `failed`、rollout 缺失、平台型号校验异常、恢复失败或 CLI 参数不兼容。
     - `task_isolation`：显式声明需要隔离的任务边界（如跨里程碑或独立实验）。
   - 新建时必须将原因写入 `session.json` 与 `_work/calls/<request_id>.json`，并自动读取 `context.md` 作为上下文胶囊注入新会话 prompt 头部。
3. **Resume 前后平台型号核验**：
   - Resume 前校验 `session.json` 与既有 rollout 中的 `turn_context.model` 均与本次 `resolved_model` 一致。
   - Resume 后解析对应 rollout JSONL 中**唯一绑定到同一 `thread_id` 与本次调用/本次 turn** 的 `turn_context.model`（见第 4 节），若缺失、无法唯一绑定、存在冲突或与 `resolved_model` 不一致，立即 fail-closed、非零退出、禁止产生 `ok` 证据，并把该 `session.json` 标记为 `invalidated`（原因 `session_error` / `model_mismatch`）。

### 2.3 Gemini 持久化记录与 Antigravity 2.43.1 真实限制

**现状与已验证平台事实**：
- `scripts/run_gemini.py` 通过 `scripts/antigravity_local.py` 连接本地 Antigravity 2.43.1 桌面端，使用 Connect RPC `product.v1.ConversationService/CreateConversation` 与 `GetConversation`。
- 经只读检查本地 Antigravity 2.43.1 二进制与 CLI 帮助（见 `facts_pack.md`）：
  - 公开 Connect `product.v1.ConversationService` 仅暴露 `CreateConversation`、`GetConversation`、`ListConversations`、`UpdateConversation`、`DeleteConversation`（及 `CancelCascadeSteps`），**不存在向既有会话发送用户消息的公开 RPC 方法**。
  - `agentapi send-message --as-user` 虽在帮助中提及按指定模型续聊，但实测在非 sidecar 宿主环境会直接拒绝并返回 `--as-user can only be used by a sidecar`。
- **绝对禁令**：严禁伪造 sidecar、修改 App 安装文件/asar 或使用未公开内部写接口绕过限制。

**改造方案**：
1. 在 `_work/agents/gemini/` 下同样持久化 `workspace.json`、`session.json` 与 `context.md`，记录每次调用的 `conversation_id`、`requested_model`、`resolved_model`、`actual_model`（取自 `transcript_full.jsonl`）与任务归属。
2. 每次调用仍通过 `CreateConversation` 创建新会话，并在发送前自动将 `_work/agents/gemini/context.md` 上下文胶囊注入 prompt（附带前序 `conversation_id`、已完成/待整改要点与约束版本），以实现逻辑上下文连续。
3. 在 `session.json` 与 `_work/calls/<request_id>.json` 中强制写入：
   - `"reuse_supported": false`
   - `"reuse_limitation": "Antigravity 2.43.1 public ConversationService exposes Create/Get/List/Update/Delete only; agentapi send-message --as-user is restricted to sidecars."`
4. **不得宣称同会话复用**：日志、状态输出与交付报告必须诚实体现“逻辑上下文胶囊续接、物理会话新建”。

---

## 3. 授权方案

### 3.1 作用域一次性授权与持续授权优先

1. **任务级一次性预授权**：在任务启动阶段通过 `scripts/authority.py grant` 为当前工作区与角色颁发作用域受限的持续授权（限定 `--ops`、`--paths`、`--models`、`--max-calls`、`--expires`），子代理与工具链通过**交集继承（intersection）**复用该授权，避免对工作区内常规读写与测试反复弹窗确认。
2. **不可绕过的红线与交付边界**：平台持续授权仅作用于**已获授权的当前工作区职责范围**，绝不绕过：
   - 系统级安全限制与 OS 沙箱边界；
   - `authority.py` 的 L1/L2 重大操作审批（目标变更、硬约束修改、方向变更、发版、`push`、晋升、扩大授权范围）；
   - `plan_gate.py`、`workspace_guard` 与 `review_budget` 门禁；
   - **本迭代硬交付边界**：只交付本地候选工作树（`coordination_of_multiple_large_models-candidate-v35`，分支 `iteration/v3.4.1`），稳定版（`v3.4.0`）保持原状；禁止 `push`、发布、晋升与桌面激活，最终验收留待用户确认。

### 3.2 GPT（Codex）授权与沙箱策略

- **非交互持久授权（`-a never`）**：在 `run_gpt.py` 调用 `codex` 时使用 `-a never`（对应 Codex 审批策略 `never`），在受控沙箱内部消除每步工具/文件确认阻塞。
- **按角色强制策略与沙箱隔离**：
  - `review` / `plan-review`：强制 `--sandbox read-only`，配合 `build_envelope.py` 零写入门禁，GPT 仅返回最终评审 JSON，不写入任何工作区文件。
  - `produce`：**本迭代维持 `run_gpt.py` 的 `produce` 为 `policy-denied`（直接拒绝执行）**，GPT 不得用于生产或整改。
  - **受保护生产方的授权前置条件（仅适用于策略允许的生产方 Gemini/DeepSeek，非本迭代 GPT）**：仅当策略允许的受保护生产方执行生产时，才必须满足执行前 `authority.py guard` 校验、使用 `--sandbox workspace-write`（严禁 `danger-full-access`）、调用前 `git status --porcelain` 干净工作区检查，以及调用后 `scope_violation`（git diff 路径校验）确保改动未越界。

### 3.3 Gemini（Antigravity）权限边界

- Antigravity 桌面 App 自身拥有并管理其内部工具与文件编辑权限；插件无法像 Codex CLI 一样通过进程参数施加 OS 级只读或目录白名单沙箱。
- 插件延续并强化 `antigravity_local` / `run_gemini.py` 的 `isolation: "detected-not-prevented"` 诚实标记：
  - **调用前**：强制执行 `workspace_guard`、`plan_gate`、`authority.py guard`、`--sandbox workspace-write` 参数校验、干净 git 工作区检查及 `find_project_id(cwd)` 工作区绑定检查。
  - **调用后**：核验声明产物 `--produce-artifact` 的存在性与 SHA-256、记录 `head_before..head_after` 与变更文件列表，越界则标记 `scope_violation` 并拒绝采纳。

---

## 4. 型号校验方案

### 4.1 调用前校验（Pre-call）

| 通道 | 校验内容 | 失败行为 |
|---|---|---|
| **GPT (`run_gpt.py`)** | 解析 `--model` 或 `~/.codex/config.toml` 的精确 Model ID（默认 `gpt-6.2-sol`，升级如 `gpt-6.3-astra`）与 `effort`；禁止把 effort 拼入 slug；检查 `codex.exe` 可用性 | 未知/不匹配/不可用直接退出（exit 2/1），**不静默切换** |
| **Gemini (`run_gemini.py`)** | 调用 `antigravity_local.resolve_model(model, effort)` 解析 `gemini:auto` 或显式 ID（`gemini-4-hydrogen-low` / `gemini-4-hydrogen-medium` / `gemini-4-carbon-medium` / `gemini-4-carbon-high`）及匹配 effort；执行 `discover_runtime()` + `startup_check()`（拒绝 `location_cn`/`egress_unverified`）+ `handshake()` | 不匹配直接 exit 2；地区/连接不可用 fail-closed，**不回退 HTTP** |

### 4.2 调用后平台实际型号核验（Post-call）

1. **GPT 实际型号提取（唯一绑定当前 thread 与本次 turn 的 Rollout `turn_context.model`）**：
   - 从 `find_rollout(thread_id)` 定位的 JSONL 文件中，只接受**能够唯一绑定到当前 `thread_id` 与本次调用/本次 turn** 的新增 `turn_context` 事件中的 `turn_context.model`（`payload.model`）作为 `actual_model`。
   - **严禁补位与歧义取值**：删除且禁止任何 `obj.get("model")` 兼容字段、`session_meta`、`token_usage_record`、历史轮次记录，或仅取“最后一条新增事件”等可造成歧义或掩盖冲突的做法。
   - 若本轮 `turn_context.model` 缺失、无法唯一绑定到当前 thread 与本次 turn、同一轮次存在相互冲突的型号值，或 `actual_model != resolved_model`，必须立即 fail-closed、非零退出、标记 `status="model-mismatch"`，且禁止生成 `runner_binding` 或 `ok` 证据。
2. **Gemini 实际型号提取（本轮全部 `PLANNER_RESPONSE.model`）**：
   - 在 `antigravity_local.parse_transcript_full()` 解析 `transcript_full.jsonl` 时，返回与当前 `nonce` 绑定的**本轮所有** `PLANNER_RESPONSE` 步骤的 `model` 列表。
   - Runner 必须校验本轮所有可核验的 `PLANNER_RESPONSE.model` 均非空存在且**全部等于 `resolved_model`**（禁止仅取最终非空记录或对中间步骤不一致仅作日志记录）。
   - 若本轮缺少可核验型号、任一步骤 `model` 为空、步骤间存在冲突或任一步骤报告型号与 `resolved_model` 不一致，均直接判定 `failed` / `model_mismatch`，非零退出，禁止产出 `ok` 记录或写入 `result`。
3. **Fail-Closed 判定**：
   - 若 `actual_model` 为空/缺失（平台未返回可核验型号），或 `actual_model != resolved_model`：
     - 本次调用状态置为 `model-mismatch`（或 `failed`），runner 返回非 0 退出码（如 `exit 4` 或 `exit 1`）；
     - **不生成** `runner_binding`，**不允许**被 `review_budget.py adopt` 或 `orchestration.py result` 采纳；
     - 在 `agent_sessions` 中将对应会话标记为 `invalidated`，防止后续误复用。
4. **全链路持久化字段**：
   - 在 `_work/calls/<request_id>.json` 与 `_work/agents/<model>/session.json` 中统一落盘：
     `requested_model`、`resolved_model`、`actual_model`、`effort`、`session_id`（`thread_id` / `conversation_id`）、`role`、`work_package`、`node_id`。

---

## 5. 归属 / 返工 Board 策略

### 5.1 现行 `orchestration.py` 缺口

当前 `scripts/orchestration.py`（第 812–838 行）允许在 `pending`、`ready`、`rework` 状态下通过 `assign` 或 `pin` 任意改派 `assignee`，且 `LANES` 仅校验 `{"dsh", "codex", "http"}`，存在两个缺口：
1. `rework` 节点可以被无理由改派给其他模型（违背“谁生产、谁整改”）；
2. `codex` 通道未被在 Board 层面硬禁止指派给 `work` / `integrate` 节点（仅 `run_gpt.py` 做了拦截）。

### 5.2 v3.4.1 Board 策略设计（`scripts/role_policy.py` + `scripts/orchestration.py`）

1. **禁止 GPT 成为生产/整改 Owner**：
   - 新增 `scripts/role_policy.py`，固化 `ROLE_OWNERS`、`FALLBACK_REASONS = ("unavailable", "quota_exhausted", "repeated_failure")`、`role_for_task(kind)`、`can_remediate(producer, actor)` 与 `validate_transition(...)`。
   - 在 `role_policy.validate_transition` 与 `orchestration.py` 的 `_set_assignment` / `_validate_invariants` 中增加硬约束：当 `node["kind"] in {"work", "integrate"}` 时，**无论传入何种 `--fallback-reason`，无条件禁止 `lane == "codex"`（GPT）成为生产或整改节点 owner**（返回 `BoardError(4, ...)`）。
2. **返工工作节点归属锁定与允许原因枚举**：
   - 校验范围：对所有满足 `node["status"] == "rework"` **或** `node["attempt"] > 1` 的工作节点均生效。
   - **同 owner 继续**：保持原 `(lane, provider, model)` 继续执行不需 `--fallback-reason`。
   - **改派给其他符合角色的生产 owner**：当变更了 owner 时，必须传入 `--fallback-reason <enum>`（与非空 `--note`），且仅允许以下三项合法原因枚举（缺失或不在枚举内以 exit 4 拒绝）：
     - `unavailable`：原责任模型/通道不可用
     - `quota_exhausted`：原责任模型配额不足
     - `repeated_failure`：原责任模型在当前节点连续多次执行失败
   - **合法改派范围**：仅允许改派给符合角色约束的其他生产 owner（例如 DeepSeek 作为专项/集成回退生产），绝不解除 GPT/`codex` 的整改禁令。
   - **禁止无故接管**：若未提供上述三项合法原因之一，即使通过 `pin` 也无法将 Gemini 的返工节点改派给 DeepSeek（`dsh`）。
3. **审计历史留痕与保留原生产者**：
   - 每次发生返工改派时，保留节点原始生产者记录（`original_producer`），并在 `node["fallback_history"]`（列表）与 `board["history"]` 中同时记录：`attempt`、`from_assignee`、`to_assignee`、`reason`、`by`、`note`、`at`，并纳入 `--receipts` SHA-256 链式校验。
4. **门禁不弱化**：
   - `lib/workflow.js` 的 `assertAssignmentAllowed` 与 `scripts/eligibility.py` 继续执行家族独立性校验；`plan_gate.py`、`authority.py`、`review_budget.py`、`validate_result.py` 保持原有门禁强度不变。
   - 如需在 `LANES` 中直接表达本地 Gemini 通道（或继续通过 `provider` 映射），需同步确保 `_family(node)` 正确返回 `"google"`（与 `families.py` 一致），保证独立性校验不漏判。

---

## 6. 平台问题与集成建议

### 6.1 `schema_for_codex.py` 与 Codex 0.180 alpha 兼容性问题

- **问题现象**：当前 Codex 0.180 alpha 将 `--output-schema` 转发至 Responses API（`strict: true`）时，拒绝 `run_gpt.py` 派生的严格 schema，报错：
  `invalid_request_error: properties._runner_meta.properties required`
- **根因定位**：
  - `assets/result.schema.json` 第 199–207 行包含两个由 runner 事后附加的字段：
    - `_final_message`：`{"type": "string", ...}`
    - `_runner_meta`：`{"type": "object", "description": "Runner-added metadata (not reviewer-authored)"}`（**缺少 `properties`**）
  - `scripts/schema_for_codex.py` 的 `strict()` 函数（第 47–62 行）仅在节点包含 `"properties"` 时才补齐 `required` 与 `additionalProperties: false`；对无 `properties` 的 `_runner_meta` 原样保留了 `{"type": "object"}`，违反 OpenAI Responses API `strict: true` 对所有 `object` 必须声明 `properties` 的要求。
- **集成建议**：
  - **推荐方案**：在 `scripts/schema_for_codex.py` 的 `derive()` 中，从顶层 `properties`（及 `required`）排除 runner-only 字段（`RUNNER_ONLY_FIELDS = {"_final_message", "_runner_meta"}`），使模型仅按业务评审字段输出结构化 JSON；同时**不修改、不放松** `validate_result.py` 的本地校验。`run_gpt.py` 在捕获 `--output` 并通过 `validate_files()` 后，可按需要写入最终 `result.json`（与 `run_gemini.py` 先对纯模型 JSON 做 `validate_files()` 再附加 `_final_message`/`_runner_meta` 的流程对齐，且不伪造模型未输出的字段）。
  - **备选方案**：在 `assets/result.schema.json` 为 `_runner_meta` 补全显式 `properties`（如 `role`、`model`、`effort`、`request_id`、`thread_id`/`conversation_id`）及 `additionalProperties: false`，但让评审模型生成 runner 元数据语义冗余且易引入幻觉，不如推荐方案干净。
  - **防御性校验**：在 `schema_for_codex.py` 中对任意剩余 `type == "object"` 但缺少 `properties` 的节点显式报错（exit 2），避免静默产出非法严格 schema。

### 6.2 接口修改清单、风险、替代方案与未验证项

| 模块 | 拟修改/新增接口 | 主要风险 | 替代/缓解方案 |
|---|---|---|---|
| `scripts/agent_sessions.py`（新增） | `load_session`、`save_session`、`prepare_context_capsule`、`update_context_capsule`、`record_recreate` | 并发写竞争导致 `session.json` 覆盖 | 使用跨进程文件锁 + 原子写（`.tmp` + `os.replace`） |
| `scripts/run_gpt.py` | 接入 `agent_sessions`；支持 `--new-session-reason`（5 项白名单）；`--probe` 强制 `--ephemeral` 且不读写持久会话；`codex -a never exec --json ... resume <thread_id>`；仅唯一绑定当前 thread 与本次 turn 的 rollout `turn_context.model` 核验；维持 `produce policy-denied` | Codex 0.180 alpha `exec resume` 与 `--output-schema` / `-o` / `-s` 参数组合可能存在 CLI 约束 | 若某模式不兼容或恢复失败，统一归类为 `session_error` 并新建同模型 thread + 注入 `context.md`，绝不静默切换模型 |
| `scripts/run_gemini.py` & `scripts/antigravity_local.py` | `parse_transcript_full` 返回本轮 `PLANNER_RESPONSE.model` 列表并全量一致校验；接入 `agent_sessions` 写入 `reuse_supported: false` 与注入 `context.md`；前/后型号核验 | 部分异常或早期版本的 transcript 中 `PLANNER_RESPONSE` 可能缺失 `model` 字段或中间步骤不一致 | 任一步缺失、冲突或与 `resolved_model` 不一致均 fail-closed 并报错，不伪造 `actual_model` |
| `scripts/role_policy.py`（新增）& `scripts/orchestration.py` & `lib/workflow.js` & `lib/tools.js` | `assign`/`pin` 统一接受 `--fallback-reason`（`unavailable`/`quota_exhausted`/`repeated_failure`），对 `status == "rework"` 或 `attempt > 1` 工作节点调用 `validate_transition`；任何原因均禁止 `codex` 成为 `work`/`integrate` owner；记录 `fallback_history` 并保留原始 producer | 现有测试或前端调用 `pin` 时未传 `fallback_reason` | 同 owner 继续不需理由；仅在 `status == "rework"` 或 `attempt > 1` 且更换 owner 时强制要求，保持非返工首轮节点向后兼容 |
| `scripts/schema_for_codex.py` | `derive()` 排除 `_final_message`、`_runner_meta`；检查无 `properties` 的 `object` | 若未来新增其他 runner-only 字段可能遗漏 | 约定所有 `_` 前缀字段或显式列表均视为 runner-only，并在单测中覆盖 |

**当前未验证项（WP0 阶段诚实声明）**：
1. 尚未在本地 `codex.exe`（0.180 alpha）实测 `codex -a never exec --json ... resume <thread_id> --output-schema ...` 的真实参数接受度；
2. 尚未实测排除 `_runner_meta` 后 Codex 0.180 alpha 对派生 schema 的实际响应；
3. 尚未实测 Antigravity 2.43.1 `transcript_full.jsonl` 中所有类型 `PLANNER_RESPONSE` 节点的 `model` 字段覆盖率；
4. 本 WP0 仅完成方案设计，尚未修改代码或执行集成测试。

### 6.3 硬派发顺序与交付边界

1. **硬派发顺序（WP0 为 WP1–WP4 的硬前置条件）**：
   - 本 `docs/hotpatch-v35-design.md`（WP0）**必须先获得 GPT 独立评审通过**（若评审提出缺陷需返稿，由 Gemini 自行修改并重新提交 GPT 复审，直至通过），**之后才允许派发 WP1–WP4 的编码、测试修复与集成**。WP0 未评审通过前，不得以任何理由开始实现或集成生产。
2. **本迭代交付边界**：
   - 本迭代**仅交付本地候选工作树**（`D:\deepseek_workspace\coordination_of_multiple_large_models-candidate-v35`，分支 `iteration/v3.4.1`），稳定版（`v3.4.0`）保持原状；
   - **禁止 `push`、发布、晋升（promotion）与桌面激活**，最终验收留待用户确认。

---

## 7. 测试矩阵与系统限制

### 7.1 测试矩阵（正例与负例）

| 编号 | 测试场景 | 类型 | 预期结果 |
|---|---|---|---|
| T1 | 首次调用 GPT/Gemini，自动生成 `_work/agents/<model>/{workspace.json,session.json,context.md}`，不复制代码库 | 正例 | 目录与 3 个文件完整生成，业务代码仍在原工作树 |
| T2 | 同工作区同精确型号连续两次调用 GPT（`review` / 复审） | 正例 | 第二次使用 `codex -a never exec ... resume <thread_id>` 复用同一 `thread_id` |
| T3 | GPT 切换型号（如 `gpt-6.2-sol` → `gpt-6.3-astra`）、工作区变更、传入非白名单 `--new-session-reason`，或 resume 失败/CLI 不兼容 | 负例/隔离 | 拒绝复用旧 `thread_id`；合法原因（`model_switch`/`session_error` 等 5 项白名单）新建 thread 并注入 `context.md`，恢复失败/CLI 不兼容归类 `session_error`，非法原因直接拒绝 |
| T4 | GPT `resume`/新建调用后 rollout `turn_context.model` 与请求型号不一致、**历史轮次正确但本轮缺失**、**本轮存在冲突型号**或**无法唯一绑定同一 thread 与本次 turn** | 负例 | 全部 Fail-closed（非 0 退出），状态 `model-mismatch`，禁止生成 `runner_binding` 与 `ok` 证据，会话标为 `invalidated` |
| T5 | Gemini 调用完成后记录 `conversation_id`、本轮 `PLANNER_RESPONSE.model` 列表与 `context.md` | 正例 | `session.json` 记录 `reuse_supported: false` 与限制说明，下次调用注入胶囊 |
| T6 | Gemini 本轮 `PLANNER_RESPONSE.model` 缺失、与 `resolved_model` 不一致，或**中间/前序步骤型号不符但末条匹配** | 负例 | 全部 Fail-closed（非 0 退出），状态 `failed`/`model_mismatch`，不产生有效生产证据或 `result` |
| T7 | GPT 本迭代调用 `produce`（`policy-denied`）与使用 `-a never` 执行 `review`/`plan-review`（`read-only`） | 负例+正例 | 本迭代 GPT `produce` 被 `policy-denied` 拒绝；`-a never` 下 `review`/`plan-review` 使用 `--sandbox read-only` 无阻塞且零写入（政策允许生产方执行生产时仍须执行前 `authority.py guard` 与 `workspace-write`） |
| T8 | 尝试通过持续授权跳过 `authority.py guard`（L1/L2 未批）或 `plan_gate` | 负例 | 门禁拦截拒绝（exit 2/4） |
| T9 | `orchestration.py` 将 `status == "rework"` 或 `attempt > 1` 工作节点无 `--fallback-reason` 改派，或尝试将 `work`/`integrate`/整改节点指派给 `codex`（**逐项覆盖 `unavailable`、`quota_exhausted`、`repeated_failure` 三个合法原因改派给 GPT**） | 负例 | 全部拒绝操作（exit 4），Board 与 receipt 链不变 |
| T10 | `orchestration.py` 对 `status == "rework"` 或 `attempt > 1` 工作节点，因 `unavailable` / `quota_exhausted` / `repeated_failure` 改派给符合角色约束的其他生产 owner（如 DeepSeek），以及同 owner 继续 | 正例 | 合法改派允许，写入 `fallback_history` 与 `board.history` 并保留原始 producer；同 owner 继续不需理由 |
| T11 | `schema_for_codex.py` 处理 `assets/result.schema.json` | 正例 | 派生 schema 排除 `_final_message`/`_runner_meta`，无无属性 `object`，`validate_result.py` 本地校验不放松 |
| T12 | GPT `--probe` 调用验证会话隔离 | 正例 | `--probe` 使用 `--ephemeral` 模式，完全不读取也不写入 `_work/agents/gpt/` 持久会话文件 |

### 7.2 已知限制汇总

1. **Gemini 无法公开续聊**：受限于 Antigravity 2.43.1 公开 Connect `ConversationService` 接口范围及 `agentapi --as-user` 的 sidecar 限制，插件在合规前提下无法对 Gemini 物理复用同一 `conversation_id`，仅能通过 `context.md` 胶囊实现上下文延续，且必须如实标记 `reuse_supported: false`。
2. **语义级越权与重述无法完全机审**：DSH 宿主会话自身文件写入及自然语言层面的“换个说法重提已拒绝需求”，无法仅靠 Python/JS 门禁脚本百分之百拦截，仍需依赖 Board 审计、GPT 独立评审与人类所有者把关。
3. **Antigravity 权限非 OS 级沙箱**：本地 Gemini 的文件与命令执行权限由 Antigravity 桌面 App 控制（`detected-not-prevented`），插件仅负责调用前门禁与调用后产物哈希/diff 核验。
4. **平台版本耦合**：rollout `turn_context.model`（Codex 0.180 alpha）与 transcript `PLANNER_RESPONSE.model`（Antigravity 2.43.1）依赖上游日志结构，后续实现与回归测试需锁定字段兼容与缺失 fail-closed 行为。
