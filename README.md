# 多模型协作：DSH 原生插件 + Skill

把「2 个及以上大模型怎么协作」变成可执行、可审计的流程：谁负责哪个节点、模型按什么规则选、评审是不是真独立、结果能不能信、新版本什么时候允许生效。插件挂在 DSH 右侧栏，工作流、模型选择与版本审核都在界面里完成。

- 仓库：<https://github.com/zlzyangreal/coordination_of_multiple_large_models>
- 版本：3.4.2（2026-12-29）
- 当前离线自测：376 项（mock providers，不联网）
- 上一代：`多模型协作Spec.md` v2.4.1，已冻结，仅作留档

## 3.4.2 热补丁更新

- **DeepSeek 纯执行主管边界（R4）**：固定三角色分工——DeepSeek（V4.1 Flash / Thinking）为纯执行主管，仅负责需求拆解与调度计划、看板维护、任务分派与转交、轻量交付检查（`delivery-check`）、进度跟踪与交付汇总，**禁止**生产需求分析、方案/设计、代码、测试、文档或版本/集成，也不在 Gemini 不可用时回退接管；Gemini（4 Hydrogen，Medium）为**唯一生产者**；GPT（6.2 Sol，复杂任务 6.3 Astra）为**独立监工与战略顾问**。规则 `1/9/11/17/21/25` 经审批与 `assets/rule-parent-v341.json` 父基线链条修订并双端锁定。
- **轻量 `delivery-check` 门禁（R1）**：DeepSeek 初审降级为 4 项轻量交付检查（`task_completed`、`artifacts_complete`、`basic_requirements_covered`、`verification_evidence_submitted`）；通过后立即交 GPT 独立评审，GPT 意见直接回原生产者 Gemini 整改，GPT 复审通过后不再做二次同深度审核。
- **Gemini 后台非交互执行（R2）**：`scripts/antigravity_local.py`（`ensure_background_runtime` / `--status`）与 `scripts/run_gemini.py` 支持无前台窗口、不占终端、无人工输入的后台连接/启动、任务提交、状态查询与精确模型/持续授权/工具能力校验；受限于 Antigravity 公开接口仍诚实记录 `reuse_supported:false`。
- **多模型中断与一次“继续”恢复（R3）**：新增 `scripts/recovery.py`，通过一次“继续”恢复整个多模型协作流——检查各模型状态/进度/成果、等待在途任务、跳过已完成任务、优先恢复原会话、不可恢复时由原 owner 迁移上下文并重启、核对脏工作区归属并推进新解锁依赖，不接管他人工作。

### `delivery-check` 与 `recover` 命令说明

- **`delivery-check`（轻量交付检查）**：
  - 插件入口：`coordination` 工具 `workflow` 动作（`op: "delivery-check"`），传入 `task`、`node`、`artifact`、`commit`、`evidence_id`、`evidence_sha256` 与 `checks`（`task_completed`、`artifacts_complete`、`basic_requirements_covered`、`verification_evidence_submitted`）；`verdict` 由服务端推导，宿主通过受控证明通道自动完成两阶段 `delivery-check-confirm` / `delivery-check-abort`。
  - CLI 入口：`python scripts/orchestration.py delivery-check --node <node> --artifact <path> --commit <sha> --evidence-id <id> --evidence-sha256 <sha256> --checks-json <json> --supervisor-session <id> --supervisor-proof-stdin`（配套 `delivery-check-confirm` / `delivery-check-abort`）。
- **`recover`（一次“继续”恢复）**：
  - 插件入口：`coordination` 工具 `workflow` 动作（`op: "recover"`，可选 `task`）。
  - CLI 入口：`python scripts/recovery.py recover --project <root> [--task <task_id>] [--json]`。

## 3.4.1 热补丁更新

