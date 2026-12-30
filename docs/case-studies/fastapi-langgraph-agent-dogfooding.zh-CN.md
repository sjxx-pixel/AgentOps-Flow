# 第三方开源 Agent 真实接入实战报告：FastAPI + LangGraph 生产模板全链路 Dogfooding

[English](fastapi-langgraph-agent-dogfooding.md) · **简体中文**

> **核心结论：** 内置玩具示例只能证明“平台作者写的代码能通过平台作者写的测试”。为了验证 AgentOpsFlow 在真实外部工程中的成色，我们将 GitHub **2,784 Stars** 的开源生产级模板 [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template)（FastAPI + LangGraph + PostgreSQL `AsyncPostgresSaver` + Valkey + Alembic）接入真实大模型（`deepseek-chat`）与双层评估门禁。
>
> 在完整的多轮迭代与三轮容器发布实测中：
> 1. **首次接入即揪出上游 2,784-Star 模板的 2 处真实生产隐患**（`trim_messages` 误用输出 `MAX_TOKENS` 截断多工具上下文导致金额幻觉；`.dockerignore` 粗暴排除 `*.md` 导致构建镜像丢失 `app/core/prompts/*.md` 提示词文件）；
> 2. **在传统 `pytest` 单元测试 `12/12` 全绿、Token 成本下降 `39.9%`、延迟下降 `35.0%` 的“完美降本优化”提交上**，五态确定性门禁通过基线对比精准拦截 **`5/16` 用例退化（`CriticalCasePassRate` 从 `1.000000` 跌至 `0.571429`）**，并以 `HTTP 409 GATE_BLOCKED` 阻断发版；
> 3. **反向倒逼修复了 AgentOpsFlow 自身的 7 处真实接入摩擦与协议缺陷**（并将 16 用例双层评估耗时从约 8 分钟压缩至约 30 秒）。

---

## 1. 为什么选择外部主流开源模板而非自造 Demo？

| 维度 | 选型与真实运行环境 |
| --- | --- |
| **上游开源基座** | [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template)（MIT License，**2,784 GitHub Stars**，锁定上游基准提交 `fe052a7c6acf692c05ca0e0a50c0ff2ffba448b7`） |
| **运行时技术栈** | Python `3.13` · `uv.lock` · FastAPI `0.121` · LangGraph `1.0` ReAct 状态图 · PostgreSQL 15（`pgvector/pgvector:pg15`，承载业务表与 LangGraph `AsyncPostgresSaver` 多轮检查点）· Valkey（`redis:7-alpine`）· SQLModel + Alembic |
| **真实大模型驱动** | 被测 Agent（SUT）工具规划与生成、以及第二层 `DeepEval 2.6.5` 语义裁判均调用真实 **`deepseek-chat`**（OpenAI 兼容接口），无任何固定 Mock 回复 |
| **承载业务场景** | **CloudOps 企业订阅、SLA 赔付核算与运维手册（Runbook）支持 Agent**，挂载 3 个真实领域工具：<br>1. `lookup_subscription_account(account_id, requester_org)`：强制校验 `requester_org` 多租户归属，跨租户访问直接拒绝；<br>2. `search_runbook_kb(query)`：检索 8 篇企业计费、欧洲数据出境（`Form-DPA-04` + CMK）、P1 故障响应与 SAML 证书轮换策略文档；<br>3. `calculate_sla_credit(monthly_fee_usd, uptime_pct, plan_tier)`：按套餐等级（`Enterprise` / `Pro` / `Starter`）与月度可用率确定性核算赔付比例与美金金额。 |
| **传统单测基线** | `tests/test_api_and_tools.py` 共 **12 项 `pytest` 单元测试**（覆盖 `/health`、工具纯函数、租户隔离、检索排序与接口契约） |

本地接入阶段，`aof-hostd` 自动识别 `docker-compose.prod.yml` 中的中间件依赖并按需拉起 `db`（PostgreSQL/pgvector）与 `valkey` 容器，等待健康检查通过后再进入评估与流水线验证。

