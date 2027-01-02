# AgentOpsFlow 使用手册与 CI/CD 工作原理指南

> **适用版本**：AgentOpsFlow Developer Edition `v0.9.2+`（Pre-1.0 基线，含 `main` 最新本地 Eval SDK、逐条并排 Diff 工作台与通用失败日志数据飞轮）  
> **适用对象**：个人开发者、AI Agent / RAG / 全栈项目团队  
> **阅读收获**：10 分钟理解 CI/CD 与 AI 质量门禁的核心原理，并掌握从零接入项目、本地极速内循环 Eval SDK、通用 OTLP/OpenInference/JSONL 失败日志数据飞轮、逐条并排 Diff 排查、本地开发工作区托管、外部只读知识与评估 Playbook、MCP 代理接入、自动化测试评估、远端 Linux 服务器发布、环境安全退役与自动回滚的完整实操流程。

---

## 第一章：CI/CD 核心概念与工作原理

### 1.1 什么是 CI / CD？

在没有 CI/CD 之前，开发者的发版流程往往是手工的：在自己电脑改代码 → 手工跑几条测试 → SSH 登录服务器 → 手工 `git pull` → 重启容器 → 祈祷别出 Bug。一旦漏跑测试、环境不一致或改坏线上，排查和回滚都很痛苦。

**CI/CD** 把这套流程拆成两个自动化闭环：

| 术语 | 全称 | 核心目标 | 实际干什么 |
| --- | --- | --- | --- |
| **CI** | Continuous Integration（持续集成） | **尽早发现代码破坏** | 每次代码提交/合入后，自动在干净隔离的沙箱里拉代码、装依赖、跑代码规范检查、跑单元测试和集成测试。 |
| **CD** | Continuous Delivery / Deployment（持续交付 / 持续部署） | **安全、可重复、可回滚地交付上线** | 只有通过全部质量检查的版本，才能被打包构建、安全注入密钥、发布到测试/生产环境，并自动做健康探针验收；探针不通过时自动回滚回上一健康版本。 |

### 1.2 为什么 AI / Agent 项目不能只靠传统 CI/CD？

传统 CI/CD 只能证明 **“程序没有崩溃、接口返回了 HTTP 200”**，但对于 LLM / RAG / Agent 应用，这远远不够：

- 修改了一句 System Prompt、换了一个模型版本、调了一下检索阈值 `top_k` 后，**所有传统单元测试都能 100% 通过**；
- 但上线后，Agent 可能开始**胡说八道（幻觉增加）**、**调错工具参数**、**越界承诺价格/退款**、**多轮对话忘记上下文**，或者**响应延迟翻倍、Token 费用暴涨**。

**AgentOpsFlow 的核心价值**，就是在传统 CI 和 CD 之间嵌入了 **「Agent Eval（自动化 AI 评估） + 确定性质量门禁（Quality Gate） + 版本血缘追溯」**：

> 代码提交 → 传统测试（查程序对不对） → Agent 评估（查 AI 效果有没有退化） → **质量门禁统一裁决** → 门禁放行才允许部署 → 健康探针验收 → 失败自动回滚。

### 1.3 AgentOpsFlow 的系统架构与工作原理

平台采用 **控制平面（Control Plane）与执行平面（Execution Plane）严格分离** 的架构：

```mermaid
flowchart LR
  subgraph User["开发者 / 代码仓库"]
    DEV["开发者 Web UI / Gitee / GitHub"]
  end

  subgraph CP["控制平面 (Control Plane · 127.0.0.1)"]
    UI["Vue 3 控制台 (:15173)"] --> API["FastAPI 控制面 (:18000)"]
    API --> DB["SQLite WAL (PostgreSQL-ready)"]
    API --> GATE["确定性质量门禁 (GateEngine)"]
    API --> VAULT["AES-GCM 加密凭据库 & 日志脱敏"]
  end

  subgraph EP["执行平面 (Execution Plane)"]
    JC["Jenkins Controller (:18080 · 0 执行器)"]
    U["untrusted-eval-1 隔离沙箱\n(Python 3.12 + Node 20 · 无 Docker 权限)"]
    T["trusted-cd-1 受信任发布节点\n(本地构建镜像 + OpenSSH + Compose)"]
    JC --> U
    JC --> T
  end

  subgraph Target["部署目标"]
    SSH["远端 Linux 服务器 / 本地隔离 Compose\n(保留模型卷/数据库卷 + 健康探针 + 自动回滚)"]
  end

  DEV --> UI
  DEV -. "签名 Webhook (可选)" .-> API
  API --> JC
  T -- "SSH 加密流式推送镜像 & 0600 临时 .env" --> SSH
```

