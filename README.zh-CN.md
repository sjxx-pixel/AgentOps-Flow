# AgentOpsFlow

[English](README.md)

**面向 LLM 与 Agent 应用的本地优先 CI/CD、确定性 AI 评估、质量门禁与受控交付平台。**

> **预览版发布说明（`v1.5.0-preview.1` — Developer Edition，本地开发工作台 Windows MVP）：** 传统 CI/CD、确定性 Agent 评估、普通（非受保护）OpenAI 兼容协议 LLM Judge 评估、五态确定性质量门禁、版本对比、本地与远端 SSH Compose 部署及保留数据卷回滚、离线与在线故障诊断、Web 控制台登录后人工交互，以及 **Windows 本地开发工作台 MVP**（可选本机伴生守护进程 `aof-hostd`、支持无 Git 起步的 `LOCAL_ONLY`/`GIT_BOUND` 项目、有界静态目录发现、跨根目录归属不变量、受控永久删除、`/archived-projects` 归档视图与只读 `ProjectContextReader` v1）均已**完成真实运行验证**。本地运行日志采集（`Option C`）已**显式禁用**（返回 `501 LOCAL_LOGS_DISABLED`）；Linux/macOS 伴生进程（`P10-D`）、受控自动修复端到端闭环、独立受保护认证评估执行器与外部独立盲测处于**延期状态**，受保护生产 Judge 门禁保持严格 **Fail-Closed**。

---

## 核心痛点：单元测试全绿，不代表 Agent 没有退化

传统 CI/CD 只能证明代码能编译、接口返回 `200 OK`、基础单元测试没挂——却**抓不住 Agent 的语义退化**。改了一句提示词、调小了检索深度、换了模型或删掉参数清洗逻辑后，传统单元测试依然全部通过，但线上开始出现检索遗漏、工具参数错误、多轮忘上下文或安全越界。

### 真实实测案例：同样 10/10 单元测试全过，AI 质量门禁精准拦下退化版本

在内置的 [`order-support-agent`](examples/order-support-agent/README.md) 示例项目（已在本机 Docker Compose + Jenkins 真实容器链路实测通过）中，正常分支与退化分支共享同一套传统单元测试。`regressed-ai` 分支仅将检索数量从 top-3 缩减为 top-1、关闭停用词过滤并跳过退款原因归一化：

| 分支 | 传统单元测试（Pytest） | Agent 评估（19 条用例，含 9 条关键用例） | 实测关键指标 | 质量门禁与流水线结果 |
| --- | --- | --- | --- | --- |
| `main`（正常 Agent） | **10/10 通过** | **19/19 通过**（0 条关键失败） | `TaskCompletionRate = 1.000000`<br>`CriticalCasePassRate = 1.000000`<br>`Recall@3 = 1.000000` · `MultiTurnConsistency = 1.000000` | **`PASS`** → **`SUCCEEDED`** |
| `regressed-ai`（退化 Agent） | **10/10 通过** *（传统 CI 全绿）* | **14/19 通过**（**5/9 条关键失败**） | `TaskCompletionRate = 0.736842`<br>`CriticalCasePassRate = 0.444444`<br>`Recall@3 = 0.772727` · `MultiTurnConsistency = 0.666667`<br>`ToolArgumentAccuracy = 0.875000` | **`FAIL`** → **`GATE_BLOCKED`** *（阻断下游发布）* |

*（仓库另附防过拟合示例 [`examples/grounded-qa-agent`](examples/grounded-qa-agent/README.md)，已通过自动化测试验证：`overfitted` 版本同样 10/10 单元测试全过，但在同义改写与实体替换探针上仅通过 2/4，被门禁直接阻断。）*

### AgentOpsFlow 能帮你做到什么