- 按用户热补丁固定三角色职责与归属：DeepSeek（V4.1 Flash，执行主管＋专项开发与集成工程师）、Gemini（4 Hydrogen，主生产工程师＋技术研究与方案设计工程师）、GPT（6.2 Sol，独立监工＋战略顾问）。Gemini 负责技术资料/官方文档/开源调研、代码库分析、技术选型、候选方案与设计文档、主要代码/测试/调试；GPT 只独立评审与监督，不承担整改。
- 实行“谁生产、谁整改”：Gemini 的设计、文档和代码由 Gemini 自行按 GPT 意见修改并重交复审；DeepSeek 只传递意见、安排与跟踪整改，不接管可用中的 Gemini 工作。仅 `unavailable` / `quota_exhausted` / `repeated_failure` 可按记录原因回退改派给符合角色的其他生产方，GPT 永不被分配整改/生产；看板 `assign`/`pin` 增加 `--fallback-reason` 与 `fallback_history` 审计。
- 独立模型上下文与持久会话：`_work/agents/<model>/{workspace.json,session.json,context.md}`（不复制代码库）。GPT 复用同工作区同精确型号 thread（`codex -a never exec ... resume <id>`），可核验实际 rollout 型号；新会话仅限 `initial/model_switch/context_full/session_error/task_isolation`，probe 使用 ephemeral 且不读写会话。Gemini 持久记录 conversation/context 并注入上下文胶囊，但 Antigravity 2.43.1 公共 Connect 无续聊 RPC 且 `agentapi --as-user` 仅 sidecar，因此如实记录 `reuse_supported:false`；禁止伪造 sidecar 或私改 App 数据。
- 调用前解析精确 Model ID/effort；调用后只认本轮唯一绑定平台实际型号（Codex rollout `turn_context.model`；Antigravity 本轮所有 nonce 绑定的 `PLANNER_RESPONSE.model`），缺失/歧义/冲突/不符一律 fail-closed、不生成有效 ok 证据，并持久记录 requested/resolved/actual model、会话 id 与任务归属。
- 授权按工作区一次性持久 grant；GPT 的 `-a never` 仅在 sandbox 内消除重复确认，review 仍只读、produce 仍 `workspace-write` + authority guard；Antigravity 权限仍由 App 拥有并如实记录限制。修复 `schema_for_codex.py` 严格派生对 runner-only `_final_message`/`_runner_meta` 的非法 schema；本地验证强度不变。
- 本迭代只交付本地候选 `iteration/v3.4.1`（稳定版保持 3.4.0）；不 push/发布/晋升/激活，待用户验证。WP0 设计文档先经 GPT 独立评审并由 Gemini 自行返稿通过后才进入编码。
- 新增脚本：`scripts/agent_sessions.py`（独立上下文、持久会话与上下文胶囊）、`scripts/role_policy.py`（角色/返工归属策略）、`scripts/selftest_hotpatch.py`（59 项离线热补丁自测）。

## 3.4.0 核心更新

- 新增受保护本地 Gemini 生产通道：`gemini:auto` 走 Antigravity 桌面 App + `scripts/run_gemini.py`，运行时校验 hub 进程/端口/版本，持久记录与绑定，失败关闭；禁止 HTTP Google/Gemini 第二路径。
- 角色与模型定位按详细职责文档对齐：DeepSeek 执行主管＋副生产工程师（专项开发与集成）；Gemini 主生产工程师＋测试调试工程师；GPT 独立监工＋战略顾问；人类项目所有者保留重大决策与最终审批。DeepSeek 制定技术方案与开发计划，GPT 独立审查方案，不默认规划或生产。
- 固定角色：`lead`/`mechanical`/`plan`=`dsh:*`；`review`/`plan-review`=`codex:*`；`produce`/`vision`=`gemini:*` 或 `dsh:*`，永不 `codex:*`；`plan-review` 仍排除实际 planner 家族。规则 1/9/11/17/20/21/22/25 经父基线、批准文件与 v340 基线三绑定更新。
- 迁移提示：旧 `gpt-5.6-sol` 默认全部替换为 `gpt-6.2-sol`；受保护家族 HTTP 直连不再可用。
- Gemini 启动预检：`antigravity_local.py --bootstrap`/每次 `run_gemini` 都会检查代理出口与 Antigravity 日志；出口被判 CN 或出现 `Detected location: CN`/`User location is not supported` 时返回 `location_cn`，代理不可验证时 `egress_unverified`。已知 JP 节点出口会被判 CN，切到非 CN 节点（美国洛杉矶已验证）并重启 Antigravity。