**一次完整 CI/CD 流水线的内部流转如下：**

1. **触发与幂等去重**：你在网页点击「触发运行」（或 Gitee/GitHub 推代码触发签名 Webhook），控制面生成唯一 `client_run_token`，记录 `PipelineRun` 状态为 `CREATED -> QUEUED`，防止网络超时重复触发。
2. **隔离沙箱执行 CI + Agent 评估**：Jenkins Controller 本身不执行任何代码（`0` 执行器），而是把任务派发给无特权的 `untrusted-eval-1` 沙箱：
   - **Checkout**：若是私有库，仅在该阶段通过临时 `0700` `GIT_ASKPASS` 拉取精确 `commit_sha`，拉完立即销毁凭证。
   - **Dependency Setup / Lint / Unit Tests**：安装依赖、运行代码检查（如 `ruff`、`import-linter`）与测试（`pytest`/`vitest`），收集 JUnit 报告。
   - **Agent Eval**：平台把绑定版本的数据集写入工作区 `.aof_dataset.jsonl`，执行项目的评测脚本，产出标准 `eval_report.json` 并回传控制面。
3. **五态确定性质量门禁裁决**：`GateEngine` 结合测试报告与评估报告做纯程序化判定（**不把门禁决定权交给不可控的大模型自由发挥**），得出五种结果之一：
   - `PASS`（通过） / `WARNING`（警告） / `FAIL`（指标不达标） / `SKIPPED`（未启用门禁） / `ERROR`（评测崩溃、报告缺失、数据集为空或外部模型不可用）。
   - **`FAIL` 与 `ERROR` 均强制阻止下游发布**；仅管理员可在 `FAIL`（或阻塞型 `WARNING`）时填写审计理由执行人工豁免（`GateWaiver`），`ERROR` 不可豁免。
4. **受信任节点构建、远端部署与健康探针**：
   - 发布前控制面先获取环境互斥锁（CAS 乐观锁，防止两个人同时往同一台服务器发版冲突）。
   - `trusted-cd-1` 拉取该 `commit_sha` 快照，通过 `compose_guard` 静态安全检查 `docker-compose.yml`（拦截 `privileged`、`docker.sock`、越权宿主机目录）。
   - **国内服务器友好流式发布**：如果 Compose 包含 `build:`，在本地高性能机器上完成 `docker compose build`，通过 `docker save | gzip` 经严格主机指纹校验（`StrictHostKeyChecking=yes`）的 OpenSSH 隧道流式导入远端服务器，避免远端服务器拉 Docker Hub 超时或低配内存 OOM。
   - 平台解密环境的 `.env` 密钥包，在远端以 `0600` 权限生成临时 `.aof.env` 执行 `docker compose up -d --no-build --remove-orphans`，命令退出瞬间自动 `rm -f .aof.env` 销毁磁盘明文。
   - 平台通过容器标签与外部网络命名空间/宿主机探针检查 `entry_service` 的 `HTTP`（或 `TCP`）健康接口：通过则标记 `HEALTHY`；失败则**自动切回上一个健康版本的 Commit 快照完成回滚**，全程严禁 `down -v`，100% 保留数据库卷、模型和业务文件。

---

## 第二章：平台全部已实现功能全景清单

以下均为 **Developer Edition（`v0.9.2+` / `main` 基线）** 已落地并经过真实运行或自动化测试验证的功能：