- **零 GPU、零付费 API 即可跑通主流程：** 传统 CI、SHA-256 数据集版本管理、确定性评估、五态质量门禁（`PASS` / `FAIL` / `WARNING` / `SKIPPED` / `ERROR`）、版本对比、回滚与离线故障诊断均无需 GPU 或外部付费大模型。
- **本地开发工作台（Windows MVP）：** 支持直接从本地目录起步接入项目（`LOCAL_ONLY` → 经审计绑定 `GIT_BOUND`），通过可选的 Windows 本机伴生进程 `aof-hostd` 一次性人工配对后，在不执行仓库代码的前提下完成有界多服务目录发现、跨根目录归属校验、物理端口租约排他与带强确认的受控永久删除。
- **确定性、默认失败关闭（Fail-Closed）的质量门禁：** 绝不把放行/阻断权限交给自由文本 LLM。报告缺失、评估器异常、指标不可计算或证据信任度不足一律判为 `ERROR` 并阻断受保护发布。
- **控制面与执行面隔离：** Web 控制面只管理配置、凭据、审计与门禁裁决，绝不在控制面进程内执行仓库脚本、`pytest` 或 `docker build`；构建评估与可选部署运行在彼此隔离的工作容器中。
- **单机轻量起步、架构平滑演进：** Developer 版默认基于 SQLite 运行，无需 Redis/Celery；同时保留工作区隔离与可移植数据库迁移，便于后续演进至团队/企业版。

---

## 快速开始

### 环境要求

- **Docker 与 Docker Compose v2**（`docker compose version`）
- 宿主机安装 **Git** 与 **Python 3.12+**（用于初始化本地演示仓库）
- 核心流程**无需 GPU 或付费 LLM API**

### 1. 获取仓库并启动本地服务

```bash
git clone https://github.com/sjxx-pixel/AgentOps-Flow.git
cd AgentOps-Flow
```

启动默认 4 个容器（`frontend`、`backend`、`jenkins-controller`、`jenkins-agent-untrusted`）：

- **Windows（PowerShell — 已完成干净环境冷启动实测）：**
  ```powershell
  .\scripts\quickstart.ps1
  ```
- **Linux / macOS（Bash — 预览版仅做脚本静态检查，尚未原生实测）：**
  ```bash
  bash ./scripts/quickstart.sh
  ```

首次运行会自动基于 `.env.example` 生成 `.env`、创建两个独立随机密码（Jenkins 与平台管理员）并收紧 `.env` 权限、初始化 `.local/demo-repos/order-support-agent` 三分支演示仓（`main`、`regressed-ai`、`failing-unit-test`），并仅在 `127.0.0.1` 回环地址启动服务。

- **可选 — 开启受控部署与回滚工作节点：**
  ```bash
  docker compose --profile cd up -d
  ```
- **手动配置 `.env` 说明：** 若未运行快速启动脚本而直接复制 `.env.example`，需在 `.env` 中补充设置 `JENKINS_ADMIN_PASSWORD` 与 `BOOTSTRAP_ADMIN_PASSWORD`，并先运行 `python scripts/init_demo_repo.py` 再执行 `docker compose up -d`。
- **PyPI 镜像源说明：** `docker-compose.yml` 默认将评估工作节点的 `PIP_INDEX_URL` 和 `UV_DEFAULT_INDEX` 指向清华镜像源（`https://pypi.tuna.tsinghua.edu.cn/simple`）；非中国大陆网络可在 `.env` 中覆盖为 `https://pypi.org/simple`。
- **Windows 目录权限提示：** 普通 Windows 用户直接运行即可正常挂载；若在受限沙盒或服务账号下出现容器内 `Permission denied`，执行 `icacls .local\demo-repos\order-support-agent /reset /T` 恢复继承权限。

| 服务 | 本地访问地址 | 默认登录凭据 |
| --- | --- | --- |
| **Web 控制台** | <http://127.0.0.1:15173> | `.env` 中的 `BOOTSTRAP_ADMIN_SUBJECT`（默认 `admin`）与 `BOOTSTRAP_ADMIN_PASSWORD` |
| **API / OpenAPI** | <http://127.0.0.1:18000/docs> | 同工作区登录账号 |
| **Jenkins 控制器** | <http://127.0.0.1:18080> | `.env` 中的 `JENKINS_ADMIN_USER`（默认 `aof_jenkins_admin`）与 `JENKINS_ADMIN_PASSWORD` |

### 2. 复现 `main` 与 `regressed-ai` 对比演示

