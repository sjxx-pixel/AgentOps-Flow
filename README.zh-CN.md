<div align="center">

# AgentOpsFlow

[English](README.md) · **简体中文**

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v0.9.3-brightgreen.svg)](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20Desktop%20%7C%20Docker-informational.svg)](#快速开始)

**开源、本地优先的 AI Agent 回归质量门禁、确定性评估与受控交付工作台。**
无需 GPU 或付费大模型 API 即可本地离线运行，提供零端口 **Windows 桌面端安装包** 与 **Docker Compose** 两种形态。

> **[前往 GitHub Releases 下载 Windows 桌面端（`v0.9.3`）](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)**
> 提供由 GitHub Actions 官方云端构建并附带 SLSA 构建溯源签名与 `SHA256SUMS.txt` 的 NSIS（`AgentOpsFlow_0.9.3_x64-setup.exe`）与 MSI 安装包。安装后**零本地 TCP 端口暴露**即可直接管理本地服务，需要隔离 CI/评估时界面内一键按需拉起 Docker 引擎。

</div>

---

## 为什么需要 AgentOpsFlow？

传统 CI 只能告诉你代码能否编译、接口是否返回 `200 OK`，却**无法发现**改了一句提示词、调小检索深度或切换模型后，Agent 悄悄出现的检索遗漏、工具参数错误、多轮忘上下文或拒答越界。

### 真实示例：单元测试同样 10/10 全绿，AI 质量门禁精准拦下退化版本

在内置的 [`order-support-agent`](examples/order-support-agent/README.md) 示例项目中（每次提交均在 GitHub Actions 中实跑回归），两个分支共享完全相同的传统单元测试；`regressed-ai` 仅把检索深度从 top-3 降为 top-1、关闭停用词过滤并跳过退款原因归一化：

| 分支 | 传统单元测试（Pytest） | Agent 评估（19 条用例，含 9 条关键用例） | 实测关键指标 | 质量门禁与流水线结果 |
| --- | --- | --- | --- | --- |
| `main`（正常 Agent） | **10/10 通过** | **19/19 通过**（0 条关键失败） | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai`（退化 Agent） | **10/10 通过** *（传统 CI 全绿）* | **14/19 通过**（**5/9 条关键失败**） | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *（阻断下游发布）* |

*（仓库另附防过拟合示例 [`grounded-qa-agent`](examples/grounded-qa-agent/README.md)：同样 10/10 单元测试全过，但在同义改写与实体替换探针上仅通过 2/4，被质量门禁直接阻断。如需查看基于外部 **2,784-Star 开源 FastAPI + LangGraph + PostgreSQL/pgvector + Valkey** 项目的完整实盘接入、真实大模型工具调用、确定性+DeepEval 双层门禁拦截与多轮保卷回滚实录，请参阅 **[第三方开源 LangGraph Agent 真实接入实战报告（Case Study）](docs/case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md)**。）*

---

## 三大核心支柱

AgentOpsFlow 聚焦于内网、离线与私有化场景下最核心的三项工程保障：

| 核心支柱 | 核心能力 |
| --- | --- |
| **1. 确定性与组合式开源 AI 评估 + 本地极速内循环** | 内置零 LLM 离线**确定性评估**与柔性 Agent 轨迹指标（`ToolSelectionAccuracy`、`ToolArgumentAccuracy`、`TrajectoryEfficiency`、`ToolRecoveryRate`），自由组合锁版或可覆盖版本的 **DeepEval**（证据锚定 `BinaryRubricPassRate`、`AuthoritativeSemanticCorrectness`、`MultiTurnConsistency`，原生支持本地 Ollama / OpenAI 兼容裁判模型）与 **Promptfoo**（黑盒 HTTP 端到端与红队安全套件）。内置零外部依赖 **Python（`aof-eval-sdk`）与 TypeScript（`@agentopsflow/eval-sdk`）本地 Eval SDK 及 `aof eval` CLI**（`LOCAL_SDK` / `SELF_REPORTED` Fail-Closed 信任隔离），同时提供**零改代码 HTTP SUT 映射（`sut_http`）**与**原生 W3C SSE 流式 SUT 协议适配**，采集真实 `ttft_ms` 与 Token/成本/延迟指标。 |
| **2. 五态 Fail-Closed 门禁、逐条并排 Diff 与数据飞轮** | 纯确定性、无副作用的策略引擎，严格区分 `PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR`，统一编排单元测试、AI 指标与基线退化规则；报告缺失、评估器崩溃、版本漂移或出境拦截自动 Fail-Closed 判 `ERROR` 阻断发版。内置**逐条用例并排 Diff 工作台**（状态翻转筛选、文本并排 Diff、二值 Rubric 逐项翻转、工具轨迹 Diff 与确定性门禁规则归因）与**通用失败日志数据飞轮**（零 Langfuse 依赖导入 OTLP JSON / OpenInference / JSONL，勾选记录 1 键生成 `DRAFT` 回归候选，严格保留 `T4/T5` 观测证据隔离与人审 Oracle 真值锚定）。 |
| **3. 私有优先的受控交付与保卷回滚** | 支持自建内网 **GitLab / Gitea / Codeup / 局域网裸仓**（工作区内网白名单、自定义 CA 证书、独立 SSH 密钥与 Webhook），也支持**零 Git 服务器的一键本地源码快照**（自动排除 `.env` 与密钥）。通过 `compose_guard` 校验本机/SSH 多容器部署、按环境定制 `compose_options`（`PROTECTED` 强制 `@sha256` 锁定），执行流量切换前失败闭环 Schema 迁移与真实备份（SQLite WAL / `pg_dump` / `mysqldump`），并支持保卷自动回滚。 |

### 可选扩展模块

全部按需启用，默认单机栈零额外数据库、零 Redis/Celery、零多余监控容器：

- **本地开发工作区（`aof-hostd`）与 Windows 桌面端：** 自动发现本地 Python/Node 服务、匹配虚拟环境（`venv`/Conda/`uv`）、自动识别并联动拉起 50+ 类 Docker 中间件依赖容器、端口冲突安全避让与完整进程树清理，桌面端基于零端口本机 Named Pipe 通信。
- **通用失败日志飞轮与只读知识 Playbook：** 无需部署 Langfuse 或追踪后端即可将脱敏后的 OTLP JSON、OpenInference Span 与 JSONL 失败日志一键沉淀为 `DRAFT` 回归候选（强制人审与 Oracle 锚定），或通过只读知识连接器（本地文件 UTF-8/GBK、HTTP API、MySQL、Milvus）沉淀 `T1–T5` 版本化知识快照。
- **面向 AI 编程助手的受限 MCP 服务器：** 工作区级 Model Context Protocol 服务（18 项只读/触发工具、可吊销 `aof_tok_` 令牌、无门禁豁免与生产放行权），一键生成 Cursor / Claude Code / Codex / Antigravity 配置。
- **可选可观测性与故障诊断：** 内置离线根因排障、可选本地优先 / 云端脱敏预览确认的 AI 报错诊断，以及可选纯 HTTP 外部 Langfuse 追踪链接与失败轨迹导入。

---

## 工程亮点与 3 分钟架构导览

如需快速评估代码质量与核心架构取舍，建议直接阅读 **[3 分钟架构与工程权衡导览（中文）](docs/architecture/architecture-tour.zh-CN.md)**、**[第三方开源 LangGraph Agent 实战报告](docs/case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md)** 与 **[20 篇 ADR](docs/decisions/)**：

- **AST 强制约束的模块化单体：** [`test_domain_boundaries.py`](backend/tests/test_domain_boundaries.py) 用 Python 标准库 AST 强制校验单向无环域依赖、零跨领域私有导入、单聚合写归属，无 Redis/Celery 过度设计。
- **全仓圈复杂度与文件规模零豁免：** Ruff 在 `backend/app/`、`backend/tests/`、`sdk/python/` 与 `desktop/sidecar/` 全范围严格执行 `C901 <= 15`，[`scripts/check_code_health.py`](scripts/check_code_health.py) 强制执行单文件 `<= 1500 行` / `<= 90 KiB` 上限，**零 per-file 豁免项**。
- **主动做减法与信任域隔离（`ADR-0017`、`ADR-0019`、`ADR-0020`）：** 退役未接线的自研通用 Judge 与校准表（`Alembic 0019`），严格隔离本机自报运行 `LOCAL_SDK`（`Alembic 0024`）与受保护基线/发版权限，并强制隔离 `T4/T5` 线上失败观测与 `T1/T2` 权威真值（`422 ORACLE_ANCHOR_REQUIRED`）。
- **公开 CI 多维实证（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）：** 每次推送同步执行 SQLite 全量后端单测与 Ruff、**真实 PostgreSQL 16** Alembic `0001..0024` 升降级与 ORM 元数据一致性校验、Python/TypeScript Eval SDK 单测、`order-support-agent` 退化拦截演示、本地回环 **W3C SSE SUT + GateEngine** 契约验证，以及前端 TypeScript/Vitest/Vite 构建检查。

---

## 界面预览

### 工作区总览与本地开发服务
![工作区总览与本地开发服务](docs/assets/screenshots/zh-01-dashboard.png)

### 流水线设计器 — 组合式开源评估引擎
![流水线设计器与组合式评估引擎](docs/assets/screenshots/zh-02-pipeline-engines.png)

### 流水线运行与质量门禁判定
![流水线运行与质量门禁判定——10/10 单元测试通过但 AI 质量门禁拦截退化版本](docs/assets/screenshots/zh-03-gate-comparison.png)

### 设置中心 — 私有 Git 白名单、可选 Langfuse 与 MCP
![私有 Git、可选 Langfuse 与 MCP 设置](docs/assets/screenshots/zh-04-settings-integrations.png)

---

## 快速开始

### 方式一：Windows 桌面端（零端口安装包，推荐）

1. **下载安装包：** 前往 **[GitHub Releases（`v0.9.3`）](https://github.com/sjxx-pixel/AgentOps-Flow/releases/latest)** 下载 `AgentOpsFlow_0.9.3_x64-setup.exe`（NSIS，推荐）或 `AgentOpsFlow_0.9.3_x64_en-US.msi` 及同目录 `SHA256SUMS.txt`。
2. **校验云端构建溯源与 SHA-256（可选）：** 所有桌面安装包均仅由受保护 `main` 分支上的版本 Tag 触发 GitHub 官方干净云端环境自动构建（同一流水线完整打包 Tauri 外壳与包含 `backend` + `aof-hostd` + `mcp` + `eval` + `import-failures` 的统一伴随进程），并生成 SLSA 构建溯源证明：
   ```powershell
   gh attestation verify AgentOpsFlow_0.9.3_x64-setup.exe -R sjxx-pixel/AgentOps-Flow
   ```
   *（安全说明：SLSA 构建溯源证明可密码学验证该二进制确实由 GitHub Actions 从公开源码某个精确 Commit 编译生成，但它**不等于 Windows Authenticode 代码签名证书**——在接入 SignPath 或 Azure Trusted Signing 证书前，首次运行仍会出现 Windows SmartScreen 的“未知发布者”提示，建议先执行 `gh attestation verify` 校验无误后再运行。）*
3. **安装并启动：** 打开 **AgentOpsFlow**，通过当前用户独占的本机 Named Pipe 通信（**零本地 TCP 端口暴露**），支持最小化至系统托盘。
4. **授权本地工作目录：** 在 **设置 → 本地宿主** 选择项目目录，即可管理本地服务、虚拟环境、端口冲突与脱敏日志。
5. **按需开启 CI 引擎：** 点击顶部栏 **启动 CI 引擎** 开关，按需拉起隔离 Docker CI/评估执行栈。

### 方式二：Docker Compose（自托管 / Linux / Windows）

**前置环境：** Docker 与 Docker Compose v2、Git、Python 3.12+（初始化本地演示仓）；无需 GPU 或付费大模型 API。

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

- **Windows（PowerShell）：** `.\scripts\quickstart.ps1`
- **Linux / macOS（Bash — 预览脚本）：** `bash ./scripts/quickstart.sh`
- **手动启动：** 复制 `.env.example` 为 `.env`，填入 `JENKINS_ADMIN_PASSWORD` 与 `BOOTSTRAP_ADMIN_PASSWORD`，运行 `python scripts/init_demo_repo.py`，然后执行 `docker compose up -d`（加 `--profile cd` 开启受控部署与回滚节点）。

| 服务 | 本地访问地址 | 默认登录凭据 |
| --- | --- | --- |
| **Web 控制台** | <http://127.0.0.1:15173> | `.env` 中的 `BOOTSTRAP_ADMIN_SUBJECT`（默认 `admin`）与 `BOOTSTRAP_ADMIN_PASSWORD` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | 同工作区登录账号 |
| **Jenkins 控制器** | <http://127.0.0.1:18080> | `.env` 中的 `JENKINS_ADMIN_USER`（默认 `aof_jenkins_admin`）与 `JENKINS_ADMIN_PASSWORD` |

> **PyPI 镜像源提示：** `docker-compose.yml` 默认配置国内 PyPI 镜像源（`PIP_INDEX_URL`、`UV_DEFAULT_INDEX`）；非中国大陆网络环境可在 `.env` 中覆盖为 `https://pypi.org/simple`。

### 5 分钟体验内置对比演示（`main` vs. `regressed-ai`）

1. **连接 Jenkins：** Docker Compose 模式下登录 Jenkins（`http://127.0.0.1:18080`）生成 API Token，并在 **设置** 中保存（`aof_jenkins_admin:<Token>`，地址 `http://jenkins-controller:8080`）。*（桌面端一键启动 CI 引擎时会自动绑定。）*
2. **新建演示项目：** 创建 **本地 Git** 项目指向 `/mnt/demo-repos/order-support-agent`（默认分支 `main`），点击 **测试连接** 与 **探测技术栈**。
3. **导入评估数据集：** 新建数据集（保持 `allow_external_llm = false`），导入 [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl)（19 条用例，含 9 条关键用例）。
4. **配置流水线与门禁：** 在 **流水线** 绑定该数据集版本并保存蓝图；在 **质量门禁** 启用策略要求 `TEST failed <= 0` 且 `EVAL CriticalCasePassRate >= 1`。
5. **依次运行两个分支：** `main` 通过（`PASS` / `SUCCEEDED`）；`regressed-ai` 单元测试 `10/10` 全绿但关键 AI 用例失败 `5/9`（`FAIL` / `GATE_BLOCKED`）。

### 方式三：本地极速内循环 Eval SDK（`aof eval`）与失败日志数据飞轮（`aof import-failures`）

无需启动 Jenkins、零外部 SDK 依赖，即可在秒级完成 Prompt / 工具 / Agent 本地内循环评估，并将线上 OTLP / OpenInference / JSONL 失败日志直接沉淀为受人审治理的回归候选：

```bash
# 本地安装零依赖 Python Eval SDK 与 CLI
pip install -e sdk/python

# 运行本地 Python (.py) 或 TypeScript (.ts/.mjs) 评估套件，并直推至 127.0.0.1 或桌面端零端口管道 (--pipe auto)
aof eval ./evals/refund_suite.py --project demo-app --push --pipe auto

# 预览或一键暂存 OTLP JSON / OpenInference / JSONL 失败日志为 DRAFT 候选（需人审与 Oracle 锚定后方可入集）
aof import-failures ./otlp_failures.json --project demo-app --dataset online-regressions --dry-run
aof import-failures ./otlp_failures.json --project demo-app --dataset online-regressions --pipe auto
```

完整 SDK 与 CLI 用法请参阅 [`sdk/python/README.md`](sdk/python/README.md) 与 [`sdk/typescript/README.md`](sdk/typescript/README.md)。

---

## 架构概览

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

## 最新进展与版本亮点

### 最新已打包版本（`v0.9.3` · Pre-1.0 开发者版）

- **通用失败日志数据飞轮与 Oracle 真值锚定（`ADR-0020`）：** 零 Langfuse 依赖支持 OTLP JSON（`ExportTraceServiceRequest` 多 Span 聚合）、OpenInference / OTel GenAI 与通用 JSONL/JSON 失败日志解析预览（控制台「数据集 → 导入失败日志 / Trace」或 `aof import-failures` / `aof-sidecar import-failures`）、Vault 密钥全量脱敏、按 Trace/输入去重与勾选记录 1 键生成 `DRAFT` 回归候选；严格将线上实际输出与检索片段隔离于 `T4/T5` 观测证据，拒绝盲目审批（`422 ORACLE_ANCHOR_REQUIRED`）。
- **轻量 Python / TypeScript 本地 Eval SDK 与 `aof eval` CLI（`ADR-0019`、`Alembic 0024`）：** 提供零第三方依赖的 `aof-eval-sdk` 与 `@agentopsflow/eval-sdk`，内置 `$aof_assertions` 结构化断言、Agent 工具轨迹与来源归因评分器及自定义 `@scorer`，支持经 `127.0.0.1` HTTP 或零端口桌面 Named Pipe 推送自报结果（`LOCAL_SDK` / `SELF_REPORTED`），严格禁止钉选受保护基线、污染 CI 缓存或授权发布。
- **逐条用例并排 Diff 工作台与门禁规则归因：** 在版本比较页（`GET /projects/{id}/case-diff`）按状态翻转（`PASS → FAIL`、`PASS → UNKNOWN`、`FAIL → PASS`）与核心指标 `Δ` 快速过滤，双栏抽屉支持实际输出多行 Diff、二值 Rubric 逐项翻转、工具调用轨迹变化、确定性质量门规则归因与失败用例 1 键沉淀。

### 近期版本亮点（`v0.9.1 – v0.9.2`）

- **全站控制台与桌面端布局对齐打磨（`v0.9.2`）：** 统一顶栏 6 个控件高度（`34px`）与宽屏内容区对齐、贯通 `64px` 侧边栏/顶栏分割线与默认 `1360×860` 窗口完整展示，重排工作区概览 3 列 Bento 网格使上下列缝与卡片底边严格齐平，并一次性统一项目列表、全局运行、外部知识源、本地开发工作台、流水线设计器、质量门、运行详情、部署、诊断报告及设置全 9 个 Tab 的控件高度与网格基准。

- **28 个公开开源 Agent 骨架回归库与误判 `BLOCKED` 消除（`v0.9.1`）：** 基于 GitHub 上 **28 个真实公开开源 Agent 仓库**（`Dify`、`RAGFlow`、`LiteLLM`、`AutoGen`、`OpenHands`、`LobeChat`、`Flowise`、`AnythingLLM`、`PydanticAI`、`OpenAI Agents`、`DSPy`、`Agno`、`Mastra`、`Smolagents`、`Haystack`、`Chainlit` 等）建立纯静态回归测试集，消除大型 Monorepo 顶层清单被深层子包挤出、`pdm`/`bun`/`conda`/`setup.py` 探测盲区、子目录 Compose 挂载相对路径误判越界，以及可选空环境变量与纯预构建镜像栈被误标 `BLOCKED` 的卡点。
- **零改代码 HTTP SUT 请求/响应映射逃生舱（`sut_http`）：** 内置 OpenAI `/v1/chat/completions`、LangServe `/invoke`、Dify `/v1/chat-messages` 预设及自定义 `POST`/`PUT` 模板（支持 `AOF_SUT_*` 鉴权头安全注入、多轮 `conversation_id`/`thread_id` 会话接力、OpenAI `function.arguments` 与 LangGraph `args` 工具调用自动归一化），让第三方现成 Agent 接口**一行代码不改**即可接入确定性、DeepEval 与 Promptfoo 门禁。
- **受保护分支 GitHub Actions 云端自动构建与 SLSA 溯源签名（[`release-windows.yml`](.github/workflows/release-windows.yml)）：** 仅允许受保护 `main` 分支上的版本 Tag 触发官方云端打包，同一流水线完整打包 Tauri 外壳与 `aof-sidecar`（`backend` + `aof-hostd` + `mcp`），同步发布 `SHA256SUMS.txt` 与支持 `gh attestation verify` 校验的 SLSA 构建溯源证明。

完整技术变更与 `0.9.x` Pre-1.0 版本号校准说明请参阅 [`CHANGELOG.md`](CHANGELOG.md)。

---

## 常见问题（FAQ）

**1. 没有 GPU 或付费大模型 API，可以离线使用吗？**
完全可以。传统 CI、本地开发工作区、版本化数据集、确定性 AI 评估、五态质量门禁、版本对比、受控部署、回滚与离线故障诊断均无需 GPU 或外部大模型 API。

**2. 必须把私有代码推到公有 GitHub 或 Gitee 才能用吗？**
不需要。可直接通过**一键本地源码快照**（自动排除 `.env` 与密钥）跑完整 CI/CD 与部署，或接入内网自建私有 Git（GitLab、Gitea/Forgejo、Codeup、局域网裸仓）。

**3. 默认运行需要额外部署 Langfuse、ClickHouse 或 Redis 吗？**
不需要。内置 OTLP JSON / OpenInference / JSONL 失败日志数据飞轮开箱即用、零外部追踪后端依赖；可选 Langfuse 默认关闭且为纯 HTTP 对接，开发者版零 ClickHouse、零 Redis、零 Celery、零额外监控容器。

**4. 团队版（`v2.0`）和企业版（`v3.0`）目前可用吗？**
当前 `v0.9.3` 交付的是开源 **开发者版**（Pre-1.0 基线）。**团队版（`v2.0`）**（PostgreSQL、Redis、S3/MinIO、多用户 RBAC）与 **企业版（`v3.0`）**（OIDC/SAML、Vault/KMS、Kubernetes 临时执行器、高可用）处于**路线图规划阶段**，尚未实现。详见 [版本形态说明](docs/product/deployment-editions.md) 与 [工程路线图](docs/product/roadmap.md)。

---

## 文档导航

- **[第三方开源 LangGraph Agent 真实接入实战报告（Case Study）](docs/case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md)** — 2,784-Star 外部开源项目双层评估、单测全绿退化拦截与保卷回滚实录
- **[3 分钟架构与工程权衡导览（Architecture Tour）](docs/architecture/architecture-tour.zh-CN.md)** — 核心架构取舍与代码速读指南
- [系统设计](docs/architecture/system-design.md) — 控制面、执行面与适配器边界
- [安全边界](docs/architecture/security-boundaries.md) — 凭据加密、数据出境控制、日志脱敏与信任域
- [架构决策记录（ADR）](docs/decisions/) — 20 篇关键架构取舍记录（`ADR-0001`–`ADR-0020`）
- [Python Eval SDK（`aof-eval-sdk`）](sdk/python/README.md) · [TypeScript Eval SDK（`@agentopsflow/eval-sdk`）](sdk/typescript/README.md)
- [工程路线图](docs/product/roadmap.md) · [版本形态说明](docs/product/deployment-editions.md)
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
| **[OpenTelemetry (OTLP)](https://opentelemetry.io/) & [OpenInference](https://github.com/Arize-ai/openinference)** | Apache-2.0 | 失败日志数据飞轮原生支持的厂商中立 Trace/Span JSON 与语义约定 |
| **[Jenkins](https://www.jenkins.io/)** | MIT | 隔离执行面的 CI/CD 流水线调度器 |
| **[FastAPI](https://fastapi.tiangolo.com/)** | MIT | 控制面 HTTP 与 SSE 接口框架 |
| **[SQLAlchemy](https://www.sqlalchemy.org/) & [Alembic](https://alembic.sqlalchemy.org/)** | MIT | 可移植持久化层与数据库迁移工具 |
| **[Vue 3](https://vuejs.org/) · [Element Plus](https://element-plus.org/) · [Apache ECharts](https://echarts.apache.org/)** | MIT / Apache-2.0 | Web 与桌面端控制台界面及数据可视化 |
| **[Tauri 2](https://v2.tauri.app/)** | MIT / Apache-2.0 | 原生 Windows 桌面端外壳与系统托盘集成 |
| **[Model Context Protocol (MCP)](https://modelcontextprotocol.io/)** | 开放标准 | 面向 AI 编程助手的受限工具与资源接入协议 |

*AgentOpsFlow 是一个独立的开源项目，与上述任何组织或项目均无隶属、背书或赞助关系。所有产品名称、标识及商标均归其各自所有者所有。完整归属与协议条款请查阅 [`NOTICE`](NOTICE) 与 [`LICENSE`](LICENSE)。*
