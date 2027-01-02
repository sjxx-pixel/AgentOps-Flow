# 架构与核心工程权衡导览（3 分钟速读）

[English](architecture-tour.md) · **简体中文**

本文面向直接审阅代码库与系统设计的工程师，浓缩 AgentOpsFlow 最核心的 **5 项架构取舍**，并给出对应的源码与自动化守卫文件。完整规范请参阅 [系统设计](system-design.md)、[安全边界](security-boundaries.md)、[全部 20 篇 ADR](../decisions/) 以及 **[第三方开源 LangGraph Agent 真实接入实战报告](../case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md)**。

---

## 1. 模块化单体 + AST 强制单向域依赖，拒绝过早微服务与 Celery（[`ADR-0001`](../decisions/0001-modular-monolith-without-celery.md)）

作为面向本地与内网私有化优先的研发底座，Developer 版刻意采用**单一 FastAPI 控制面进程 + 组合根周期调谐器（[`backend/app/reconciliation.py`](../../backend/app/reconciliation.py)）**，不引入 Redis、Celery 或多服务 RPC 运维负担：所有调度意图、幂等键（`Idempotency-Key`）、环境互斥锁与外部执行令牌（`client_run_token`）均持久化在关系型数据库中，进程重启只会推迟下一次轮询，不会丢失任务或重复触发构建/部署。

- **深模块（Deep Modules）、零透传胶水层：** 领域不变量、状态机与 SQLAlchemy 事务直接内聚在 `backend/app/domains/<domain>/`，外部集成统一收敛于 `backend/app/adapters/` 的 `Protocol` 接口，不设空洞的 `repositories/`、`services/`、DTO 转换层或内存事件总线。
- **标准库 AST 静态架构守卫：** [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py) 在每次测试时解析 `app/domains/` 与 `app/core/` 全部 AST，机械化强制执行：
  - 严格单向无环域依赖（`audit` / `workspaces` / `projects` ← `evaluations` ← `quality_gates` ← `deployments` ← `pipelines`）；
  - 零跨领域违规导入与零跨领域私有符号（`_` 前缀）调用（历史豁免基线已清零：`frozenset()`）；
  - 核心 ORM 聚合根单一写归属（`AGGREGATE_OWNERS`），审计写入唯一经过 `audit.append`；
  - 严禁将领域业务策略下沉到 `app/core/` 伪装解耦。
- **全仓圈复杂度与文件规模零豁免：** [`backend/pyproject.toml`](../../backend/pyproject.toml) 在 `backend/app/` 与 `backend/tests/` 全范围强制执行 Ruff `C901 <= 15`，[`scripts/check_code_health.py`](../../scripts/check_code_health.py) 在 CI 中对全仓 `.py`、`.ts`、`.vue`、`.rs` 生产源码强制执行 `<= 1500 行` 且 `<= 90 KiB` 上限与零重复 Worker 脚本检查，**零 per-file 豁免项**。

---

## 2. 控制面 / 执行面物理隔离 + 五态 Fail-Closed 确定性门禁（[`ADR-0002`](../decisions/0002-jenkins-jcasc-trust-split.md), [`ADR-0004`](../decisions/0004-deterministic-five-state-quality-gate.md), [`ADR-0012`](../decisions/0012-protected-delivery-and-executable-provenance.md)）