| 导航页面 / 模块 | 核心功能 | 解决什么实际问题 |
| --- | --- | --- |
| **仪表盘 (`Dashboard`)** | 展示系统依赖健康状态（数据库 / 制品存储 / Jenkins）、项目数、近期流水线状态分布，以及配对的 **「新建项目」+「发现本地项目」** 快捷入口 | 一眼掌握本地平台和最近构建的健康全貌，0→1 快速起步 |
| **项目管理与就绪检查 (`Projects` / `ProjectDetail`)** | 支持 GitHub / Gitee（公有及私有库）/ 本地 Git 与 **无 Git 本地开发项目（`LOCAL_ONLY` → 审计绑定 Git）**；连接测试；技术栈与多容器端口/入口自动识别；**CI/CD 接入就绪检查卡片（`ProjectReadinessPanel`）** 按「Agent 自动改造 / 需聊天确认 / 需控制台配置」分组并支持按需开启 Eval / Repair 级联检查；归档隔离与两步确认受控删除 | 摆脱手工摸索首次接入缺漏，杜绝聊天框贴明文密钥，安全管理项目全生命周期 |
| **本地开发工作区 (`Local Dev Workspace` / `aof-hostd`)** | 支持 **Windows 与 Linux（含 WSL2 Ubuntu 实机验证）** 的可选外联宿主伴随进程 `aof-hostd`：一次人工审批配对、授权目录边界内静态发现、确认式无 Shell 启动、进程组/孙进程清理、端口冲突探测，以及 **有界脱敏本地运行日志（「查看日志」抽屉，单实例上限 500 行 / 256 KiB）** | 不用离开控制台即可安全启停本地多服务并查看脱敏运行日志，且不触碰无关宿主机进程 |
| **知识库 (`Knowledge`)** | 支持 `LOCAL_FILE`、`HTTP_API`、`MYSQL_VIEW`、`MILVUS_REST` 4 类只读外部知识源与不可变 `KnowledgeSnapshot`（`T1–T5` 权威分级、覆盖度徽章与缓存键联动） | 把真实业务知识快照以只读、可追溯的方式引入评测与测试设计 |
| **流水线设计 (`Pipeline Designer`)** | 按技术栈自动生成版本化蓝图（`#1, #2...`）；支持阶段开关、自定义命令、超时设置、绑定评估数据集版本、实时预览 Jenkinsfile；兼容导入并原样保留仓库已有 `Jenkinsfile` | 零手写 Jenkinsfile 起步，且每次流水线改动可版本化追溯 |
| **流水线运行 (`Pipeline Runs` / 详情)** | 手动触发、按次跳过 AI 评估开关（`run_eval`）、取消、重试；阶段状态实时同步；基于 SSE 断点续传的可恢复日志流（自动脱敏密钥与轮转旧密钥）；JUnit 测试报告汇总 | 实时看日志不泄露任何密码，刷新断网自动续传 |
| **数据集与数据飞轮 (`Datasets`)** | 不可变 SHA-256 `JSON` / `JSONL` 版本管理；敏感级别与单一权威传递式外部 LLM 出境开关；内置不可变 **评估 Playbook（`core-agent-eval` `1.0.1`）** 与受治理测试智能体；**通用失败日志数据飞轮（「导入失败日志 / Trace」与 `aof import-failures`）** 支持零 Langfuse 依赖导入 OTLP JSON、OpenInference 与 JSONL 失败日志，勾选记录 1 键生成 `DRAFT` 回归候选并强制 `T4/T5` 观测隔离与人审 Oracle 锚定（`422 ORACLE_ANCHOR_REQUIRED`） | 防止敏感数据外泄与“自测自夸”，把线上真实故障高效沉淀为可复现黄金回归题库 |
| **评估与本地内循环 (`Evaluations` / `aof eval`)** | 组合式开源评估引擎（内置零 LLM 确定性断言与柔性轨迹指标 + 锁版或可覆盖版本 DeepEval + Promptfoo）、原生 W3C SSE 与零改代码 `sut_http` 适配；并发用例评估与多轮统计聚合（1–5 轮）；控制面评估缓存；**零外部依赖 Python/TS 本地 Eval SDK + `aof eval` CLI** 秒级本地迭代并直推控制台（`LOCAL_SDK` / `SELF_REPORTED` 严禁污染受保护基线与发布） | 兼顾本地秒级调优与隔离 CI 严格验收，把每次评测精确绑定到 `Commit/Snapshot + DatasetVersion + EngineVersion` |
| **质量门 (`Quality Gates`)** | 版本化策略配置；同时支持传统测试规则（`TEST`）、AI 评估指标（`EVAL`）与绝对/相对基线退化（`BASELINE_DELTA`）；五态判定（`PASS/FAIL/WARNING/SKIPPED/ERROR`）；`UNKNOWN` 必阻断保护与管理员审计豁免 | 在发版前用客观程序规则拦住代码 Bug 与 AI 能力退化 |
| **版本比较与逐条 Diff (`Comparison`)** | **逐条用例并排 Diff 工作台（`GET /projects/{id}/case-diff`）**：按状态翻转（`PASS → FAIL`、`PASS → UNKNOWN`、`FAIL → PASS`）与核心指标 `Δ` 快速筛选，双栏抽屉展示实际输出多行 Diff、二值 Rubric 逐项翻转、工具调用轨迹变化、确定性门禁规则归因与失败用例 1 键沉淀；自动校验可比性（`DIRECT` / `LIMITED` / `INCOMPATIBLE`） | 秒级定位具体哪几条用例触发了门禁阻断，防止拿不同考卷或配置误判效果提升 |
| **部署与环境退役 (`Deployments`)** | 支持 `MANAGED_IMAGE` 与多容器 `REPO_COMPOSE`；本地隔离部署与 **远端 Linux SSH 直发（`REMOTE_SSH_COMPOSE`）**；可配置 HTTP/TCP 探针；加密 `.env` 包与挂载前缀白名单；环境互斥锁；生产人工审批；失败自动回滚与手工一键回滚；**管理员受控「下线退役环境」**（安全清除活跃健康指针以解锁项目删除，完整保留历史发布记录）；双向血缘追溯 | 一键安全发往云服务器、保数据卷自动回滚，并可安全退役下线环境 |
| **诊断与受控修复 (`Diagnostics` / `Remediations`)** | 离线规则诊断 + `FAST`/`DEEP` 分级在线诊断（默认 `deepseek-flash`）；受控自动修复支持项目级允许修改根目录（`RT-02`）、统一 `32 KiB / <=8 文件 / <=400 行` 严格 Git diff 契约与脱敏分类拒收诊断（`RT-05`）、持久化单次修复账本（`Alembic 0018`），以及默认关闭的沙盒外部编码代理适配器 | 快速定位失败根因并在严格边界内生成可审阅、可验证的候选补丁 |
| **设置、安全与 Agent MCP (`Settings`)** | Jenkins 配置、多厂商大模型配置（11 种预设 / 3 种原生协议）、AES-GCM 加密凭据库与精细化脱敏（`RT-03`）、**`Settings -> Local Hosts`** 本地宿主管理、**`Settings -> Agent MCP`**（签发/吊销 `aof_tok_` 令牌并一键复制 Streamable HTTP `/mcp` 或 `python -m app.mcp` stdio 接入配置，暴露 15 项受限工具与 3 项只读资源）、不可变操作审计日志；中英文实时切换与深浅色主题 | 凭据全程加密脱敏，支持外部 AI 编程助手在最小权限边界内安全联动 AgentOpsFlow |