## 3.4.2 角色定位与职责矩阵

| 模型 | 默认型号 | 主角色 | 职责与边界 |
|---|---|---|---|
| DeepSeek | V4.1 Flash（复杂任务提高 Thinking 深度） | 纯执行主管 | 治理、调度计划/WP 表、看板维护、任务分派与转交、轻量 `delivery-check`、进度跟踪与交付汇总（**禁止生产与整改**） |
| Gemini | 4 Hydrogen（Medium） | 唯一生产者 | 需求分析、技术研究、方案设计、资料文档、代码实现、测试编写与修复、版本/集成及自身整改（**禁止 `plan`/`review`/`plan-review`/`delivery-check`**） |
| GPT | 6.2 Sol（Medium，复杂 6.3 Astra） | 独立监工与战略顾问 | `plan-review`、`review`、战略风险评估与验收复核（**禁止制定计划、生产与整改**） |
| 人类 | — | 项目所有者 | L1/L2 重大决策、硬约束变更、预算/范围审批、发版/推送/激活与最终验收 |

- **DeepSeek（纯执行主管）**：负责需求拆解与明确调研方向、制定调度计划与 WP 表、看板维护、任务分派与转交、轻量 `delivery-check`、进度跟踪、阻塞上报与汇总交付。**禁止**生产需求分析、技术方案/设计文档、代码、测试、产品文档、版本或集成；**禁止**承担 `work`/`integrate`/整改节点，也不在 Gemini 不可用时擅自回退为生产者（节点保持原 owner 并标记阻塞上报用户）。
- **Gemini（唯一生产者）**：负责全部生产工作——需求分析、技术资料/官方文档与开源调研、代码库分析、技术选型与方案设计文档、核心与外围代码实现、测试编写与修复、版本与集成，并按 GPT 评审意见自行修改完善其方案、文档、代码并重新提交复审。
- **GPT（独立监工与战略顾问）**：提供战略咨询与重大决策建议、技术方案独立评审（`plan-review`）与风险评估、代码/架构/质量/测试结果复核与整改复审（`review`）。GPT 不制定计划、不直接接管被评审内容的整改、不参与常规生产、也不替代人类决策。
- **人类（项目所有者）**：保留重大技术决策与最终审批。人类不是可路由的模型 lane，通过治理门禁、用户验证与晋升审批行使权力。详细热补丁约束、会话/授权/恢复及门禁设计见 `docs/hotpatch-v342-design.md`。
- **边界**：`plan-review` 为 GPT 战略顾问固定 lane，同时按实际 planner 家族做独立性排除；`produce`/`vision` 固定为 `gemini:*`；DeepSeek 轻量 `delivery-check` 仅核验 4 项基础交付条件，不替代 GPT 独立评审。


## 能力一览

- **多任务工作流**：`_work/orchestration` 看板驱动；右侧栏一页并列显示所有任务，卡片给出状态、进度、当前执行者、阻塞原因与最近事件；增量 SSE + `revision` 闸门，没变化就不跑 Python。
- **模型选择与规则闸门**：按 provider 分组、可直接打字过滤；评审节点自动禁用同族/同模型/家族未知的选项，并在行内写明规则号与理由；`pin`/`assign` 在服务端同样拒绝（422 `rule_violation`）。
- **独立评审与交付**：没有独立评审的产出不算完成；返工次数、评审结论与回执哈希链都记录在板上，交付必须绑定可解析的 commit。
- **40 条契约先行**：开关默认 OFF；开启后宿主先注入契约，会话确认前拒绝其他工具调用。
- **版本锁定与一键审核**：运行版本与 digest 必须由你验证；新版本给出「✓ 通过并启用 / ✗ 不通过」，不通过会记录原因、写 I1 日志并保持未验证。
- **治理与自举**：委托书、L1/L2/L3 决策、评审轮次预算、方案门、基线对比、候选版晋升与回滚。
- **可选扩展与本地日志**：声明式扩展（安装即禁用、需单独启用）；I0–I3 日志只落本地。
- **工作流默认开启**：开关 ON 时所有任务都走 pin → 看板（`orchestration.py`）→ 方案门 → 独立评审 → 交付门，单 agent 运维也不例外；例外只能由用户显式声明并记录（`authority.py decide`），不能从任务大小推断。
- **Agensi 上架同步**：可移植协议层免费上架 Agensi；`agensi_publish.py` 只在次版本/大版本变化时同步（3.2.0 → 3.3.0 同步，3.3.0 → 3.3.1 不同步），OAuth 一次授权；`sync --yes` 前强制两道门——`session.py check --strict` 的 pin 一致 + `authority.py guard(publish)` 的 L1 决策，不过门不发任何请求。