- **API 进程零不可信代码执行：** FastAPI 控制面仅负责鉴权、加密凭据、不可变快照、门禁裁决与审计账本；代码检出、依赖安装、单测、AI 评估、镜像构建与容器部署全部下发至隔离执行节点（`untrusted-eval` 无 Docker 套接字，与拥有受控部署权限的 `trusted-cd` 物理分池；Jenkins Controller 保持 `0` executor）。
- **纯确定性五态 `GateEngine`：** 发版放行权绝不交给自由文本 LLM 裁决。[`backend/app/domains/quality_gates/engine.py`](../../backend/app/domains/quality_gates/engine.py) 无任何外部 I/O 副作用，严格区分 `PASS`、`FAIL`、`WARNING`、`SKIPPED`、`ERROR` 五种裁决：评估报告缺失、评估器崩溃、空数据集、引擎版本或数据集哈希漂移、出境策略阻断一律 Fail-Closed 判为 `ERROR`（不可通过常规业务豁免绕过），直接阻断受保护环境发布。
- **跨信任边界实时重验且外部 I/O 零持锁：** 在门禁评估、人工审批与部署派发前，系统在短事务外重新校验实时数据库状态、不可变授权快照（`authorization_snapshot_sha256`）与 Compose/镜像摘要，绝不跨 Git/Jenkins/LLM 网络调用持有数据库连接或事务锁。

---

## 3. `ADR-0017` 主动做减法：砍掉自研通用 Judge，只守“协议 / 基线 / 门禁 / 血缘”（[`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md)）

在 `v1.4–v1.6` 阶段，项目曾探索过内置通用 LLM Judge 与定制 `JudgeCalibration` 校准表。在 [`ADR-0017`](../decisions/0017-unified-oss-eval-engines-and-observability.md)（迁移脚本 `Alembic 0019`）中，我们**主动删除并退役**了自研通用裁判与未闭环校准表（`universal_llm_judge.py`、`protected_judge.py`、`protected_runner.py` 及 `judge_calibrations` 表），把工程复杂度收缩到平台真正不可替代的四件事——**统一评估协议、基线可比性校验、确定性门禁、全链路血缘**：