---

## 第三章：从零接入并使用 AgentOpsFlow 操作指南

### 3.1 启动与登录

1. **启动平台**（在项目根目录执行）：
   - **Windows 一键启动（推荐）**：双击或执行 `.\launch_platform.bat`（底层调用 `scripts/launch_platform.py`），默认拉起含部署节点的 5 容器并在健康就绪后自动打开浏览器。
     - 若本机已完成 Windows 或 Linux（含 WSL2 Ubuntu）本地伴随进程 `aof-hostd` 配对，启动器会在后端健康就绪后自动拉起 `aof-hostd run`；未配对时仅输出提示（引导至 **设置 → 本地宿主** `http://127.0.0.1:15173/settings`）并正常启动其余服务。*（暂不支持 macOS 伴随进程。）*
     - **关闭行为区分**：
       - **关闭浏览器**不会停止平台；
       - 在启动器窗口按 **`Ctrl+C`** 关闭平台，会优雅停止 AgentOpsFlow 平台容器（不删除数据卷，不触碰无关进程或容器）；
       - 若 `aof-hostd` 由本启动器自动拉起，按 `Ctrl+C` 会一并停止它，**其托管的本地开发服务也会随之停止**；
       - 若 `aof-hostd` 已由外部终端独立启动，启动器会跳过重复拉起，且**不会在退出时终止该外部 `aof-hostd`**。
     - **常用参数**：`--no-hostd`（不自动拉起已配对 `aof-hostd`）、`--build`（重建镜像）、`--no-cd`（不启动 `jenkins-agent-trusted`）、`--no-browser`（不自动打开浏览器）、`--local`（开发模式原生 FastAPI + Vite）。
   - **手动 Docker Compose 命令**：
     - 仅 CI 与评估（4 容器）：`docker compose up -d`
     - 含部署与回滚完整模式（5 容器）：`docker compose --profile cd up -d`