## 版本核心

### 3.2.0 工作流面板：同页多任务 + 可输入模型选择 + 规则禁用

一个工作区里可以同时推进多条任务，右侧栏一页全看：卡片显示状态、进度、当前在做谁、卡在哪和最近事件，增量 SSE 只推变化的板（`revision` 未变不跑 Python）。模型选择从下拉改为可直接打字的 combobox，并按规则把不可选的路由禁用且写明理由——例如评审节点不能选与产出方同族的模型（规则 19：`与产出方同族（deepseek）——评审必须来自不同家族`），`pin`/`assign` 在服务端同样拒绝（422 `rule_violation`）。

- `GET /_multimodel/workflow/boards`：多任务索引（纯 JSON，按活跃度排序）。
- `GET /_multimodel/workflow/events?tasks=all`：单连接增量帧 `{boards, tasks}`，1s tick + `revision` 闸门。
- `GET /_multimodel/workflow/options?task=&node=`：逐条 `eligible/code/rule/reason`。
- `scripts/families.py`：项目 `overrides.<model>.family` > 随包 `assets/families.json` > unknown（未知不算独立评审）。
- `scripts/eligibility.py`：同族/同模型/家族未知/团队拒绝的判定，供面板与服务端共用。
- 版本审核：待验证卡片提供「✓ 通过并启用 / ✗ 不通过」一键结论；通过记录 `verification{decision,by,note,version,digest,at}`，不通过写 I1 `verify.rejected` 并保持未验证。

### 3.1.0 协作工作流：可执行编排 + 实时可视化 + 节点模型切换

把「多模型协作」从流程约定变成可执行的看板：lead 拆分出的每个节点都有 owner（哪个模型）、状态、评审结论与返工次数；没有**独立评审**的产出不能算完成，手动指定的模型不会被自动分配覆盖，交付前必须通过回执哈希链。右侧栏新增「工作流」视图，用 DAG 实时显示分工、依赖、评审与返工，并可在节点详情里直接换模型。

- `scripts/orchestration.py`：T1–T11 转移、I1–I8 不变量、CAS 修订号、回执链、`--json` 状态。
- `lib/workflow.js` + `/_multimodel/workflow*`：固定 argv 调 Python、SSE 推送（1s tick 兜底）、`ctx.llm` 实时模型目录、`subagent.listChildren` 校验派发。
- `lib/client.js`：工作流/控制台分段视图、SVG DAG、状态色、节点详情、模型下拉、交付按钮。
- 复用 DSH 原生能力（`llm`、`webServer` SSE、client slot、`subagent`），不内嵌 Flowise/LangGraph/AutoGen/MAF；细节见 `docs/workflow.md`。

### 3.0.0 DSH 原生多模型协作插件

同一个仓库现在也是可安装的 DSH Bundle（`package.json` → `dsh.bundle`、`cordis.patch.yml`、`lib/`）。新增：默认 **OFF** 的全局总开关；开关 ON 时宿主注入 **40 条规则契约**，会话确认前拒绝其他工具（规则先行，不依赖 agent 主动读 SKILL.md）；**版本锁定 + 用户验证后激活**（运行版本与包摘要都匹配上次验证值才可启用，新版本在独立验证 Profile 暂存）；设置页按维护者声明列出可选扩展，安装需确认且先装为禁用、再单独验证启用；本地 I0–I3 JSONL 日志（按日轮转、去重、脱敏、留存，不自动修复/上传/进 Git）。当前支持范围：**DSH 0.4.0-rc.1 / Windows 11 x64**。已在 Desktop Profile 实测插件加载、`coordination` 工具与 `dsh-our-free-model` 扩展判定（升级至 3.2.8 后为 `enabled`）；Web Profile 未单独复测，见 `docs/desktop.md`。