- **组合式开源评估引擎与指标所有权隔离：** 内置零 LLM `deterministic` 结构化断言（`$aof_assertions`）与柔性 Agent 轨迹指标（`ToolSelectionAccuracy`、`ToolArgumentAccuracy`、`TrajectoryEfficiency`、`ToolRecoveryRate`，支持 ReAct 补充检索 `allow_extra_tools`），按需组合锁版或精确 `X.Y.Z` 覆盖的 **DeepEval**（`BinaryRubricPassRate`、`Faithfulness`、`MultiTurnConsistency` 等）与 **Promptfoo**（红队与黑盒套件）；[`metric_registry.py`](../../backend/app/domains/evaluations/metric_registry.py) 强制各引擎指标归属互不重叠，杜绝把确定性校验修正伪装成模型裁判能力。
- **Worker 原生 W3C SSE 流式 SUT 适配：** [`aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py) 直接在单次有界流中解析 `text/event-stream`，采集真实首字延迟 `ttft_ms`、Token 与工具轨迹，并支持按 `AOF_EVAL_CONCURRENCY` 并发采样与评估，无需额外部署流式代理服务。
- **零额外容器的可选可观测性与通用失败日志飞轮（[`ADR-0020`](../decisions/0020-vendor-neutral-failure-trace-flywheel.md)）：** 内置 [`trace_import.py`](../../backend/app/adapters/observability/trace_import.py) 与 [`failure_flywheel.py`](../../backend/app/domains/evaluations/failure_flywheel.py) 无需 ClickHouse/Kafka/Langfuse 即可直接将 OTLP JSON（`ExportTraceServiceRequest`）、OpenInference Span 与 JSONL 失败日志归一化并脱敏暂存为 `DRAFT` 候选，严格将线上输出隔离为 `T4/T5` 观测证据并在人工完成 Oracle 真值锚定前拦截盲目审批（`422 ORACLE_ANCHOR_REQUIRED`）；外部 Langfuse 保持纯 `httpx` 且默认关闭。
- **轻量本地内循环与严格信任隔离（[`ADR-0019`](../decisions/0019-local-eval-sdk-and-self-reported-inner-loop.md)）：** 零依赖 Python（`sdk/python`）与 TypeScript（`sdk/typescript`）本地 Eval SDK 通过 `POST /api/v1/projects/{id}/local-eval-runs` 秒级推送结果直达逐条并排 Diff 工作台（[`case_diff.py`](../../backend/app/domains/quality_gates/case_diff.py)），同时由服务端强制赋予 `origin = "LOCAL_SDK"` / `trust_level = "SELF_REPORTED"`，无条件禁止钉选受保护基线、污染 CI 缓存或授权发版。

---

## 4. 零端口桌面安全边界：Named Pipe + Owner-Only DACL + Win32 Job Object 零孤儿进程（[`ADR-0006`](../decisions/0006-repo-compose-ssh-delivery-and-webhooks.md), [`ADR-0013`](../decisions/0013-local-dev-workspace-runtime-boundary.md), [`ADR-0014`](../decisions/0014-scoped-agent-integration-boundary.md)）

- **零 TCP 端口暴露的本机桌面通信：** Windows Tauri 2 桌面端与本地 Sidecar 通过 [`backend/app/desktop_ipc.py`](../../backend/app/desktop_ipc.py) 创建的本机 Named Pipe（`\\.\pipe\agentopsflow-<uid_hash>`）通信，显式启用 `PIPE_REJECT_REMOTE_CLIENTS`（拒绝 SMB 远程管道接入）与 `D:(A;;GA;;;OW)` 当前登录用户独占 DACL，默认绑定 **0 个本机 TCP 端口**，彻底消除本机网页跨源探测（CSRF / DNS Rebinding）与局域网误暴露风险。
- **无竞态 Win32 Job Object 零孤儿进程树：** [`hostd/aof_hostd/process_win32.py`](../../hostd/aof_hostd/process_win32.py) 一律以 `shell=False` 列表参数配合 `CREATE_SUSPENDED` 挂起态创建本地开发服务子进程，先将其绑入配置了 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的内核 Job Object 后再执行 `ResumeThread`——即便子进程在启动首毫秒派生孙进程或宿主异常崩溃，操作系统内核也能保证整棵进程树被原子清理，零孤儿进程残留。
- **纵深防御红线：** [`compose_guard.py`](../../backend/app/adapters/deploy/compose_guard.py) 静态拦截 `privileged`、宿主机敏感目录挂载与越界相对挂载，并在 `PROTECTED` 环境强制 `@sha256` 镜像摘要锁定；`StreamingRedactor` 对日志、SSE 流与诊断载荷执行当前及轮换密钥流式脱敏；受限 MCP 令牌（`aof_tok_`）仅具工作区只读/触发权限，零门禁豁免与生产放行权。

---

## 5. 多层防刷分评估纪律、可移植持久化与最小必要防御预算（[`ADR-0003`](../decisions/0003-workspace-scoped-portable-persistence.md), [`ADR-0011`](../decisions/0011-platform-independent-verification-and-anti-gaming.md), [`ADR-0015`](../decisions/0015-risk-tiered-audit-convergence-and-code-health.md)）

- **五层解耦的反作弊评估纪律（`ADR-0011`）：** 严格区分（1）确定性证据真实性校验、（2）结构化事实与业务断言、（3）基于独立证据与二元 Rubric 的自然语言语义判断、（4）版本化项目专属配置、（5）证据或能力不足时的 `UNKNOWN` 显式输出（受保护门禁对缺失/不可核验证据保持 Fail-Closed）。严禁在通用 `EvalProvider` 或 `EvalReportIngestor` 中硬编码样本 ID、项目特例或堆砌关键词/正则启发式“刷高准确率”。
- **最小必要防御与停止/验收严格分离（`ADR-0015`）：** 明确分离“开发任务停止、功能实现完成、工程验收通过、具备生产发版资格、外部独立盲测通过”五种状态；新增防御代码必须同时满足明确威胁、可达触发路径、授权范围内、现有机制不足、复杂度与收益成比例、无更简方案 6 项准入条件，拒绝为假想需求堆叠冗余状态与配置；对尚未具备外部密封语料的 `Wave Q3` 盲测诚实标记 `BLOCKED`，绝不用合成单测伪造验收结论。
- **首日即验证的 PostgreSQL 可移植性（`ADR-0003`）：** 全核心表强制携带非空 `workspace_id`、`(workspace_id, id)` 复合索引、UTC `DateTime(timezone=True)`、精确 `Numeric(12, 6)`（零 `Float` 浮点误差）与 `version_no` 乐观锁；公开 GitHub Actions CI 在每次推送时同时在 **SQLite 与真实 PostgreSQL 16 容器**上执行 `Alembic 0001 → 0024` 升降级回环与 ORM `compare_metadata` 零漂移校验。

---

## 2 分钟核心代码走读地图

| 关注维度 | 核心文件 | 审阅看点 |
| --- | --- | --- |
| **AST 架构边界与规模守卫** | [`backend/tests/test_domain_boundaries.py`](../../backend/tests/test_domain_boundaries.py)<br>[`scripts/check_code_health.py`](../../scripts/check_code_health.py) | 单向无环域导入、单聚合写归属检查；全仓生产文件 `<= 1500 行` / `<= 90 KiB` 与零重复脚本 CI 守卫 |
| **五态确定性门禁** | [`backend/app/domains/quality_gates/engine.py`](../../backend/app/domains/quality_gates/engine.py) | 纯函数 `PASS`/`FAIL`/`WARNING`/`SKIPPED`/`ERROR` 判定与基线 `DIRECT`/`LIMITED`/`INCOMPATIBLE` 可比性校验 |
| **桌面零端口 IPC 与进程树** | [`backend/app/desktop_ipc.py`](../../backend/app/desktop_ipc.py)<br>[`hostd/aof_hostd/process_win32.py`](../../hostd/aof_hostd/process_win32.py) | `PIPE_REJECT_REMOTE_CLIENTS` + `D:(A;;GA;;;OW)` DACL；`CREATE_SUSPENDED` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` |
| **Compose 部署安全守卫** | [`backend/app/adapters/deploy/compose_guard.py`](../../backend/app/adapters/deploy/compose_guard.py) | 容器提权/敏感挂载静态拦截、绑定目录越界检查、`PROTECTED` `@sha256` 摘要锁 |
| **Worker 多引擎与 SSE 评估器** | [`infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`](../../infrastructure/jenkins/agent-untrusted/aof_eval_runner.py) | JSON / W3C SSE 流式 SUT 采集、有状态多轮对话、并发采样与 `Deterministic` + `DeepEval` + `Promptfoo` 复合报告 |
| **本地 Eval SDK 与数据飞轮** | [`backend/app/domains/evaluations/local_sdk.py`](../../backend/app/domains/evaluations/local_sdk.py)<br>[`backend/app/adapters/observability/trace_import.py`](../../backend/app/adapters/observability/trace_import.py)<br>[`backend/app/domains/evaluations/failure_flywheel.py`](../../backend/app/domains/evaluations/failure_flywheel.py) | 服务端 `LOCAL_SDK` / `SELF_REPORTED` 信任隔离（`ADR-0019`）；零依赖 OTLP/OpenInference/JSONL 归一化、`T4/T5` 隔离与 `ORACLE_ANCHOR_REQUIRED`（`ADR-0020`） |
| **逐条并排 Diff 与门禁归因** | [`backend/app/domains/quality_gates/case_diff.py`](../../backend/app/domains/quality_gates/case_diff.py) | 分页逐条对照矩阵、6 位小数精确 `DIRECT` 差值、二值 Rubric / 工具轨迹 Diff 与确定性门禁规则归因 |
| **第三方开源项目完整实战** | [`docs/case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md`](../case-studies/fastapi-langgraph-agent-dogfooding.zh-CN.md) | 2,784-Star 开源 FastAPI + LangGraph Agent 全链路接入、单测全绿下的隐蔽退化拦截、多轮发布与保卷回滚实录 |