2. **本地访问地址**（仅绑定 `127.0.0.1` 回环地址，不暴露公网）：

| 服务 | 地址 | 说明 |
| --- | --- | --- |
| **Web 控制台** | <http://127.0.0.1:15173> | 日常所有操作都在这里完成（右上角可切换 `中文` / `English` 与深浅色） |
| **控制面 API / 文档** | <http://127.0.0.1:18000/docs> | FastAPI Swagger 交互式接口文档 |
| **Jenkins 控制台** | <http://127.0.0.1:18080> | 底层执行引擎（通常无需手动操作） |

3. **登录说明**：
   - **工作区 ID（Workspace ID）**：登录页会自动填入默认工作区 ID，**不需要修改**（它是比项目高一层的团队工作空间标识，所有项目共用同一个工作区）。
   - **管理员账号与密码**：保存在本地 `.env` 的 `BOOTSTRAP_ADMIN_SUBJECT` 与 `BOOTSTRAP_ADMIN_PASSWORD`。

### 3.2 首次环境与凭据准备（去「设置与安全」）

1. **Jenkins 执行引擎**（首次配一次）：
   - 在 **凭据库** 新建类型 `Jenkins` 的凭据（密钥格式：`用户名:API-Token`），上方填入 `http://jenkins-controller:8080` 并保存，确认状态灯显示绿色 **「正常」**。
2. **代码仓库凭据**（私有仓库或避免 Gitee 匿名限流必配）：
   - 在 Gitee/GitHub 后台生成一个私人访问令牌（PAT，勾选仓库读取权限）。
   - 在 **凭据库** 新建类型为 `Gitee` 或 `GitHub` 的凭据并粘贴令牌。
3. **远端 Linux 服务器 SSH 凭据**（需远端部署时配）：
   - 在 **凭据库** 新建类型为 `SSH 私钥` 的凭据，粘贴无口令（no passphrase）的 SSH 私钥全文。
4. **（可选）AI 故障诊断大模型端点**：
   - 留空即可免费使用离线规则诊断。
   - 如需 DeepSeek 等大模型深度分析，先在 **凭据库** 新建类型为 `大语言模型` 的凭据存 API Key，再到上方 **「可选模型端点」** 填入端点 URL（如 `https://api.deepseek.com`）、官方模型名（如 `deepseek-flash` 或 `deepseek-chat`）并选择该凭据保存。

### 3.3 接入新项目并生成流水线蓝图

1. 点左侧 **「项目」 → 「新建项目」**：填项目标识（英文 slug）、名称、代码源（Gitee/GitHub/本地）、HTTPS 仓库地址、默认分支（如 `main`）和对应的 Git 凭据。
2. 点进刚建好的项目详情页：
   - 点击 **「测试连接」** 确认仓库可达；
   - 点击 **「识别技术栈」**，平台自动识别语言、框架、测试工具及 `docker-compose.yml` 中的主入口服务与端口（若需调整，可直接在下方覆盖保存 `entry_service` 与 `container_port`）。
3. 点击右上角 **「流水线设计」**：
   - 平台会自动生成默认阶段（如 `checkout`、依赖安装、`lint`、`unit_tests`、`eval`）；
   - 按需开启/关闭阶段、微调命令，如果启用 `eval`，在评估阶段下拉框绑定你的数据集版本；
   - 点击 **「预览」** 确认无误后点击 **「确认保存」**，生成蓝图 `#1`。

### 3.4 配置 Agent 评估数据集与三层质量门禁

#### 第一步：准备数据集（去「数据集」）
1. 点击 **「新建数据集」**，选择所属项目、敏感级别，以及是否 **「允许调用外部大语言模型」**（若含真实客户敏感数据，保持关闭）。
2. 点 **「查看版本」 → 「导入版本」**，上传 `JSONL` 测试集（每行一条用例，包含 `case_key`、`category`、`tags_json`、`is_critical`、`input_json`、`expected_output_json`、`expected_contexts_json` 等字段）。
3. **数据集演进最佳实践（三层防线）**：
   - **第 1 层（离线确定性快检，每次提交必跑）**：测单测、意图路由、工具参数格式、合规禁区、基础检索 `Recall@K`/`MRR`（0 费用、秒级完成）。
   - **第 2 层（真实 LLM + LLM-as-a-Judge，发布前深度评测）**：开启真实大模型调用，结合 DeepEval / 裁判模型评估 **Faithfulness（防幻觉忠实度）**、**Answer Relevancy（回答相关性）**、**多轮一致性** 与 **P95 延迟/费用**。
   - **第 3 层（坏例滚雪球 + 相对基线防退化）**：上线后把遇到的真实坏回答一键沉淀到数据集升级为 `v2/v3`，并在质量门添加相对基线退化规则。