### 2.4.0 人类治理的决策权

人类定目标、硬约束、授权和验收；Agent 自主研究、规划、设计、执行；多模型独立评审；编排层在执行层拦截越权、记录决策、说明无法保证的范围。新增 `authority.py`：委托书、思路评估、L1/L2/L3、请求与拒绝记忆、授权与原子额度、控制模式、决策链。

### 2.3.0 自举迭代

已发布的稳定版 V(N) 保持为执行端，V(N+1) 在独立 Git worktree 中开发；commit 绑定测试证据，基线对比、用户验收后才晋升，失败自动回退。新增 `iteration.py`。

### 2.2.0 可执行门禁

方案评审门、评审预算、测试证据、事实包版本、工作区身份、GPT 生产核算、发版一致性检查；每个门都是退出码，不是提醒。

### 2.1.0 规划与分发分离

新增 `plan` 角色和 `models.py plan`：planner 独立理解需求、调研、设计并产出可执行方案；planner 不负责分任务，方案先过独立评审，再由 lead 分发。

### 2.0.0 多平台模型接入

**接入价值**：借鉴 `dsh-our-free-model` 的多渠道做法，把“免费/免密、API Key、自定义 API 地址、本地服务、账号令牌”统一成一份可选清单。当时只有 codex 与 dsh 两条通道；接入后，免费模型、本地模型、自建网关和各家的付费 API 都能进入同一套路由、验活、额度与团队审批，而当时的 GPT/DeepSeek 两条受保护通道保持不变。

**接入什么模型可用**：

- 免费/免密：Pollinations（无需 Key）、Ollama、LM Studio、LLaMA.cpp（本机服务）。
- 免费额度：Gemini、Cloudflare、OpenRouter 的 `:free` 模型、NVIDIA NIM、BytePlus、Kilo 等。
- 付费/自有 Key：DeepSeek、Kimi、Qwen、GLM、MiniMax、Mistral、Groq、Cerebras、xAI、Anthropic 等。
- 任意 OpenAI/Anthropic/Responses 兼容端点：`add-custom` 填 base URL 即可接入。
内置 76 家提供商，用 `models.py providers --search` 查询、`discover` 拉实时模型清单、`list` 看可用性。

**受保护家族**：GPT/codex 只通过 `run_gpt.py`，DeepSeek/dsh 只通过宿主会话，Gemini/gemini 只通过 `run_gemini.py` 与本地 Antigravity App。HTTP 的 openai/deepseek/google 行永远不可用于路由、调用、生产、评审或证据；`allowProtectedFamily` 不解锁任何东西。受保护通道失败即停止，只有新的显式 request_id 才能选择另一条通道。

**团队**：任务开始先 `team scan`，把可用候选（配置内、本机服务、已设 Key 的平台）列给用户；同意才 `team add`，不同意 `team decline`；未入队的 HTTP 渠道默认不参与，三条受保护通道不受影响。`team.json` 存在即启用入队审批。

### 1.3.1 思考强度固定

思考强度不再随额度档位升降，固定按配置值运行；额度杠杆只改“谁生产、几遍、几次调用、范围”，避免最终稿因降强度而判断力变差。

### 1.3.0 额度自适应

新增 `quota.py` 读取 Codex 5h/7d 剩余额度，按 S/A/B/C/R/U 分档决定谁生产、GPT 做什么、如何拆调用；过期样本报 `U`，不伪造成 100%；保留 12% 视觉门保底，GPT 从“固定评审员”改为随额度生产。

## 安装与同步