1. **连接 Jenkins：** 登录 Jenkins（`http://127.0.0.1:18080`）生成用户 API Token；进入 AgentOpsFlow **设置**，新增 `jenkins` 类型凭据（密钥格式 `aof_jenkins_admin:<API-Token>`），保存 Jenkins 地址 `http://jenkins-controller:8080`。
2. **接入演示项目：** 新建 **Local Git** 项目，仓库路径填写 `/mnt/demo-repos/order-support-agent`（默认分支 `main`），点击 **测试连接** 与 **探测技术栈**。
3. **导入评估数据集：** 在 **数据集** 页面新建数据集（保持外部 LLM 访问关闭 `allow_external_llm = false`），导入 [`dataset_v1.jsonl`](examples/order-support-agent/eval/dataset_v1.jsonl)（共 `19` 条用例，含 `9` 条关键用例）。
4. **配置流水线与质量门禁：** 在 **流水线** 页面将数据集版本绑定到 `eval` 阶段并保存生成的流水线蓝图；在 **质量门禁** 页面启用策略，添加 `TEST failed <= 0` 与 `EVAL CriticalCasePassRate >= 1` 两条阻断规则。
5. **依次运行两个分支：** 先触发 `main`（10/10 单测通过 + 19/19 评估通过 → `PASS` / `SUCCEEDED`），再触发 `regressed-ai`（10/10 单测通过，5/9 关键用例失败 → `FAIL` / `GATE_BLOCKED`）。

> **安装耗时与内存占用说明（特定测试环境实测结果，不作为普遍性能保证）：**
> 在本机干净 Windows 测试环境（PowerShell 5.1、Docker Desktop 29.9.2、Compose v5.6.1、Python 3.14.6、Git 2.56.0）下，首次镜像构建约需 3–5 分钟；首次冷缓存下载 Python 依赖包耗时可能超过 5 分钟，缓存预热后的后续运行通常在数十秒内完成。实测容器内存占用为：默认 4 容器冷态空闲 **~868 MiB** / 全负载后 **~1.14 GiB**（`1,170 MiB`）；开启 `--profile cd` 的 5 容器全负载后 **~1.34 GiB**（`1,375 MiB`）。以上数据仅为该特定测试环境的实测观察值，不构成通用性能承诺；实际耗时与资源占用会随操作系统、Docker 虚拟机配置、网络/镜像源速度及项目规模而变化。

---

## 界面预览（官方 Demo 真实运行截图）

以下截图直接采集自本机 Docker Compose + Jenkins 栈运行内置合成演示项目 [`order-support-agent`](examples/order-support-agent/README.md) 的真实界面：

### 1. 确定性质量门禁策略
![质量门禁策略](docs/assets/screenshots/02-quality-gate.png)

### 2. 流水线运行记录（`main` 通过 vs. `regressed-ai` 被质量门禁阻断）
![流水线运行记录](docs/assets/screenshots/01-pipeline-runs.png)

### 3. 版本对比与指标变化图表（`DIRECT` 可直接比较）
![版本对比](docs/assets/screenshots/03-version-comparison.png)

### 4. 受控部署环境与审批护栏
![受控部署环境](docs/assets/screenshots/04-deployments.png)

---

## 系统架构概览

平台将**控制面**（状态、门禁策略、加密凭据、审计记录）与**执行面**（隔离的构建评估节点与可选部署节点）严格拆分：

```mermaid
flowchart LR
  subgraph CP["控制面 (127.0.0.1)"]
    UI["Vue 3 Web 控制台"] --> API["FastAPI 控制面"]
    API --> DB["SQLite (可移植 PostgreSQL)"]
    API --> ART["制品库"]
  end
  subgraph EP["执行面 (隔离工作节点)"]
    J["Jenkins LTS (仅调度)"]
    J --> U["评估执行节点 (CI/评估 · 无 Docker Socket)"]
    J --> T["受控交付节点 (--profile cd · 可选部署)"]
  end
  API --> J
  U -. "测试与评估报告" .-> J
  T -. "本地 / SSH Compose 部署与回滚" .-> TGT["目标运行环境"]
```

核心链路：**接入 Git 仓库 → 导入版本化数据集 → 技术栈探测与流水线蓝图 → 执行 CI + Agent 评估 → 确定性质量门禁 → 版本对比 / 故障诊断 → 受控部署与回滚**。

详细架构设计与安全边界请参阅 [系统设计](docs/architecture/system-design.md)、[安全边界](docs/architecture/security-boundaries.md)、[执行模型](docs/architecture/execution-model.md)、[数据模型](docs/architecture/data-model.md)、[架构决策记录](docs/decisions/) 与 [中文使用手册（基础篇）](docs/product/user-manual.zh-CN.md)。

---

## 能力验证边界（诚实区分实测、自动测试与未验收项）