#### 第二步：配置质量门策略（去「质量门」）
1. 顶部选择目标项目，打开 **「启用」** 开关。
2. 添加规则（可混合传统测试与 AI 评估）：
   - **代码层**：来源 `测试`，指标 `failed` `<= 0`（阻止）；`errors` `<= 0`（阻止）。
   - **AI 效果层**：来源 `评估`，指标 `CriticalCasePassRate` `>= 1.0`（关键业务题 100% 通过）；`TaskCompletionRate` `>= 0.9`；`SecurityCheck` `>= 1.0`；`Recall@3` `>= 0.8`。
   - **防退化层**：来源 `基线差值 (BASELINE_DELTA)`，限制核心指标相比当前健康基线不得大幅下跌。
3. 点击 **「保存」** 生效。

### 3.5 配置远端 Linux 服务器部署环境（去「部署」）

1. 顶部选择项目，在 **「部署环境」** 卡片点 **「新建环境」**。
2. 推荐配置项（以典型 `Nginx + FastAPI + MySQL + Redis` 多容器项目为例）：
   - **部署模式**：`仓库多容器 Compose (REPO_COMPOSE)`
   - **Compose 文件**：`docker-compose.yml`；**入口服务**：`nginx`；**容器端口**：`80`
   - **探针模式**：`HTTP`；**健康路径**：`/health`；**就绪路径 (`ready_path`)**：若项目无 `/ready` 接口直接留空
   - **发布目标**：`远端 Linux SSH (REMOTE_SSH_COMPOSE)`
   - **SSH 配置**：填服务器 IP、端口（默认 `22`）、具备 `docker` 权限的用户名、选择 `SSH 私钥` 凭据
   - **主机指纹 (`ssh_known_hosts`)**：在本地终端运行 `ssh-keyscan -p 22 <服务器IP>`，将输出行完整粘贴进来
   - **远端部署目录**：填独立受管目录（如 `/opt/agentopsflow/<项目名>`）
   - **允许的宿主机挂载前缀**：如 `docker-compose.yml` 挂载了大模型或业务存储目录（如 `/opt/my-agent/models`、`/opt/my-agent/storage`），把这些前缀目录填进来放行
   - **加密环境变量 (`.env`)**：每行 `KEY=VALUE` 粘贴线上密钥（若 `docker-compose.yml` 中写了 `env_file: ${ENV_FILE:-.env.prod}`，顺手多加一行 `ENV_FILE=.aof.env`）。
   - **人工审批**：生产环境建议按需勾选「需要人工审批」。

### 3.6 日常发版两步走（以后每次更新只需点两下）

当你或团队成员把新代码合并推送到 Gitee / GitHub 的 `main` 分支后：

1. **跑 CI 与质量门禁**：
   - 点左侧 **「项目」** → 点进目标项目 → 点右上角 **「流水线运行」** → 点 **「触发运行」** → 选最新蓝图和 `main` 分支 → 确认触发。
   - 等待所有阶段变绿、运行状态变为 **「成功」**（可在 **「评估」** 与 **「版本比较」** 查看本次各用例得分与基线对比）。
2. **一键发布到远端服务器**：
   - 点左侧 **「部署」** → 选中目标项目 → 在 **「发布历史」** 卡片点右上角 **「新建发布」**。
   - 选中目标环境（如 `prod-linux-ssh`）和刚刚 **「成功」** 的运行记录 → 确认发布。
   - 平台会自动完成本地构建、SSH 推送镜像、远端更新容器与 `/health` 验收；成功后状态变为绿色 **「健康」**，点击 **「血缘与健康」** 可查看完整追溯链路。

> **进阶全自动（可选）**：在项目详情页底部的 **「Webhook 与自动部署」** 面板绑定 `Webhook 签名密钥`、监听分支（如 `main`）、蓝图与目标环境后，配合公网隧道/反向代理把回调地址填进 Gitee / GitHub Webhook，合入 `main` 即可全自动触发 CI → 质量门 → 远端部署。