```powershell
New-Item -ItemType Junction `
  -Path  "D:\deepseek\resources\runtime\office-skills\coordination_of_multiple_large_models" `
  -Target "D:\deepseek_workspace\coordination_of_multiple_large_models"
```

- 挂完重启 DSH；其他 Agent 把整个目录放进 skills 目录即可，`SKILL.md` 是入口。
- 同步：`git pull --rebase` → 提交 → `git push`；本机代理 `http://127.0.0.1:7897`，Clash 未开时先取消 `http.proxy`。
- 换机器：`git clone https://github.com/zlzyangreal/coordination_of_multiple_large_models.git`。

## 脚本

- `scripts/check_env.py`
- `scripts/session.py`
- `scripts/run_gpt.py`
- `scripts/run_gemini.py`
- `scripts/antigravity_local.py`
- `scripts/authority.py`
- `scripts/plan_gate.py`
- `scripts/review_budget.py`
- `scripts/facts_pack.py`
- `scripts/test_evidence.py`
- `scripts/check_docs.py`
- `scripts/check_rules.py`
- `scripts/release.py`
- `scripts/agensi_publish.py`
- `scripts/gate_common.py`
- `scripts/models.py`
- `scripts/model_registry.py`
- `scripts/model_config.py`
- `scripts/model_http.py`
- `scripts/model_route.py`
- `scripts/quota.py`
- `scripts/validate_result.py`
- `scripts/schema_for_codex.py`
- `scripts/reap_turns.py`
- `scripts/build_envelope.py`
- `scripts/iteration.py`
- `scripts/orchestration.py`
- `scripts/recovery.py`
- `scripts/agent_sessions.py`
- `scripts/role_policy.py`
- `scripts/families.py`
- `scripts/eligibility.py`
- `scripts/selftest_models.py`
- `scripts/selftest_gemini.py`

完整说明见 `SKILL.md` 脚本表。

## 上架 Agensi（可选）

`agensi/skill/` 是可移植的协议层（英文正文 + 中文速览，MIT），免费上架 <https://www.agensi.io>：

```powershell
python scripts/agensi_publish.py login      # 一次性 OAuth（浏览器里用 zlzyangreal@gmail.com 授权）
python scripts/agensi_publish.py check      # 离线判断：submit / update / skip / refuse
python scripts/agensi_publish.py sync --yes # 首次提交；之后按次版本/大版本同步
```

- 版本策略：3.2.0 → 3.3.0 同步；3.3.0 → 3.3.1 不同步（`--force` 可单次覆盖）；低版本直接拒绝。
- 首次 `sync` 先返回草稿预览再确认；之后调用 `update_skill`，changelog 取 `CHANGELOG.md` 对应段落。
- 状态在 `agensi/publish-state.json`（随仓库），令牌在 `_work/agensi/token.json`（不进 git，0600）。
- 细节、手工上传兜底与排错：`docs/agensi.md`。

## 更新日志

