<div align="center">

# AgentOpsFlow

[English](README.md) · **简体中文**

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v1.9.6-brightgreen.svg)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20Desktop%20%7C%20Docker-informational.svg)](#快速开始)

**开源、本地优先的 LLM 与 Agent 应用一站式开发、评估、质量门禁与受控交付平台。**
提供零端口 **Windows 桌面端安装包** 与 **Docker Compose** 两种运行方式。

> **[前往 GitHub Releases 下载 Windows 桌面端（`v1.9.6`）](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**
> 提供 NSIS（`AgentOpsFlow_1.9.6_x64-setup.exe`）与 MSI 安装包。安装后**无需 Docker 即可立即管理本地项目、虚拟环境、端口与运行日志**；需要执行隔离 CI/评估时，界面内一键开关按需拉起 Docker CI 引擎。

</div>

---

## 为什么需要 AgentOpsFlow？

传统 CI 只能告诉你代码能否编译、接口是否返回 `200 OK`，却**无法发现**改了一句提示词、调小了检索深度或切换模型后，Agent 悄悄出现的检索遗漏、工具参数错误、多轮忘上下文或安全越界。

### 真实示例：单元测试同样 10/10 全绿，AI 质量门禁精准拦下退化版本

在内置的 [`order-support-agent`](examples/order-support-agent/README.md) 示例项目中，两个分支共享完全相同的传统单元测试。`regressed-ai` 分支仅把检索深度从 top-3 降为 top-1、关闭停用词过滤并跳过退款原因归一化：

| 分支 | 传统单元测试（Pytest） | Agent 评估（19 条用例，含 9 条关键用例） | 实测关键指标 | 质量门禁与流水线结果 |
| --- | --- | --- | --- | --- |
| `main`（正常 Agent） | **10/10 通过** | **19/19 通过**（0 条关键失败） | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai`（退化 Agent） | **10/10 通过** *（传统 CI 全绿）* | **14/19 通过**（**5/9 条关键失败**） | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *（阻断下游发布）* |

*（仓库另附防过拟合示例 [`grounded-qa-agent`](examples/grounded-qa-agent/README.md)：同样 10/10 单元测试全过，但在同义改写与实体替换探针上仅通过 2/4，被质量门禁直接阻断。）*

### 核心理念

- **零 GPU、零付费 API 即可开箱使用：** 传统 CI、版本化数据集、确定性评估、五态质量门禁、版本对比、回滚与离线故障诊断均完全在本地离线运行，无需 GPU 或付费大模型 API。
- **私有代码不出本机 / 不上公网：** 既支持内网自建 Git 服务器，也支持**一键打包本地目录快照**直接跑完整 CI/CD 与 AI 评估，无需把私有代码上传到公有 GitHub 或 Gitee。
- **确定性、默认失败关闭（Fail-Closed）质量门禁：** 发版放行权绝不交给不可控的大模型自由发挥。报告缺失、评估器崩溃、引擎版本漂移或出境拦截均判定为 `ERROR` 并自动阻断发布。
- **控制面与执行面隔离：** 控制面只管理配置、加密凭据、审计记录与门禁裁决；构建、测试、AI 评估与部署全部运行在隔离工作节点中。

---

## 核心功能一览

| 模块 | 为开发者带来的实际价值 |
| --- | --- |
| **1. 本地开发工作区** | 自动发现授权目录内的本地 Python / Node.js 项目（结合 `Dockerfile` / `docker-compose` 收敛权威启动入口与端口），精准匹配虚拟环境（`venv` / Conda / `uv` / 外部 `.venv`），**自动识别并在点 `Start` 时联动预拉起 50+ 类 Docker 中间件依赖容器**（精准排除 `build:` 应用与网关防抢端口、外部已有同类实例占端口自动标绿跳过、无 `ports:` 容器自动桥接 `127.0.0.1` 回环端口，支持按项目勾选记忆），支持 Tailscale / 局域网绑定、完整清理进程树，以及统一根因排障弹窗与可选本地/脱敏云端 AI 报错诊断。 |
| **2. 私有 Git 与本地源码快照** | 无需将私有代码上传到公有 GitHub / Gitee：原生支持自建 **GitLab**、**Gitea / Forgejo**、**通用 HTTPS / SSH Git**（云效 Codeup、Coding、Bitbucket、局域网裸仓等），支持管理员配置内网白名单、自定义 CA 证书、独立 SSH 密钥与 Webhook；更支持**一键捕获本地目录快照**（通过内置伴随进程或上传 `.tar.gz`/`.zip`，自动剔除 `.env` 与密钥），**零 Git 服务器**即可跑通完整 CI/CD 与部署。 |
| **3. 统一开源 AI 评估引擎** | 内置零 LLM 离线**确定性评估**与柔性 Agent 轨迹指标（`ToolSelectionAccuracy`、`ToolArgumentAccuracy`、`TrajectoryEfficiency`、`ToolRecoveryRate`），自由组合 **DeepEval**（证据锚定 `BinaryRubricPassRate`、`AuthoritativeSemanticCorrectness`、`MultiTurnConsistency`、RAG 指标，并原生支持本地 Ollama 与 OpenAI 兼容裁判模型）与 **Promptfoo**（开箱即用黑盒 HTTP 端到端与提示词注入、PII 泄露、越狱红队套件）。内置有状态多轮 HTTP SUT 循环与**原生 W3C SSE（`text/event-stream`）流式 SUT 协议适配**（支持 OpenAI、Anthropic 及自定义事件/字段/会话 ID 映射，采集真实 `ttft_ms` 与 Token/成本/延迟用于门禁卡点），支持默认锁版或 `X.Y.Z` 版本覆盖及跨版本可比性校验。 |
| **4. 五态确定性质量门禁与版本对比** | 提供 `PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR` 五态门禁，统一编排单元测试、AI 评估指标与基线退化规则；报告缺失或引擎漂移时自动 Fail-Closed 阻断，支持任意两次运行并排对比、可审计人工豁免，以及内置根因排障指南与本地优先 / 云端脱敏预览确认的 AI 故障诊断。 |
| **5. 受控部署、数据持久化迁移与回滚** | 内置**首次部署依赖与版本定制器**（自由选择自建容器或外部云服务 URL 生成合规 `docker-compose.yml` 与 `.env.example`），支持按环境配置 `compose_options`（勾选启用服务、Compose Profile 与镜像版本 / `PROTECTED` `@sha256` 覆盖），支持本机与远端 Linux SSH 交付、按 key 增量合并加密 `.env` 包、首次部署迁移前自动预拉起基础设施探活、流量切换前**失败闭环 Schema 迁移**（支持 SQLite WAL 备份、卷归档与容器内 `pg_dump` / `mysqldump` 真实备份）、一次性数据初始化与保卷回滚。 |
| **6. 可选生态集成** | 支持对接只读外部知识源（**本地文件**支持中文 UTF-8/BOM/GBK 安全解码、**HTTP API**、**MySQL**、**Milvus**）并结合评估 **Playbook** 辅助生成经人工审核的回归测试用例；支持在设置页直接测试本地/云端模型连接；支持按需连接外部 **Langfuse**（默认零额外容器）；内置 **MCP 服务器**（18 项受限工具、可吊销令牌），一键接入 **Cursor**、**Claude Code**、**Codex** 与 **Antigravity**。 |

---

## 界面预览

### 工作区总览与本地开发服务
一屏掌握平台健康状态、项目列表、近期流水线状态以及本机托管的开发服务。

![工作区总览与本地开发服务](docs/assets/screenshots/zh-01-dashboard.png)

### 流水线设计器 — 组合式开源评估引擎
在可视化的流水线编排界面中，按需组合 **确定性评估**、**DeepEval** 与 **Promptfoo** 引擎，并灵活配置默认锁版或自定义版本。

![流水线设计器与组合式评估引擎](docs/assets/screenshots/zh-02-pipeline-engines.png)

### 流水线运行与质量门禁判定
清晰查看逐条门禁规则的 `PASS` / `FAIL` / `ERROR` 裁决结果——10/10 单元测试通过，但确定性 AI 质量门禁精准拦截退化版本。

![流水线运行与质量门禁判定——10/10 单元测试通过但 AI 质量门禁拦截退化版本](docs/assets/screenshots/zh-03-gate-comparison.png)

### 设置中心 — 私有 Git 白名单、可选 Langfuse 与 MCP
集中配置内网 Git 白名单与自定义 CA 证书、按需接入外部 Langfuse，以及一键为 AI 编程助手生成 MCP 配置。

![私有 Git、可选 Langfuse 与 MCP 设置](docs/assets/screenshots/zh-04-settings-integrations.png)

---

## 快速开始

根据使用场景选择最适合你的启动方式：

### 方式一：Windows 桌面端（零端口安装包，推荐）

适合个人 Windows 开发者，开箱即用，无需先折腾容器即可管理本地项目。

1. **下载安装包：** 前往 **[GitHub Releases（`v1.9.6`）](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)** 下载 `AgentOpsFlow_1.9.6_x64-setup.exe`（NSIS，推荐，内置中文向导）或 `AgentOpsFlow_1.9.6_x64_en-US.msi`。
2. **安装并启动：** 完成安装后打开 **AgentOpsFlow**。桌面端通过本机私有管道通信（**零本地 TCP 端口暴露**），支持最小化到系统托盘后台常驻。
3. **授权本地工作目录：** 进入 **设置 → 本地宿主**（或在仪表盘点击 **发现本地项目**），通过系统目录选择器授权项目文件夹，即可一键启停本地 Python / Node.js 服务、自动排查端口冲突并按需联动拉起 Docker 依赖容器。
4. **按需开启 CI 引擎：** 需要运行隔离 CI、AI 评估或一键本地快照流水线时，点击顶部栏 **启动 CI 引擎** 开关即可按需拉起 Docker CI 栈（需已安装 Docker Desktop，无需克隆平台源码仓库）。

### 方式二：Docker Compose（自托管 / Linux / Windows）

适合 Linux 服务器、WSL2 环境，或需要以自托管 Web 服务方式运行完整平台的用户。

**前置环境：** Docker 与 Docker Compose v2、Git、Python 3.12+（用于初始化演示仓库）；无需 GPU 或付费大模型 API。

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

- **Windows（PowerShell）：**
  ```powershell
  .\scripts\quickstart.ps1
  ```
- **Linux / macOS（Bash — 预览脚本）：**
  ```bash
  bash ./scripts/quickstart.sh
  ```
- **手动 Compose 启动：** 将 `.env.example` 复制为 `.env`，填入 `JENKINS_ADMIN_PASSWORD` 与 `BOOTSTRAP_ADMIN_PASSWORD`，运行 `python scripts/init_demo_repo.py` 后执行：
  ```bash
  docker compose up -d
  ```
- **可选 — 开启受控部署与回滚节点（`--profile cd`）：**
  ```bash
  docker compose --profile cd up -d
  ```
- **Windows 一键启动快捷脚本：** 完成首次 `.env` 初始化后，可直接双击 `launch_platform.bat`，自动拉起含 `--profile cd` 的完整服务栈、联动启动已配对的本机 `aof-hostd` 伴随进程并自动打开浏览器。

| 服务 | 本地访问地址 | 默认登录凭据 |
| --- | --- | --- |
| **Web 控制台** | <http://127.0.0.1:15173> | `.env` 中的 `BOOTSTRAP_ADMIN_SUBJECT`（默认 `admin`）与 `BOOTSTRAP_ADMIN_PASSWORD` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | 同工作区登录账号 |
| **Jenkins 控制器** | <http://127.0.0.1:18080> | `.env` 中的 `JENKINS_ADMIN_USER`（默认 `aof_jenkins_admin`）与 `JENKINS_ADMIN_PASSWORD` |

> **PyPI 镜像源提示：** `docker-compose.yml` 默认配置国内 PyPI 镜像源（`PIP_INDEX_URL`、`UV_DEFAULT_INDEX`）以提升依赖下载速度；非中国大陆网络环境可在 `.env` 中覆盖为 `https://pypi.org/simple`。

### 5 分钟体验内置对比演示（`main` vs. `regressed-ai`）

1. **连接 Jenkins：** Docker Compose 模式下，登录 Jenkins（`http://127.0.0.1:18080`）生成用户 API Token，在 AgentOpsFlow **设置** 中添加 `jenkins` 凭据（格式 `aof_jenkins_admin:<Token>`）并保存地址 `http://jenkins-controller:8080`。*（桌面端点击「启动 CI 引擎」会自动完成绑定。）*
2. **新建演示项目：** 创建 **本地 Git** 项目，仓库路径填 `/mnt/demo-repos/order-support-agent`（默认分支 `main`），点击 **测试连接** 与 **探测技术栈**。
3. **导入评估数据集：** 在 **数据集** 页面新建数据集（保持外部 LLM 访问关闭 `allow_external_llm = false`），导入 [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl)（19 条用例，含 9 条关键用例）。
4. **配置流水线与质量门禁：** 在 **流水线** 页面将该数据集版本绑定到 `eval` 阶段并保存蓝图；在 **质量门禁** 页面启用策略，要求 `TEST failed <= 0` 且 `EVAL CriticalCasePassRate >= 1`。
5. **依次运行两个分支：** 先运行 `main`（`PASS` / `SUCCEEDED`），再运行 `regressed-ai`（10/10 单元测试全过，但 5/9 关键 AI 用例失败 → `FAIL` / `GATE_BLOCKED`）。

---

## 架构概览

AgentOpsFlow 将 **控制面**（状态、门禁策略、加密凭据、审计记录）、**隔离执行面**（构建评估节点与可选交付节点）以及可选的 **本地宿主伴随进程**（`aof-hostd`）清晰分离：

```mermaid
flowchart LR
  subgraph CP["控制面 (桌面端本地管道 或 127.0.0.1)"]
    UI["Vue 3 控制台"] --> API["FastAPI 控制面"]
    API --> DB["SQLite (兼容迁移至 PostgreSQL)"]
    API --> ART["制品与快照存储"]
  end
  subgraph LOCAL["本地开发工作区 (可选)"]
    HOSTD["aof-hostd 伴随进程"] -. "本地服务、端口探测与目录快照" .-> API
  end
  subgraph EP["隔离执行面"]
    J["Jenkins 调度器"]
    J --> U["评估执行节点 (CI + 确定性 / DeepEval / Promptfoo)"]
    J --> T["受控交付节点 (--profile cd · 可选部署)"]
  end
  API --> J
  U -. "JUnit 与评估报告" .-> J
  T -. "本地 / SSH Compose 部署与保卷回滚" .-> TGT["目标运行环境"]
```

---

## 更新日志

### `v1.9.6`
- **Tier 1 & Tier 2 AI 评估体系补全：** 新增证据锚定二值 Rubric（`BinaryRubricPassRate`，支持 `strict_mode=True` 与必选项失败强制归零 `0.000000`）、`AuthoritativeSemanticCorrectness` 与 `MultiTurnConsistency` 的 DeepEval GEval 接入及本地 Ollama / OpenAI 兼容裁判模型适配、有状态多轮 HTTP SUT 执行循环与真实 Token/成本/延迟采集（支持 `GateEngine` 资源门禁卡点）、开箱即用的 Promptfoo v0.109.0 安全/端到端套件（`blackbox_e2e`、`redteam_prompt_injection`、`redteam_pii`、`redteam_jailbreak`），以及零 LLM 柔性 Agent 轨迹指标（`ToolSelectionAccuracy`、`ToolArgumentAccuracy`、`TrajectoryEfficiency`、`ToolRecoveryRate`）。
- **原生 SSE 流式 SUT 协议适配（`sut_protocol` & `sut_sse`）：** 在控制面校验与评测执行器中原生支持 W3C `text/event-stream` 流式被测服务（覆盖 `deterministic`、`deepeval`、`promptfoo` 三大引擎），兼容 OpenAI 流式、Anthropic Messages SSE 及自定义事件名/字段路径/会话 ID 字段映射，内置墙钟超时与 4 MiB 体积保护、自动采集真实首字延迟 `ttft_ms`，无需额外外部桥接服务。
- **评估控制台与执行节点镜像加固：** 在 `Pipeline.vue` 中新增 SUT 协议与 SSE 映射折叠配置，在 `EvaluationDetail.vue` 中新增二值 Rubric 检查清单、Agent 轨迹摘要、多轮对话记录与 Token/延迟/成本汇总卡，并升级执行节点 `Dockerfile` 为分层 `uv` 安装以稳定构建锁定版 `deepeval==2.6.5` 与 `promptfoo@0.109.0`。

### `v1.9.5`
- **4 层本地 Docker 依赖识别、三态端口对账与随应用自动拉起（`aof-hostd`）：** 自动精准识别 50+ 类数据库/连接池、缓存、NoSQL/图数据库、AI 向量库与本地模型推理服务、搜索/时序库、消息队列/Temporal、对象存储/云模拟器、认证/密钥、OTLP/Jaeger 与无头浏览器/文档引擎容器，自动排除 `build:` 应用容器、反向代理网关与一次性迁移任务；拉起前实盘探测外部容器与宿主机原生服务避免撞端口，对未写 `ports:` 的纯容器 Compose 中间件自动桥接 `127.0.0.1` 回环端口，支持随应用 `Start` 自动预拉起与按项目勾选持久记忆（`Alembic 0023`）。
- **首次部署依赖定制器、多环境 Compose 覆盖与真实数据库备份：** 在接入体检面板新增交互式首次部署依赖与版本定制器（支持自建容器或外部云服务 URL 生成合规 `docker-compose.yml` 与 `.env.example`），支持按部署环境勾选服务、开启 Profile 与覆盖镜像版本（`PROTECTED` 强制 `@sha256` 锁定，`Alembic 0022`），补齐首次部署迁移前基础设施预拉起探活与容器内 `pg_dump` / `mysqldump` 真实逻辑备份。
- **全局根因排障弹窗、脱敏 AI 报错诊断与权威入口收敛：** 新增统一故障排障指南弹窗与本地优先 / 云端脱敏预览确认的 AI 根因诊断，收敛 `Dockerfile` / `docker-compose` 权威 Python 启动入口识别并自动清除陈旧报错提示。

### `v1.9.4`
- **智能本地工作区与网络绑定（`aof-hostd`）：** 端到端支持 `--host` 网络监听（`127.0.0.1`、Tailscale、局域网 `0.0.0.0`、自定义 IP）、`--reload`、自定义参数/环境变量、Uvicorn `--factory` 与 `python -m <pkg>` 启动、Windows Conda 前缀 `.venv`、高精度依赖匹配器（支持静态解析启动脚本外部 `.venv`）、实测端口一键纠偏、崩溃快修建议以及 `UNKNOWN` 运行态审计强制释锁。
- **CI/评估、快照、知识库与桌面端全链路加固：** 泛用修复生成 Jenkinsfile 的前端目录探测、Python extras/`requirements*.txt` 安装、集成测试 pytest 退出码 5 保护与无 Dockerfile 禁用 `build_image`；修复组合式 DeepEval/Promptfoo 凭据同步并透出脱敏失败原因；新增 `.aofignore`、`.env.*.example` 与纯公开前端构建 env 白名单、中文 UTF-8 截断/BOM/GBK 解码、SQLite 并发写锁修复、桌面端重启自动对账 `worker_fetch`（`127.0.0.1:18099`）与可选受控部署开关（`--profile cd`）、本地模型 Egress 放行 + 测试连接 + Docker 回环地址重写、MCP 扩展至 18 项工具（含 `get_host_command` 与 `list_source_snapshots`）、Pydantic 字段级校验错误、版本对比拆轴双图、质量门人工复核队列与知识源编辑/启停体验。
- **三层泛用 CD 数据持久化与迁移（ADR-0018）：** 新增 Layer 1 状态画像与持久化卷覆盖体检（嵌入式 SQLite/Chroma/FAISS、外部库、迁移工具、大型模型资产与跨引擎升级提示）；Layer 2 环境持久化策略与流量切换前失败闭环迁移（强制 `shell=False` argv 列表锁入授权快照、内置 `scripts/migrate.py` 多步脚本弹出指引、可选 WAL 安全原子备份与回滚 Schema 兼容性二次确认）；Layer 3 独立一次性数据初始化（默认 `IF_EMPTY`、人工管理员 `BACKUP_AND_REPLACE`、宿主机 WAL 安全打包与环境互斥锁）；同步修复 `env_bundle` 增量合并防清空与 `PENDING_APPROVAL` 审计取消。

### `v1.9.3`
- **前后端多源静态端口发现优化（`aof-hostd`）：** 支持基于前端代理目标（`vite.config.*`、`vue.config.*`、`nuxt.config.*`、`next.config.*`、`package.json` `"proxy"`）自动反推未显式声明端口的后端服务，支持 Python `os.getenv`/Flask/Uvicorn 默认端口、Node `listen`/环境变量默认端口以及 `.env.example` 安全模板、`Dockerfile` `EXPOSE` 与 `docker-compose*.yml` 非基础设施应用服务端口回退（零代码执行且严格不读取 `.env`）。
- **全局双语报错体验与外部虚拟环境校验完善：** 统一重构中英文错误文案与展示层次（清晰双语主标题 + 具体原因详情 + 底部弱化错误码与关联 ID），清理外部虚拟环境路径硬编码占位提示，补充前端提交前校验与精细化后端校验说明。

### `v1.9.2`
- **跨环境本地开发运行时修复（`aof-hostd`）：** 修复 `pnpm` / `yarn` / `npm` 定位顺序（跨自定义全局前缀与 `PNPM_HOME` 优先调用本机已装包管理器而非 `corepack`，消除 `PORT_NOT_LISTENING` 卡死），新增 **外部共享虚拟环境（`external_venv`）** 与桌面端一键选目录，跳过 Windows 商店 `WindowsApps\python.exe` 空壳，支持通过 `~/.conda/environments.txt` 发现未加 `PATH` 的 Conda 环境，并在服务异常退出前强制刷出崩溃日志、卡片直接展示 `PROCESS_EXITED_NONZERO` 与快捷查看日志按钮。

### `v1.9.1`
- **拒答题评估指标自动分流（`registry-v4`）：** 在控制面指标注册表与 DeepEval 执行器中自动识别显式拒答用例，将其自动排除出 `AnswerRelevancy`（并对无上下文拒答题跳过 `Faithfulness`），彻底消除合规拒答在受保护门禁下被 `ZERO_ASSERTION_SCORE` 误伤的问题并节省裁判模型 Token。
- **基线引导与一键重建基线体验：** 在质量门禁 `INCOMPATIBLE_BASELINE` 阻断提示中清晰区分**尚未设置基线（`NO_BASELINE`）**、**数据集版本变更（`INCOMPATIBLE`）**与**配置/引擎不一致（`LIMITED`）**，为管理员提供一键「将本次评估设为基线」快捷入口，并在无基线启用 `BASELINE_DELTA` 策略时给出首跑引导提示。

### `v1.9.0`
- **私有 / 自建 Git 全面支持：** 新增对自建 **GitLab**、**Gitea / Forgejo** 与 **通用 HTTPS / SSH Git**（云效 Codeup、Coding、Bitbucket、局域网裸仓等）的原生接入，支持工作区内网域名/网段白名单、自定义 CA 证书、独立 `git_ssh` 私钥凭据以及 GitLab / Gitea Webhook。
- **本地不可变源码快照 CI/CD：** 支持通过本机伴随进程一键捕获本地目录快照或直接上传 `.tar.gz`/`.zip` 归档（自动排除 `.env`、私钥与构建缓存），**无需 GitHub/Gitee 或任何 Git 服务器**即可运行完整 CI、AI 评估、质量门禁与受控部署。
- **统一开源 AI 评估引擎：** 支持在同一条流水线中自由组合离线**确定性评估**、**DeepEval**（RAG/Agent 语义指标）与 **Promptfoo**（黑盒 HTTP 端到端与 AI 红队安全评测），内置锁版默认版本、可选 `X.Y.Z` 版本覆盖以及引擎版本感知的可比性校验。
- **可选外部 Langfuse 集成：** 支持按需连接已有 Langfuse 实例（默认关闭，不增加任何默认容器），在评估用例上展示追踪链接，并可将线上失败轨迹一键导入为待人工审核的回归用例草稿。

### `v1.8.0`
- **零端口 Windows 桌面端应用：** 发布基于 Tauri 2 的原生 Windows 安装包（NSIS 与 MSI），支持系统托盘后台常驻、内置 `aof-hostd` 伴随进程、一键系统文件夹选择、界面内按需启停 Docker CI 引擎以及交互式新手引导。

### `v1.7.0`
- **面向 AI 编程助手的内置 MCP 服务器：** 内置工作区级 Model Context Protocol 服务，支持可吊销 API 令牌、一键生成 Cursor / Claude Code / Codex / Antigravity 接入配置，以及交互式项目 CI/CD 接入就绪检查清单。
- **受控自动修复提案：** 提供默认关闭、人工审批驱动的修复补丁生成与严格路径/变更规模边界保护。

### `v1.6.0`
- **外部只读知识连接器：** 支持接入 **本地文件**、**HTTP API**、**MySQL** 与 **Milvus** 只读知识源，并生成不可变知识快照。
- **方法论驱动的评估 Playbook：** 内置结构化评估 Playbook 与受治理的测试用例生成工作流，所有候选测试必须经人工审核确认后才可冻结入库。

### `v1.5.0`
- **本地开发工作区（`aof-hostd`）：** 推出面向 Windows 与 Linux / WSL2 的本地伴随进程，支持自动发现本地服务、选择虚拟环境（venv / Conda / `uv`）、自动排查端口冲突并分配推荐或临时端口、停止时完整清理进程树，以及查看自动脱敏的实时日志。

### `v1.3.0 – v1.4.0`
- **并发评估与执行安全加固：** 支持用例级并发评估、多轮（1–5 轮）统计聚合、评估结果缓存、执行来源权限校验、人工复核流程以及升级后的离线/在线故障诊断。

### `v1.1.0 – v1.2.0`
- **多厂商模型与多容器受控交付：** 支持 OpenAI 兼容、Anthropic 与 Gemini 模型配置，新增相对基线变化门禁规则、多容器 Docker Compose 与远端 Linux SSH 部署、加密 `.env` 配置包、GitHub / Gitee Webhook 与中英双语界面。

### `v1.0.0`
- **首个发布版本：** 提供本地优先 CI/CD、SHA-256 版本化数据集、确定性 AI 评估、五态 Fail-Closed 质量门禁、版本对比与保留数据卷回滚。

更多版本细节请参阅 [`CHANGELOG.md`](CHANGELOG.md)。

---

## 常见问题（FAQ）

**1. 没有 GPU 或付费大模型 API，可以离线使用吗？**
完全可以。传统 CI、本地开发工作区、版本化数据集、确定性 AI 评估、五态质量门禁、版本对比、受控部署、回滚与离线故障诊断均无需 GPU 或外部大模型 API。仅当你主动开启 DeepEval 语义评估、LLM 辅助生成测试用例或在线诊断时才需要配置模型接口。

**2. 必须把私有代码推到公有 GitHub 或 Gitee 才能用吗？**
不需要。你可以直接使用**一键本地源码快照**（通过本机伴随进程捕获目录或上传 `.tar.gz`/`.zip`，自动过滤 `.env` 和密钥）把本地代码送入完整的 CI/CD、评估与部署流程，或者接入公司内网自建的私有 Git 服务器。

**3. 启动本地项目遇到端口被占用怎么办？**
本地伴随进程（`aof-hostd`）在启动前会自动探测本机回环端口占用情况。若默认端口已被占用，界面会给出明确提示，并支持一键切换到推荐空闲端口或临时端口，绝不会误杀无关进程；停止服务时则会完整清理整个子进程树。

**4. 默认运行需要额外部署 Langfuse 或监控数据库吗？**
不需要。Langfuse 集成完全可选且默认关闭，不会在默认本地栈中增加 Langfuse、ClickHouse 或 Redis 等额外容器；只有在你主动开启并填入已有外部 Langfuse 地址和密钥时才会通过 HTTP 轻量对接。

**5. 支持公司内网的 GitLab、Gitea 或私有 SSH Git 仓库吗？**
支持。管理员可在 **设置 → Git 与网络** 中配置允许访问的内网域名或 CIDR 网段、上传私有 CA 证书、保存专用 SSH 私钥（`git_ssh`）与受信任主机指纹，随后即可直接接入内网 GitLab、Gitea / Forgejo 或通用 HTTPS / SSH Git 仓库（含云效 Codeup、Coding、Bitbucket 与局域网裸仓）。

**6. 团队版（`v2.0`）和企业版（`v3.0`）目前可用吗？**
当前 `v1.9.6` 交付的是开源 **开发者版（Developer Edition）**（单机桌面端或 Docker Compose）。**团队版（`v2.0`）**（PostgreSQL、Redis、S3/MinIO、多用户 RBAC）与 **企业版（`v3.0`）**（OIDC/SAML、Vault/KMS、Kubernetes 临时执行器、高可用）目前处于**路线图规划阶段**，尚未发布。详细边界请参阅 [版本形态说明](docs/product/deployment-editions.md)。

---

## 文档导航

- [系统设计](docs/architecture/system-design.md) — 控制面、执行面与适配器边界
- [安全边界](docs/architecture/security-boundaries.md) — 凭据加密、数据出境控制、日志脱敏与信任域
- [架构决策记录（ADR）](docs/decisions/) — 关键架构取舍说明
- [版本形态说明](docs/product/deployment-editions.md) — 开发者版交付边界与团队/企业版演进规划
- [中文使用手册](docs/product/user-manual.zh-CN.md) — 从零接入与日常使用分步指南
- [变更日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [安全策略](SECURITY.md)

---

## 致谢与开源协议

AgentOpsFlow 基于 **[Apache License 2.0](LICENSE)** 协议开源。

衷心感谢 AgentOpsFlow 集成或依赖的以下优秀开源项目与开放标准：

| 项目 / 标准 | 开源协议 | 在 AgentOpsFlow 中的作用 |
| --- | --- | --- |
| **[DeepEval](https://github.com/confident-ai/deepeval)** | Apache-2.0 | 可选 RAG 与 Agent 语义评估引擎 |
| **[Promptfoo](https://github.com/promptfoo/promptfoo)** | MIT | 可选黑盒 HTTP 端到端与 AI 红队安全评估引擎 |
| **[Langfuse](https://github.com/langfuse/langfuse)** | MIT（核心） | 可选外部可观测性集成（追踪链接与失败轨迹导入） |
| **[Jenkins](https://www.jenkins.io/)** | MIT | 隔离执行面的 CI/CD 流水线调度器 |
| **[FastAPI](https://fastapi.tiangolo.com/)** | MIT | 控制面 HTTP 与 SSE 接口框架 |
| **[SQLAlchemy](https://www.sqlalchemy.org/) & [Alembic](https://alembic.sqlalchemy.org/)** | MIT | 可移植持久化层与数据库迁移工具 |
| **[Vue 3](https://vuejs.org/) · [Element Plus](https://element-plus.org/) · [Apache ECharts](https://echarts.apache.org/)** | MIT / Apache-2.0 | Web 与桌面端控制台界面及数据可视化 |
| **[Tauri 2](https://v2.tauri.app/)** | MIT / Apache-2.0 | 原生 Windows 桌面端外壳与系统托盘集成 |
| **[Model Context Protocol (MCP)](https://modelcontextprotocol.io/)** | 开放标准 | 面向 AI 编程助手的受限工具与资源接入协议 |

*AgentOpsFlow 是一个独立的开源项目，与上述任何组织或项目均无隶属、背书或赞助关系。所有产品名称、标识及商标均归其各自所有者所有。完整归属与协议条款请查阅 [`NOTICE`](NOTICE) 与 [`LICENSE`](LICENSE)。*