### 3.7 使用 Agent MCP 与 CI/CD 接入就绪检查（`v1.7` 新能力）

1. **签发最小权限 Agent 令牌**：管理员登录控制台，前往 **设置 → Agent MCP**，创建 `viewer`（只读）或 `operator`（可触发运行/控制本地服务/提议草稿候选）角色的 `AgentApiToken`（`aof_tok_...`，仅创建时展示一次）。
2. **连接你的外部编程助手**：复制页面提供的 Streamable HTTP（`http://127.0.0.1:18000/mcp`）或 stdio 桥接（`python -m app.mcp --url http://127.0.0.1:18000/mcp`）配置；`aof_tok_` 令牌在普通 REST API 上严格返回 `401`，且无法直接发布生产环境、审批豁免或读取封存金标准答案。
3. **首次接入项目自检**：调用 `get_project_readiness` 工具（或在项目详情页查看 **CI/CD 接入就绪检查** 卡片），系统会只读扫描仓库并区分：可由 Agent 自动补全的合规文件（`Dockerfile`、`.dockerignore`、健康接口等）、需在对话确认的参数，以及必须由你在控制台加密表单配置的敏感密钥（严禁粘贴到聊天框）。

### 3.8 下线退役部署环境（安全解锁项目删除）

当某个项目曾有健康发布（`current_healthy_release_id` 非空）时，平台默认以 `LIVE_DEPLOYMENT_PRESENT` 拦截永久删除，防止线上残留无人管理的容器。待你确认已手动停止或交接外部容器后：
1. 由人类管理员进入 **部署** 页面，在目标环境操作栏点击 **「下线退役环境」**；
2. 填写审计原因并勾选「外部容器/服务已停止或安全交接」确认后提交；
3. 平台仅清除活跃健康指针并记录审计日志（历史 `Release` 记录完整保留，绝不自动停外部容器），随后即可正常执行项目删除预览与受控删除。

### 3.9 使用本地 Eval SDK 与 `aof eval` 快速内循环（无需 Jenkins）

在高频修改提示词、检索参数或工具 Schema 时，不必每次等待完整 CI 构建：
1. 安装零外部依赖的 Python SDK（`pip install -e sdk/python`）或直接使用 Node.js `sdk/typescript`；
2. 用几行代码定义 `Eval(...)` / `defineEval(...)` 套件与内置确定性评分器（`$aof_assertions`、工具轨迹、来源归因）或自定义 `@scorer`；
3. 运行 `aof eval ./eval_suite.py --project <slug> --push --pipe auto`（或 `--api-url http://127.0.0.1:18000`）秒级产出 Wire v1 报告并获得 **逐条并排 Diff 工作台** 直达链接；
4. **治理边界**：本地运行统一由服务端标记为 `LOCAL_SDK` / `SELF_REPORTED`，可参与逐条对比与门禁策略预演，但**绝不能钉选为受保护基线或授权发布**；迭代满意后提交代码触发正式隔离 CI 流水线即可晋升。

### 3.10 通用失败日志数据飞轮（OTLP / OpenInference / JSONL → 回归测试集）

无需额外部署 Langfuse、ClickHouse 或 Redis，即可将线上失败轨迹闭环转化为受治理的回归用例：
1. **控制台交互导入**：进入 **「数据集」** → 打开目标数据集抽屉 → 点击 **「导入失败日志 / Trace」**，上传或粘贴 OTLP JSON（`ExportTraceServiceRequest`）、OpenInference Span 数组或 JSONL 失败日志并点击 **「解析并预览」**；
2. **勾选记录 1 键生成回归候选**：默认仅展示失败/低分记录并自动全选可导入项（服务端已完成工作区 Vault 密钥全量脱敏、空输入拦截与 Trace/输入去重），确认勾选后点击 **「1 键生成回归候选」** 即可批量生成 `DRAFT` 候选；
3. **CLI 批量推送（可选）**：使用 `aof import-failures ./otlp_failures.json --project <slug> --dataset <name> --dry-run` 预检，去掉 `--dry-run` 后直接推送为 `DRAFT` 候选；
4. **保留人审与 Oracle 锚定（防盲目入集污染）**：线上实际输出（`T5`）、工具调用与检索片段（`T4`）严格留档在候选卡片的 **「线上观测证据（T4/T5 · 非期望真值）」** 区域，绝不自动回填为 `expected_output_json`；点击 **「编辑并锚定真值」** 补充期望断言（`$aof_assertions`）或绑定已审批的 `T2` 项目规范条目后，方可由人类操作员审批通过并发布为不可变 `DatasetVersion`。