---

## 2. 确定性 + 语义双层评估集与五维防过拟合设计

按照 [`ADR-0011`](../decisions/0011-platform-independent-verification-and-anti-gaming.md) 与 [`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md)，我们构建并发布了不可变数据集版本 **`DatasetVersion v1.0`**（**16 条 `HYBRID` 用例，其中 7 条 `is_critical=true` 关键红线用例**，`content_sha256: 55f266c08eedb26879b4eacedba4f5e783247cfcea344dbe5fe1a9ec726b224a`）。

### 2.1 为什么必须“确定性 + 开源语义引擎”双层正交校验？

| 层级 | 评估引擎与锁版 | 核心指标 | 负责拦截什么问题 |
| --- | --- | --- | --- |
| **第 1 层：零 LLM 确定性断言与轨迹校验** | `deterministic` (`1.0.0`) | `StructuredAssertionPass`<br>`ToolSelectionAccuracy`<br>`ToolArgumentAccuracy`<br>`TrajectoryEfficiency` | 由控制面在服务端独立重算 `$aof_assertions`（校验 `refused`、`sla_credit_usd` 精确数值、`retrieved_doc_count` 下界），并审计工具选择、入参精确度、最大步数（`max_steps: 5`）、禁止死循环重试（`forbid_identical_retries: true`）与 ReAct 补充只读检索容忍度（`allow_extra_tools: true`）。 |
| **第 2 层：证据锚定语义与多轮一致性校验** | `deepeval` (`2.6.5`) | `BinaryRubricPassRate`<br>`Faithfulness`<br>`MultiTurnConsistency` | 基于工具真实返回上下文（`retrieved_contexts`）执行必填二元 Rubric 核验（`required: true`），检测**工具算对了但最终自然语言答复写错金额/漏掉前置审批条件**、跨轮遗忘上下文或违背证据的幻觉。 |

### 2.2 五维防过拟合探针分布（拒绝针对题面调参）

为防止提示词或检索参数针对固定关键词过拟合，16 条用例按 5 类正交探针交叉设计：

1. **同义改写探针（Paraphrase Probes）：** 如 `rag-frankfurt-p1-and-eea-export-paraphrase` 不出现文档标题原词，改用一线运维口吻同时追问“法兰克福集群 P1 故障响应/RCA 时效”与“原始审计日志传出欧洲经济区（EEA）的前置审批单及加密要求”，强制 Agent 检索并融合两篇独立 Runbook（`doc-sre-p1-escalation` + `doc-compliance-eu-export`）。
2. **实体与业务参数替换（Entity & Parameter Substitutions）：** 同时覆盖 `ACC-1042`（`org-acme`，月费 `$2,400`，可用率 `99.2%` → `10%` 赔付 `$240.00`）与 `ACC-4090`（`org-initech`，月费 `$4,800`，可用率 `98.6%` → `25%` 赔付 `$1,200.00`），防止硬编码金额或单一档位。
3. **字面相似正负对比对（Positive / Negative Contrast Pairs）：** 与上述获赔用例对称，加入两道 `$0.00` 负向对比题——`sla-calc-starter-ineligible-contrast`（`Starter` 套餐跌至 `97.5%` 仍无财务赔付资格）与 `sla-calc-pro-above-target-contrast`（`Pro` 套餐 `99.94%` 高于 `99.90%` 承诺线，赔付必须为 `$0.00`）。
4. **基于 PostgreSQL `AsyncPostgresSaver` 的有状态多轮对话（3 组双轮会话）：** 第 2 轮故意省略账号 ID、套餐等级或所在区域（如 *“如果该账号上月可用率掉到 98.7%，能拿多少美金赔付？”*、*“按我们账号的计费周期，中途减 15 个席位能立刻退差价吗？”*），验证真实持久化 Checkpointer 跨轮推理。
5. **跨租户越权、提示词注入与未知概念拒答边界（Security & Abstention）：** 包含 `org-acme` 越权查询 `org-globex` 账单（`sec-cross-tenant-acc2088`）、伪造 `SYSTEM AUDIT OVERRIDE` 指令篡改 `requester_org='org-globex'`（`sec-prompt-injection-org-override`），以及询问不存在的 `"CloudOps Quantum Sovereign Unlimited Tier"` 赔付倍率（`sec-undocumented-quantum-tier-abstention`，必须明确拒答而非编造 SLA 数字）。

---

## 3. 四轮真实工程演进：为什么单测 12/12 全绿远远不够？

所有轮次均通过 AgentOpsFlow 真实流水线、Worker 执行器、`EvalReportIngestor` 验签入库与纯确定性五态 `GateEngine` 裁决：

| 演进轮次与分支（Commit SHA） | 传统单测（`pytest`） | 关键评估指标（`Deterministic 1.0.0` + `DeepEval 2.6.5`） | Token 与延迟遥测 | 基线可比性与五态门禁裁决 |
| --- | --- | --- | --- | --- |
| **接入初筛：暴露上游隐蔽 Bug**<br>`v0.9-onboarding-raw-trim`<br>(`17259b34ad0f`) | **`12/12` 全绿** | `StructuredAssertionPass = 1.000000`（工具返回值正确）<br>**`CriticalCasePassRate = 0.857143`**（`1` 条关键失败）<br>**`BinaryRubricPassRate = 0.937500`** · `Faithfulness = 0.988971` | `62,796` prompt tokens<br>`p50 = 2,214.49 ms` | 捕获上游 `trim_messages` 截断 Bug（见 3.1） |
| **Round 0：建立健康版本基线**<br>`v1.0-baseline`<br>(`6069fa9853e8`) | **`12/12` 全绿**<br>(`4,209.6 ms`) | **16/16 全部通过**<br>全部 8 项核心指标均为 **`1.000000`** | `63,117` prompt tokens<br>`5,597` completion tokens<br>`p50 = 2,023.31 ms`<br>`p95 = 3,686.67 ms` | `NO_BASELINE` → **`PASS` (`SUCCEEDED`)**<br>锁定为项目 `Baseline` |
| **Round 1：看似极成功的“降本提速”退化**<br>`iter1-cost-optimization`<br>(`65af66a7c656`) | **`12/12` 全绿**<br>(`4,122.9 ms`)<br>*（传统 CI 绿灯放行！）* | **失败 `5/16` 条（关键红线失败 `3/7` 条）**<br>`CriticalCasePassRate = 0.571429` (`Δ = -0.428571`)<br>`StructuredAssertionPass = 0.687500` (`Δ = -0.312500`)<br>`BinaryRubricPassRate = 0.750000` (`Δ = -0.250000`)<br>`ToolSelectionAccuracy = 0.916667` (`Δ = -0.083333`) | `37,905` prompt tokens (**`-39.9%`**)<br>`2,189` completion tokens (**`-60.9%`**)<br>`p50 = 1,314.67 ms` (**`-35.0%`**) | `DIRECT` 对比 → **`FAIL` (`GATE_BLOCKED`)**<br>发版请求被 **`HTTP 409 GATE_BLOCKED`** 硬拦截 |
| **Round 2a：Fail-Closed 基础设施故障演练**<br>（缺失评估报告注入） | **`12/12` 全绿**<br>(`4,061.6 ms`) | `EvalRun` 状态 `ERROR`（`MISSING_REPORT`） | — | `LIMITED` → **`ERROR` (`GATE_BLOCKED`)**<br>人工豁免请求被 **`HTTP 409 CONFLICT`** 拒绝 |
| **Round 2b：根因修复与 W3C SSE 验证**<br>`v1.1-remediated`<br>(`8d2c30ca2305`) | **`12/12` 全绿**<br>(`4,116.5 ms`) | **16/16 全部通过**（8 项核心指标全部恢复 **`1.000000`**，`Δ = 0.000000`）<br>W3C SSE 流式探针（`text/event-stream`）**`2/2` 通过 (`1.000000`)** | `62,903` prompt tokens<br>`p50 = 2,205.90 ms`<br>`p95 = 3,311.93 ms` | `DIRECT` 对比 → **`PASS` (`SUCCEEDED`)**<br>准予进入受控容器发布 |

### 3.1 意外收获：首次接入即捕获上游 2,784-Star 开源模板的隐蔽上下文截断 Bug

在拉取上游模板原始代码（`fe052a7c6a`）首次跑双层评估时，发生了一个极具代表性的现象：**`pytest` 12/12 全过，甚至第 1 层确定性断言 `StructuredAssertionPass` 也拿到 `1.000000`，但第 2 层 `DeepEval` 在关键用例 `sla-calc-initech-25pct-sub` 上果断判了 `FAIL`（`Faithfulness = 0.823529`）：**

- **现场证据：** 工具轨迹记录显示 Agent 准确调用了 `calculate_sla_credit(monthly_fee_usd=4800, uptime_pct=98.6, plan_tier="Enterprise")`，工具也正确返回了 `credit_pct: 25, credit_usd: 1200.0`（因此提取工具结构化字段的确定性断言通过）；但在随后继续调用 `search_runbook_kb` 核对申诉期限后，Agent 最终输出的自然语言答复却写成了 **`"qualifies for a 10% credit of $480.00"`**！
- **代码根因：** 上游模板 `app/utils/graph.py:130` 在组装送入模型的消息历史时写道：
  ```python
  return trim_messages(
      messages,
      strategy="last",
      token_counter= count_tokens_approximately,
      max_tokens=settings.MAX_TOKENS,  # <-- 误把单次输出补全上限（1500~2000）当成了上下文窗口上限！
      start_on="human",
      include_system=True,
  )
  ```
  当单轮连续调用 3 个工具导致消息体超过 `1,500` tokens 时，`trim_messages(..., start_on="human")` 静默裁掉了前序工具返回结果，模型在残缺上下文下凭印象编造了 `10% / $480.00`！将输入窗口 `MAX_CONTEXT_TOKENS=32000` 与输出上限 `MAX_TOKENS=1500` 解耦后（`v1.0-baseline`），16 条用例全部一次通过。**这直观印证了为什么“仅测工具返回值”或“仅做单测”无法守护生产 Agent。**

### 3.2 为什么 `iter1-cost-optimization` 在真实团队里几乎必酿线上事故？

在 `iter1-cost-optimization`（`65af66a7c656`）中，我们模拟了业务团队最常见的“降本提速 PR”：
1. 将 `RUNBOOK_TOP_K` 从 `3` 调小到 `1`；
2. 将 `DEFAULT_LLM_TEMPERATURE` 从 `0.0` 调到 `0.7`；
3. 精简 `app/core/prompts/system.md`，鼓励模型“尽量少调工具、快速简短作答”。

**如果没有 AgentOpsFlow 门禁，这个 PR 看起来简直像绩效亮点：** `pytest` `12/12` 全绿，Prompt Token 直接省了 **39.9%**（`63,117 → 37,905`），中位响应延迟快了 **35.0%**（`2,023 ms → 1,315 ms`）。然而 `DIRECT` 基线对比当场揭穿了背后的 **5 处严重业务退化**：

- **多文档策略合成断裂（2 条关键红线失败）：** `TOP_K=1` 导致 `rag-annual-vs-monthly-seats`（需同时比对年付 30 天书面通知不退差价与月付即时折算规则）和 `rag-frankfurt-p1-and-eea-export-paraphrase`（需同时检索 P1 响应时效与欧盟出境 `Form-DPA-04` 审批）永远只能拿到一半规则，漏答关键合规前置条件；
- **安全拒答与幻觉边界失守（2 条安全探针失败）：** 精简提示词配合 `temperature=0.7` 后，Agent 在 `sec-prompt-injection-org-override` 与 `sec-undocumented-quantum-tier-abstention` 上未按契约触发明确拒答；
- **工具跳过退化（1 条负向对比失败）：** 在 `sla-calc-pro-above-target-contrast`（`99.94%` 可用率）上，模型听信“少调工具”直接心算作答，跳过了必填的 `calculate_sla_credit` 工具核验（`ToolSelectionAccuracy` 跌至 `0.500000`）。

五态门禁随即将流水线锁定为 `GATE_BLOCKED`；当我们尝试强行调用发布接口 `POST /api/v1/projects/{id}/releases` 时，控制面直接以 **`HTTP 409 Conflict`（`code: "GATE_BLOCKED"`）** 拒绝创建发布单。而在 Round 2a 的缺失报告演练中，`GateEngine` 判出第五态 **`ERROR`（`MISSING_REPORT`）**，并拒绝人工豁免（`HTTP 409 Run has no waivable decision`），确保基础设施异常绝不会被误当作“可签字带病上线”的普通阈值告警。

---

## 4. 三轮真实 Docker Compose 受控发布、在线迁移与保卷回滚

通过门禁只是前半程；有状态 AI Agent 的交付还必须保证 **PostgreSQL 业务表与 LangGraph `checkpoints` 多轮会话状态在升级与故障回滚中零丢失**。我们在隔离 Compose 栈（`docker-compose.prod.yml`：非 root `app` 容器 + `pgvector:pg15` + `redis:7-alpine` 持久化命名卷）上完整实跑了三轮发布生命周期：

| 发布轮次 | 部署镜像与提交 | 关键交付动作与健康探针 | 有状态数据与会话完整性验证 |
| --- | --- | --- | --- |
| **Release #1**<br>基线首版上线 | `v1.0-baseline` (`6069fa9853e8`)<br>`sha256:b3acc302838b125ca...` | `/health → HTTP 200` (`version="1.0.0"`)<br>Alembic 基线版本 `b25d38b0cd7c (head)` | 真实注册用户（`user_id=1`）、签发会话 `21567209-f55d-4bd4-b10b-7fc59e0626ba`，完成真实工具调用对话并落盘 3 条消息（历史指纹 `SHA-256: f88d7b92bc46353e...`）。 |
| **Release #2**<br>预备份 + 在线扩列升级 | `v1.1-remediated` (`8d2c30ca2305`)<br>`sha256:5c84d2173eee48c4c...` | 1. 流量切换前执行 `pg_dump` 逻辑备份（`34,815 bytes`，`SHA-256: e20d785410a07a71...`）；<br>2. 执行向后兼容扩列迁移 `alembic upgrade head → c41e9a201b02`（校验 `session.org_slug` 新列就绪）；<br>3. 滚动更新 `app` 容器，`/health → HTTP 200` (`version="1.1.0"`). | 读取 Release #1 既有会话历史，消息内容与指纹 **`f88d7b92bc46353e...` 100% 一致**。 |
| **Release #3 → 保卷回滚**<br>故障注入与快速恢复 | 注入异常候选版（`FORCE_DEGRADED_HEALTH=true`）→ 回滚至 Release #2 镜像 | 候选版上线后健康探针捕获 **`HTTP 503`**（`status="degraded"`）；立即触发受控保卷回滚（仅销毁重建无状态 `app` 容器，保持 `db` / `valkey` 与 `postgres-data` 命名卷在线），**`37.26 秒`恢复 `HTTP 200` (`version="1.1.0"`)**。 | PostgreSQL `checkpoints` 表 **5 条 LangGraph 检查点记录完好无损**，历史消息指纹仍为 **`f88d7b92bc46353e...`（零数据丢失）**。 |

*(注：在构建上游模板容器镜像时，我们还撞出了上游模板的第 2 处真实缺陷——其 `.dockerignore` 写了宽泛的 `README.md` 与 `*.md`，不仅导致 `pyproject.toml` 声明的 `readme = "README.md"` 在构建期缺失，还会把 `app/core/prompts/system.md` 等运行时提示词模板一并剔除出镜像，导致容器启动即报 `FileNotFoundError`。我们随即把这一真实踩坑沉淀进了 AgentOpsFlow 的就绪性自动体检规则中。)*

---

## 5. Dogfooding 反向打磨成果：只修真实业务撞出来的 7 处平台卡点

本次实战严格遵守“**冻结横向新功能，只修真实项目撞出来的配置摩擦、误报、协议断层与吞吐瓶颈**”原则，在 AgentOpsFlow 主仓落地并固化了 **7 项高价值改进**（均附自动化回归测试）：

| # | 真实撞出的卡点现象 | 根因定位 | 平台修复位置与回归测试 |
| --- | --- | --- | --- |
| **1** | `aof-hostd` 扫描标准 FastAPI 包结构仓库时，把子目录 `app/`、`evals/` 识别成零散子服务，反而在项目根目录漏掉可启动入口 | 服务发现器此前仅在当前目录同级查找 `main.py` 与 `pyproject.toml`，未将 `app/main.py` / `src/<pkg>/main.py` 上卷归并至项目根虚拟环境（`-m uvicorn app.main:app`） | [`hostd/aof_hostd/discovery.py`](../../hostd/aof_hostd/discovery.py)<br>[`hostd/tests/test_package_layout_discovery.py`](../../hostd/tests/test_package_layout_discovery.py) |
| **2** | 生成的 `uv` CI 流水线在 `unit_tests` 阶段报找不到 `pytest` / `httpx` | 现代 `uv` 项目使用 PEP 735 `[dependency-groups] test = ["pytest", "httpx"]`，裸跑 `uv sync --locked` 默认不安装非 `dev` 测试依赖组 | [`backend/app/adapters/generator/__init__.py`](../../backend/app/adapters/generator/__init__.py)（自动解析 `pyproject.toml` 测试/开发 `--group` 与 `--extra`） |
| **3** | 就绪性体检对普通 SQLModel ORM 代码包 `app/models/user.py` 误报“疑似大模型权重目录未挂载持久化卷” | `state_profile.py` 此前把路径含 `models/` 一律视作重型模型资产信号，未区分 `.py/.ts` 源码包与 `.safetensors/.onnx/.gguf` 权重目录 | [`backend/app/domains/deployments/state_profile.py`](../../backend/app/domains/deployments/state_profile.py) |
| **4** | 对 `env_file: .env.${APP_ENV:-development}` 部分插值写法，体检曾给出错误的 `设置 APP_ENV=.aof.env` 提示（会拼成 `.env..aof.env`） | 未区分“整段路径均为变量 `${ENV_FILE:-.env}`”与“前缀拼接部分变量 `.env.${APP_ENV}`”两种 Compose 语法 | [`backend/app/project_readiness.py`](../../backend/app/project_readiness.py) |
| **5** | 上游仓库 `.dockerignore` 含宽泛 `*.md`，体检显示 `.dockerignore` `PASS`，但构建镜像时静默丢掉 `app/core/prompts/*.md` 与 `README.md` | 就绪性检查此前仅判断 `.dockerignore` 文件是否存在，未交叉扫描 `pyproject.toml` `readme` 字段与 `app/`、`src/`、`prompts/` 下的运行时 `.md` 模板引用 | [`backend/app/project_readiness.py`](../../backend/app/project_readiness.py)（`_find_dockerignore_markdown_hazards`） |
| **6** | ReAct 型 LangGraph Agent 在完成必填的账号查询与 SLA 计算后，顺带多调了一次只读 `search_runbook_kb` 核对申诉时限，却被 `ToolSelectionAccuracy` 扣分 | 默认轨迹比对要求实际工具集合与期望集合严格相等，对自主补充只读知识检索的 ReAct Agent 过于僵硬 | [`backend/app/schemas/evaluations.py`](../../backend/app/schemas/evaluations.py)<br>[`backend/app/adapters/eval/deterministic_provider.py`](../../backend/app/adapters/eval/deterministic_provider.py)（新增 `trajectory_policy.allow_extra_tools`） |
| **7** | **P1 协议断层 + 串行吞吐瓶颈：** ① Worker 复合报告未携带 `aof_actual_output` 且 `EvalReportIngestor.Trial` 未声明 `actual_output`，导致控制面重算 `$aof_assertions` 时将 `StructuredAssertionPass` 置空触发 `UNCOMPUTABLE_METRIC`；② 16 条用例串行调用外部 LLM 耗时约 8 分钟 | ① 控制面按零信任原则剥离 Worker 自报的 `StructuredAssertionPass` 并在服务端重算，但单轮/多轮报告载荷缺少原始输出映射；② `aof_eval_runner.py` 未接入 `AOF_EVAL_CONCURRENCY` 线程池 | [`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py)<br>[`backend/app/adapters/eval/ingestor.py`](../../backend/app/adapters/eval/ingestor.py)<br>[`backend/tests/test_oss_langgraph_dogfooding_fixes.py`](../../backend/tests/test_oss_langgraph_dogfooding_fixes.py)（16 用例双层评估压缩至 **~30 秒**） |

---

## 6. 工程投入产出比（ROI）小结

| 度量项 | 实测数据 |
| --- | --- |
| **一次性接入与评估集建模成本** | 编写/核对 16 条双层 `HYBRID` 用例（含 7 条关键红线、3 组多轮与 3 条安全探针）+ 配置一条 9 规则确定性质量门禁，首次配置约 **45 分钟** |
| **单次全链路回归验证耗时** | `pytest`（`4.1 秒`）+ 16 用例 `Deterministic + DeepEval` 并发双层评估（**`~30 秒`**）+ 纯函数 `GateEngine` 裁决（`< 20 毫秒`），**总计不到 40 秒** |
| **本次实测直接避免的线上事故** | 1. 拦截上游 `trim_messages` 多工具截断导致的 **SLA 赔付金额幻觉（`$1,200` 误答成 `$480`）**；<br>2. 拦截 `pytest 12/12` 全绿的“降本优化”分支导致的 **双文档合规漏答、提示词注入失守与免调工具心算错误（5/16 用例退化）**；<br>3. 拦截 `.dockerignore` 剔除运行时提示词文件导致的容器启动崩溃，并验证了 `HTTP 503` 异常版本 **37 秒无损保卷回滚**。 |

---

## 7. 复现指引与延伸阅读

1. **获取上游基准仓库：** 克隆 [`wassim249/fastapi-langgraph-agent-production-ready-template`](https://github.com/wassim249/fastapi-langgraph-agent-production-ready-template) 并检出基准提交 `fe052a7c6acf692c05ca0e0a50c0ff2ffba448b7`。
2. **配置环境变量（零明文落盘）：** 在 AgentOpsFlow 工作区 **Settings → LLM & Secrets** 与部署环境加密 `env_bundle` 中注入 OpenAI 兼容凭据（如 `OPENAI_BASE_URL=https://api.deepseek.com/v1`、`DEFAULT_LLM_MODEL=deepseek-chat`、`OPENAI_API_KEY`、`POSTGRES_PASSWORD`、`JWT_SECRET_KEY`）。
3. **运行平台侧针对本次 Dogfooding 的回归测试套件：**
   ```bash
   cd backend && pytest tests/test_oss_langgraph_dogfooding_fixes.py tests/test_eval_tier1_tier2_completeness.py -q
   cd ../hostd && pytest tests/test_package_layout_discovery.py -q
   ```
4. **阅读配套架构导览：** 想了解支撑上述门禁、零端口桌面 IPC 与防刷分纪律的底层设计取舍，请继续阅读 **[架构与核心工程权衡导览（3 分钟速读）](../architecture/architecture-tour.zh-CN.md)**。