为避免夸大宣传，以下明确区分“真实容器运行验证”“仅自动化测试验证”和“尚未验收 / 实验性 / 延期”三类状态：

### 1. 真实运行验证（Docker Compose + Jenkins 实机跑通）

- **CI/CD 与 Git 接入：** `127.0.0.1` 回环多容器栈、本地 JWT 登录、AES-GCM 凭据加密与历史轮转密钥脱敏、GitHub/Gitee/本地 Git 接入（含私有 Gitee 检出）、静态技术栈与多容器 Compose 端口/入口探测、带持久化 Python 依赖缓存的隔离评估节点、脱敏可恢复实时日志、JUnit 报告导入及 Gitee 签名 Webhook。
- **确定性 Agent 评估与按次开关：** 不可变 SHA-256 `JSON`/`JSONL` 数据集与外部 LLM 出境阻断、运行级与用例级双层持久化、`order-support-agent` 14 项确定性指标，以及按次跳过 AI 评估（`run_eval` 配合 `allow_skipped_eval`）在真实 Python 仓库 CI 上的运行验证。
- **普通（非受保护）LLM Judge（OpenAI 兼容协议）：** 多厂商模型配置、评估阶段隔离注入凭据、真实 OpenAI 兼容协议在线评估（DeepSeek 实测），以及未配置单价时费用诚实留空（`null`）。
- **五态确定性质量门禁：** `PASS`、`FAIL`、`WARNING`、`SKIPPED`、`ERROR`；绝对阈值与相对基线变化规则；`FAIL`/`ERROR` 阻断发布；`ERROR` 不可豁免；管理员审计豁免；以及自报评估证据尝试发布至受保护环境时的 `409` 拦截。
- **版本对比与双向血缘：** 自动校验数据集哈希与评估器配置的 `DIRECT` / `INCOMPATIBLE` 可比性判断，以及 `Commit ↔ Run ↔ Gate ↔ Eval ↔ Dataset ↔ Release` 双向追溯。
- **受控部署与保留持久卷回滚：** 可选 `--profile cd` 交付节点、本地与远端 Linux SSH 多容器 `REPO_COMPOSE` 部署（严格主机指纹校验）、Compose 静态安全检查、加密 `.env` 注入、可配置 HTTP 健康探针、环境级并发互斥锁（`409`）、生产环境人工审批与保留业务数据卷的回滚。
- **离线与在线故障诊断：** 防提示词注入隔离（分离平台核实事实与脱敏不可信日志）、受限数据集 `403` 出境拦截、人工反馈审计，以及真实云端在线诊断（DeepSeek 实测通过，支持分段超时、输出 Token 预算配置与脱敏失败日志）。
- **Web 控制台与项目流水线工作台：** 已完成登录后人工交互验收，覆盖工作区全局视图、本地开发工作台全流程与 8 步项目流水线工作台（`项目概览 → 流水线设计 → 质量门禁 → 流水线运行 → 评估 → 版本对比 → 部署 → 诊断`），支持 `中文` / `English` 切换与浅色/深色主题。
- **本地开发工作台 MVP（`v1.5`，Windows 宿主机与浏览器实测）：** 支持 `LOCAL_ONLY` / `GIT_BOUND` 统一项目身份（Alembic `0008–0011`）、可选 Windows 伴生进程 `aof-hostd`（`MachineGuid` + DPAPI 身份、Win32 Job Object + `GetProcessTimes`、回环健康探针、物理主机级 `PortLease` 冲突检测）、有界静态目录发现与排除管理、精确/大小写/父子重叠/跨根目录归属不变量、两步受控永久删除（保留兄弟项目、共享凭据/制品与宿主机源码）、`/archived-projects` 归档导航及只读 `ProjectContextReader` v1（`GET /api/v1/projects/{id}/context`）。
- **Windows 干净环境冷启动（`PARTIAL-PASS`）：** 基于干净源码归档在 Windows PowerShell + Docker Desktop 完成端到端实测（`.env` 自动生成、演示仓初始化、空库迁移、Jenkins 连通及 `regressed-ai` CI/评估/门禁阻断；注：首次冷缓存 `main` 运行因下载初始 PyPI 依赖超过脚本 300 秒轮询窗，紧随其后的缓存命中运行完整收口，`main` 分支 `PASS → SUCCEEDED` 已在主 5 容器栈实测通过）。

### 2. 自动化测试验证（本预览版未逐项单独执行真实容器实测）