---

## 第四章：核心运维、安全边界与常见问题（FAQ）

### Q1：服务器上已经手工跑着第一版，第一次切给 AgentOpsFlow 接管怎么不丢数据？
1. **代码目录与数据/模型目录解耦**：在项目 `docker-compose.yml` 里，把大模型和持久化存储改为宿主机固定绝对路径（如 `/opt/my-agent/models:/app/models:ro`、`/opt/my-agent/storage:/app/storage`），把 MySQL/Redis 命名卷显式固定为原有卷名（如 `name: app_mysql_data`）。
2. **仅首次交接时停一次旧容器**：在服务器旧目录执行 `docker compose down`（**绝对不要加 `-v`**）释放 80 端口和容器名，原有数据卷与模型目录 100% 保留。
3. 从接管后的第二版开始，后续升级与回滚全由平台自动平滑完成，**再也不用登录服务器手动 `down`**。

### Q2：如果新版上线后 `/health` 失败，自动回滚会发生什么？数据库会回滚吗？
- **应用容器会自动回滚**：平台自动切回上一个状态为 `HEALTHY` 的 Release 所对应的 `commit_sha` 快照，重新构建/推送并拉起上一版镜像，验证 `/health` 恢复正常后将原失败发布单标为 `ROLLED_BACK`。
- **业务数据卷不会被删除，数据库 Schema 不会自动倒退**：这是工程最佳实践——应用代码回滚与数据库迁移回滚（或快照恢复）必须分离，严禁自动删卷或盲目 `downgrade` 导致线上新增业务数据丢失。

### Q3：质量门显示「阻止（FAIL 或 ERROR）」怎么办？
1. 点进该次运行详情，查看失败阶段与实时日志，以及底部的 **质量门裁决明细**（能看到具体是哪一条规则未达标）。
2. 点左侧 **「诊断」**，选择该次运行发起故障诊断（默认免费离线规则诊断，也可在符合数据外发策略时勾选已配置的 DeepSeek 等模型做深度分析）。
3. 如果是代码或 Prompt 问题，修复后重新推送再跑即可；若确属特殊紧急情况且判定为 `FAIL`（非 `ERROR`），管理员可在运行详情页填写原因执行 **人工豁免（Waiver）**，系统会自动记入不可变审计日志。

### Q4：我的项目用别的 Python 版本（如 3.10 / 3.11 / 3.13）或前后端混排支持吗？
- **部署运行时**：完全由你项目自己的 `Dockerfile` 决定，支持任意 Python / Node / Go / Java 版本。
- **CI 沙箱（`untrusted-eval-1`）**：已内置 `Python 3.12`（默认清华 PyPI 源）与 `Node.js 20 + npm`，蓝图生成器会自动适配仓库根目录及 `frontend/` 子目录的 `package.json`。若需要强绑定特定 Python 版本，可在沙箱安装 `uv` 按 `.python-version` 按需拉取任意版本。

### Q5：平台有哪些默认开启的安全红线？
- **仅本地回环监听**：管理端全部绑定 `127.0.0.1`，禁止无认证访问。
- **凭据加密与全程脱敏**：所有凭据采用 AES-GCM 加密存储，API 仅返回 `********`，SSE 日志与故障诊断自动擦除当前及历史轮转密钥和 `.env` 全部密文值。
- **构建隔离与 Compose 静态审计**：CI 沙箱无宿主机 `docker.sock`；发布前 `compose_guard` 拦截 `privileged: true`、`network_mode: host`、`docker.sock`、未授权宿主机目录及路径穿越。
- **SSH 防中间人攻击**：强制 `StrictHostKeyChecking=yes` + 绑定 `ssh_known_hosts`。
- **数据出境保护**：数据集默认 `allow_external_llm = false`，防止受限或内部数据被意外发送给外部大模型。

---

*更多架构与演进设计详见：[system-design.md](../architecture/system-design.md) · [security-boundaries.md](../architecture/security-boundaries.md) · [enterprise-evolution.md](../architecture/enterprise-evolution.md) · [CHANGELOG.md](../../CHANGELOG.md)*