| 版本 | 日期 | 变更 |
|---|---|---|
| 3.4.2 | 2026-12-29 | 热补丁 v3.4.2：DeepSeek 纯执行主管角色边界（Gemini 唯一生产、GPT 独立评审、规则 1/9/11/17/21/25 审批修订与双端基线锁定）、轻量 `delivery-check` 两阶段门禁、Gemini 后台非交互执行（`antigravity_local.py`/`run_gemini.py`）与一次“继续”断点恢复（`scripts/recovery.py` / `recover`）；376 项离线自测 |
| 3.4.1 | 2026-12-27 | 热补丁 v3.4.1：三角色职责与谁生产谁整改、持久会话/上下文、实际型号校验、工作区授权与严格 schema 修复；已完成候选实现、独立评审与测试，版本号按用户更正为补丁版本 3.4.1；376 项离线自测 |
| 3.4.0 | 2026-12-27 | 受保护本地 Gemini 生产通道（Antigravity，`run_gemini.py`/`antigravity_local.py`）；按详细职责文档定位 DeepSeek 执行主管＋副生产/集成、Gemini 主生产＋测试调试、GPT 独立监工＋战略顾问、人类最终审批；DeepSeek 制定方案并由 GPT 独立审查；GPT 默认 6.2 Sol（复杂 6.3 Astra）；规则 1/9/11/17/20/21/22/25 父基线/批准绑定修订；HTTP 受保护家族第二路径关闭；376 项离线自测 |
| 3.3.0 | 2026-11-18 | 上架 Agensi：新增可移植协议层 `agensi/skill/`（SKILL.md + 信封/清单参考，中英双语）与 `scripts/agensi_publish.py`（OAuth 2.1 + PKCE 动态注册、MCP Streamable HTTP 客户端、submit/update、离线 `check`、zip 导出）；同步策略为次版本/大版本才发布（3.2.0 → 3.3.0），patch 不同步；373 项离线自测 |
| 3.2.0 | 2026-11-17 | 多任务同页工作流面板、可输入模型选择、规则禁用与一键版本审核；373 项离线自测 |
| 3.1.0 | 2026-11-17 | v3.1.0 协作工作流：`scripts/orchestration.py`（T1–T11、I1–I8、手动模型优先、独立评审、返工、交付门禁、回执链）、`lib/workflow.js` 与 `/_multimodel/workflow*`（SSE、模型目录、`subagent` 派发校验）、右侧栏工作流视图与节点模型切换、`docs/workflow.md`；78 项 Node 测试、373 项离线自测 |
| 3.0.5 | 2026-11-16 | Patch: the mandate no longer carries a wall-clock minute budget; only the call budget is enforced.；331 项离线自测 |
| 3.0.4 | 2026-11-16 | v3.0.4：右侧栏滚动、验证并启用与进度反馈、扩展安装进度/结果、已启用扩展不可再选并可停用、诊断改为运行状态；47 项 Node 测试、331 项离线自测 |
| 3.0.3 | 2026-11-11 | v3.0.3：右侧栏 tab 定义补 guide 数组，开始页出现多模型协作卡片；45 项 Node 测试、331 项离线自测 |
| 3.0.2 | 2026-11-11 | v3.0.2：客户端补齐 slots/sidebarRightTabs 依赖；入口改为右侧栏 tab + guide entry；可选扩展安装增加 120s 超时与异步取消，失败可诊断；45 项 Node 测试、331 项离线自测 |
| 3.0.1 | 2026-11-10 | v3.0.1 桌面启动热修：客户端设置区改为字符串 label/包名 id 并包裹 slot 注册异常；host 直接/晚注册路由失败写 I0 plugin.routes_failed 并保持加载；42 项 Node 测试 + 331 项离线自测；桌面冷启动待用户重启验证 |
| 3.0.0 | 2026-11-10 | DSH 原生插件：标准 Bundle/生命周期、默认 OFF 总开关、40 条规则先行契约门禁、版本锁定与用户验证后激活、声明式可选扩展（安装禁用 + 单独启用）、本地 I0–I3 日志；保留 v2.4.0 的 38 条规则、331 项离线自测与全部门禁；新增 37 项 Node 测试；支持 DSH 0.2.1-rc.3 Web Profile（桌面未实测） |
| 2.4.0 | 2026-11-03 | 人类治理决策权：委托书/思路评估/L1-L2-L3/请求与拒绝记忆/授权与原子额度/执行层守卫/控制模式/决策链；331 项离线自测 |
| 2.3.0 | 2026-11-02 | 自举迭代：稳定版驱动独立 worktree 候选版，执行端哈希冻结与双身份 pin，commit 绑定测试证据，基线对比、用户验收、快照晋升与独立回退；新增 iteration.py、迭代文档与 28 项迭代专项测试；288 项离线自测 |
| 2.2.0 | 2026-10-29 | 可执行门禁：方案评审门、评审预算、测试证据、事实包版本、工作区身份、GPT 生产核算与发版检查；设计/实现各 4 轮 GPT 评审后通过；260 项离线自测 |
| 2.1.0 | 2026-10-27 | 方案设计与任务分发分离：新增 `plan` 角色与 `models.py plan`，按 Reasoning/Design/Agentic/Coding 评分选 planner（可在 `overrides.<model>.scores` 覆盖），先独立评审方案再由 lead 分发；`call --role plan` 拒绝；dsh planner 由会话自己写；155 项离线自测 |
| 2.0.0 | 2026-10-27 | 大版本：接入 dsh-our-free-model 的多渠道模型能力，并加入任务团队入队审批。多平台模型接入与统一管理：新增 `scripts/models.py`（init/providers/add/key/account/list/discover/test/use/route/chains/call/health/budget/doctor）、`model_registry.py`（内置 76 家提供商注册表 + id 语法）、`model_config.py`（项目级配置、0600 凭据库、状态与跨进程锁、脱敏）、`model_http.py`（chat/responses/messages 三线协议、失败分类）、`model_route.py`（清单、能力/额度/健康路由、家族独立性、降级链）与 `selftest_models.py`（136 项离线自测）；GPT 仍只走 `run_gpt.py`、DeepSeek 仍只走 dsh 会话，HTTP 直连这两族需显式 `allowProtectedFamily`；凭据按项目隔离、只读命令不执行取令牌命令；新增 `references/model-access.md`、`assets/providers.registry.json`（MIT，附 NOTICE）与 `assets/models.config.example.json`；任务开始先 `team scan` 经用户同意才入队（`team.json` 存在即开关）；SKILL 增加第 17~20 条硬规则 |
| 1.6.0 | 2026-10-24 | 去特化：评审单元由"页"改为通用 `units`（文件 / 片段 / diff / 接口 / 单元格 / 页……），`page_map`/`pages_seen`/`title_confirmed` 改为 `units`/`units_seen`/`units_confirmed`；目录工件改用树哈希；DoD、事实包、环境、清理里的文档/排版专用表述移除；schema 强制与零写盘不变 |
| 1.5.0 | 2026-10-24 | 修第二份反馈单 BUG-1~9：评审零写盘（`artifact_access`/`result_capture`）、契约 pin 与漂移（`session.py`）、评审强制 schema 并在 runner 内校验（exit 3，另加 `validate_result.py`）、信封必填 `prior_findings` 由台账生成、事实包拆 constraints/budgets、advisory draft 计入生产（`origin`）、每消息读额度 + runner 自动台账、每轮状态行与中断声明；新增 `schema_for_codex.py`（codex strict 模式派生）与 `assets/facts-pack.example.md` |
| 1.4.0 | 2026-10-24 | 修反馈单 BUG-1~6：额度改实时源（app-server `account/rateLimits/read`），过期样本报 `U` 不再伪造成 100%；新增 `scripts/run_gpt.py` 统一调用入口（默认持久化、运行时解析 codex、前后额度、调用记录）与 `scripts/reap_turns.py`（收尾 `inProgress`）；新增 `references/calling-gpt.md` 与 `assets/call.schema.json`；补 `.ps1` BOM 与 `bin/<hash>` 约束 |
| 1.3.1 | 2026-10-24 | 思考强度不再随档位升降：固定按配置值（`medium`）跑，只有 R 档单次门可降一档并记录；额度杠杆改为"谁生产 / 几遍 / 几次调用 / 范围"，`quota.py` 打印配置强度 |
| 1.3.0 | 2026-10-24 | 额度自适应：新增 `scripts/quota.py`（读 Codex 5h/7d 剩余额度）与 `references/quota-routing.md`（S/A/B/C/R 分档、节奏与周额度否决、12% 视觉门保底、增值清单、单价校准）；GPT 从"固定评审员"改为随额度生产；check_env 与失败矩阵同步 |
| 1.2.0 | 2026-10-23 | 全面英文化、入口压到约 1k tokens；references 合并为 5 个；经验教训固化为规则；删除 CHANGELOG，版本记录并入 README；加入 GitHub 仓库与同步说明 |
| 1.1.0 | 2026-10-23 | 由单文件改为标准 skill 结构（SKILL.md + references + scripts + assets） |
| 1.0.0 | 2026-10-23 | 由 `多模型协作Spec.md` v2.4.1 转为单文件 skill |

早期经验来自 2026-10-20 至 10-24 的多次协作复盘（写作、评审、脚本化交付）；只取协作机制部分。