- **并发用例评估、多轮统计聚合（1–5 轮）、轮次感知 `LIMITED` 可比性与控制面评估缓存：** 已通过后端自动化测试套件验证。
- **Anthropic 与 Gemini 原生协议及 GitHub 签名 Webhook：** 已通过自动化集成测试验证（本预览版实机云端调用基于 OpenAI 兼容接口与 Gitee Webhook）。
- **防过拟合问答示例（`examples/grounded-qa-agent`）、发布授权不可变快照与发布恢复接口：** 已通过前后端自动化测试套件验证。
- **控制面可信评估基础与内部 QA 验证框架：** 指标注册表、校准统计、三态引用导入、持久化人工复核记录、领域依赖边界检查及内部评估 QA 框架均已通过自动化测试套件验证。

### 3. 实验性或已延期（尚未达到生产认证标准）

- **本地运行日志采集（`Option C`，已禁用）：** 伴生子进程标准输出重定向至 `os.devnull`，本地运行日志接口返回 `501 LOCAL_LOGS_DISABLED`（Jenkins CI/CD 流水线日志不受影响）。
- **Linux / macOS 宿主机伴生进程（`P10-D`，延期）：** 待在原生 Linux（`cgroup v2`/PGID）与 macOS（POSIX PGID）环境完成独立实测认证。
- **含活跃部署环境的项目下线（`LIVE_DEPLOYMENT_PRESENT`，延期）：** 存在活跃部署环境的项目在永久删除时继续严格 Fail-Closed 阻断，待后续受控环境退服能力补齐。
- **受控自动修复（实验性 — 尚未端到端闭环）：** 安全护栏（源码路径白名单、受限数据集 `403` 出境阻断、严格零发布/零豁免/零基线权限 `409`）已验证通过；但云模型生成补丁的格式通过率与端到端验证闭环尚未跑通，远程 Git 仓库亦需人工推送修复分支后方可触发验证。请勿将其视为开箱即用的全自动补丁能力。
- **独立 Linux 受保护评估执行器（延期）：** 尚未接入容器拓扑，受保护生产 Judge 发布继续保持严格 **Fail-Closed**。
- **外部独立盲测与消融实验（阻塞 / 延期）：** 需外部封存数据集与独立人工裁决完成后方可声明生产级 Judge 认证。
- **默认本地栈下的 OCI 镜像构建模式（`MANAGED_IMAGE`）：** 依赖外部 BuildKit 服务（未内置于默认本地栈），当前已验证的交付方式为 `REPO_COMPOSE`。
- **原生 Linux / macOS 冷启动（`scripts/quickstart.sh`）：** 仅完成静态脚本审查，尚未在原生 Linux/macOS 宿主机实测。
- **后续版本形态：** 团队版（PostgreSQL、Redis、S3/MinIO、多用户 RBAC）与企业版（OIDC/SAML、Vault/KMS、Kubernetes 临时执行器、高可用）仅为路线规划。

---

## 已知限制

- **受控自动修复范围限制：** 允许修改的源码路径目前仅限顶层 `app/`、`src/`、`prompts/`、`contexts/` 目录，且云模型输出的统一 diff 仍可能被严格补丁校验拒收。
- **短密钥脱敏过匹配：** 工作区脱敏对活跃与历史轮转密钥做子串匹配，若曾录入极短测试密钥可能误伤无关短词。
- **单机多实例 Compose 项目名：** `docker-compose.yml` 固定了 `name: agentopsflow`，单机并行启动多套实例时需传 `-p <项目名>` 并在 `.env` 中调整端口。

---

## 工程文档与路线图

完整开发记录、验收证据、问题台账与预览版后规划详见仓库内文档：

- [变更记录](CHANGELOG.md) — 分版本功能清单与验证口径说明
- [产品路线图](docs/product/roadmap.md) · [开发进度](docs/development/progress.md) · [任务与延期台账](docs/development/tasks.md) · [问题记录](docs/testing/issue-log.md)
- [版本形态边界](docs/product/deployment-editions.md) · [许可证与命名审计](docs/product/license-and-naming-audit.md)
- [中文使用手册（基础篇）](docs/product/user-manual.zh-CN.md)

---

[Apache-2.0 许可证](LICENSE) · [贡献指南](CONTRIBUTING.md) · [安全问题报告](SECURITY.md) · [变更记录](CHANGELOG.md)
