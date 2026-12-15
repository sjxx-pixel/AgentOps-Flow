import { ref, watchEffect } from 'vue'

const chinese = Object.fromEntries(`
Dashboard|工作区概览
All Projects|所有项目
Current Project|当前项目
Workspace Runs|全局运行
Project Overview|项目概览
Switch project|切换项目
Connect a project|前往接入项目
Navigation|导航
Skip to content|跳至主要内容
Expand sidebar|展开侧栏
Collapse sidebar|收起侧栏
Find pages or projects|查找页面或项目
No results|没有匹配的结果
Evaluation & Quality|评估与质量
Delivery & Operations|交付与运维
Continuous integration|持续集成
AI evaluation|AI 评估
Controlled delivery|受控发布
Sign in to your workspace|登录工作区
Use your local account to access AgentOpsFlow.|使用本地账号登录 AgentOpsFlow 控制台。
Sign-in details stay in this tab.|登录会话仅保存在当前标签页
Enter workspace ID|输入工作区 ID
Enter username|输入用户名
Enter password|输入密码
Cannot load the workspace. Check the API connection.|无法加载工作区，请检查后端服务。
Try again|重试
Cancel|取消
Clear|清除
Choose file|选择文件
No file chosen|未选择文件
Comparability|可比性
Error Classification|错误分类
View all|查看全部
Show more|展开更多
Show less|收起
Latest 20 across all projects|所有项目中最近的 20 次运行
Active stages|已启用阶段
Created at|创建时间
System status|系统状态
Run status|运行状态
Connect your first project|接入第一个项目
Register a Git repository to configure a pipeline and track runs here.|接入 Git 仓库后，即可配置流水线并在这里跟踪运行情况。
Set up a pipeline, then trigger a run from the project.|在项目中配置流水线后，即可触发运行。
Latest 10 across all projects|所有项目中最近的 10 次运行
Last updated|更新于
Filter by status|按状态筛选
Clear filters|清除筛选
Search name, slug or repository|搜索名称、短标识或仓库
Choose a project to view its runs or trigger a new one.|选择项目，查看运行记录或触发新的流水线运行。
Archiving stops new runs and releases. History is preserved.|归档后，将无法触发新的运行或发布。历史记录将保留。
Use lowercase letters, numbers, underscores and hyphens.|使用小写字母、数字、下划线或连字符。
No matching runs|没有符合条件的运行
Save a blueprint revision before starting a run.|请先在流水线设计器中保存一个蓝图修订版。
Restore this project before starting a run.|请先恢复已归档的项目。
Configure pipeline|配置流水线
Detection evidence|检测依据
Stages|流水线阶段
Show enabled only|仅显示已启用
No stages enabled|尚未启用任何阶段
Review configuration|检查配置
Choose a project to manage its deployment environments and releases.|选择项目以管理部署环境和发布记录。
Choose a project to review its policy and baseline.|选择项目以查看质量门策略与基线。
Choose two completed evaluations of the same project.|选择同一项目的两次已完成评估进行比较。
No failed or gate-blocked runs|没有失败或被质量门阻止的运行
Use baseline|使用基线
Swap|交换
Invalid environment variable. Use KEY=VALUE on each line.|环境变量格式无效，请按每行 KEY=VALUE 的格式填写。
Settings sections|设置分区
Models|模型
Credentials|凭据
Audit|审计
View runs|查看运行
Choose another project|切换项目
No evaluation runs yet|暂无评估记录
No datasets yet|暂无数据集
No deployment environments yet|尚未配置部署环境
No releases yet|暂无发布记录
Search datasets|搜索数据集
Projects|项目
Settings & Security|设置与安全
Workspace|工作区
Sign In|登录
Sign Out|退出登录
Subject|用户名
Password|密码
Workspace ID|工作区 ID
Light|浅色
Dark|深色
System dependencies|系统依赖
API health|API 健康状态
Detected stack|检测到的技术栈
Workspace projects|工作区项目
Recent Pipeline Runs|最近流水线运行
Recent run status distribution|近期运行状态分布
No Pipeline Runs yet|暂无流水线运行
No projects found|未找到项目
No branches found|未找到分支
No commits found|未找到提交
No detection evidence|暂无检测证据
No Stage Executions yet|暂无阶段执行记录
No console output yet|暂无控制台输出
No test report imported yet|尚未导入测试报告
No Credentials found|未找到凭据
No Audit Entries found|未找到审计记录
No dependencies reported|暂无依赖检查结果
New Project|新建项目
Project Detail|项目详情
Name|名称
Slug|短标识
Provider|提供方
Repository|仓库
Default branch|默认分支
Credential|凭据
None|无
Local Git|本地 Git
Use demo repository|使用演示仓库
Create|创建
Save|保存
Close|关闭
Archive|归档
Restore|恢复
Status|状态
All statuses|所有状态
Action|操作
Runs|运行记录
Design|设计器
Pipeline Designer|流水线设计器
Pipeline Runs|流水线运行
Test Connection|测试连接
Repository reachable|仓库可访问
Branch|分支
Commit|提交
Commit message|提交说明
Time|时间
Recent commits|最近提交
Tech Stack Profile|技术栈配置
Detect Stack|检测技术栈
Edit Overrides|编辑覆盖配置
Detection evidence was truncated.|已按安全上限抽样扫描（最多 64 个文件、单文件 ≤ 256 KiB），核心技术栈已识别；如有遗漏可使用右上角「编辑覆盖配置」。
Detection commit|检测提交
Effective stack|生效的技术栈
Override|覆盖
Comma-separated values|使用逗号分隔
Path|路径
Finding|检测结果
languages|语言
frameworks|框架
package_managers|包管理器
test_runners|测试运行器
container_manifests|容器配置
Pipeline Blueprint|流水线蓝图
Mode|模式
GENERATED|生成
EXISTING|使用现有文件
Jenkinsfile detected at the selected commit.|所选提交中已检测到 Jenkinsfile。
Select a commit|选择提交
Schedule cron|定时运行 Cron
SCM poll cron|源码轮询 Cron
Stage|阶段
Enabled|启用
Timeout (minutes)|超时（分钟）
Script override|脚本覆盖
Parameters (JSON)|参数（JSON）
Preview Jenkinsfile|预览 Jenkinsfile
Download Jenkinsfile|下载 Jenkinsfile
Save Blueprint Revision|保存蓝图修订版
Revision|修订版
Run|运行编号
Blueprint|蓝图
Jenkins Build|Jenkins 构建
Blueprint saved|蓝图已保存
No preview available|暂无预览
Trigger Run|触发运行
Select a Blueprint revision|选择蓝图修订版
Use branch head|使用分支最新提交
Trigger type|触发方式
Duration (s)|耗时（秒）
Duration (ms)|耗时（毫秒）
Run Detail|运行详情
Cancel Run|取消运行
Cancellation requested|已请求取消
Retry Run|重试运行
Stage Execution Timeline|阶段执行时间线
Started|开始时间
Finished|结束时间
Live Console|实时控制台
Connecting|正在连接
Streaming|正在接收
Reconnecting|正在重连
Complete|已结束
Disconnected|连接已断开
Reconnect|重新连接
Earlier log records have expired.|较早的日志记录已过期。
Follow output|跟随输出
Traditional Test Report|传统测试报告
Passed|通过
Failed|失败
Skipped|跳过
Errors|错误
Jenkins Execution Engine|Jenkins 执行引擎
Credentials Vault|凭据库
Optional Model Endpoint|可选模型端点
Model Endpoints & Multi-Vendor Profiles|模型服务与多厂商配置
Add Model Profile|添加模型配置
Remove Model Profile|移除模型配置
Model Profile|模型配置
Model Profile ID|模型配置 ID
Default Model Profile|默认模型配置
No model profiles configured|尚未配置模型
Defaults to model name|默认使用模型名称
Vendor Preset|厂商预设
Protocol|协议
Local Endpoint|本地端点
Supports JSON Mode|支持 JSON 模式
Input Cost (USD per 1M tokens)|输入费用（美元/百万 token）
Output Cost (USD per 1M tokens)|输出费用（美元/百万 token）
Enter unique profile IDs, names, endpoints, and model names. Costs must be non-negative decimals.|请填写唯一的配置 ID、配置名称、服务端点及模型名称。费用须为非负小数。
This server supports only a single model endpoint. Upgrade the server to save multi-vendor profiles.|当前服务端仅支持单个模型端点。请升级服务端以保存多厂商模型配置。
deepseek|DeepSeek
openai|OpenAI
qwen|阿里通义千问（百炼 DashScope）
zhipu|智谱 GLM
moonshot|月之暗面 Kimi
doubao|火山引擎豆包（方舟 Ark）
siliconflow|硅基流动
anthropic|Anthropic Claude
gemini|Google Gemini
ollama|本地 Ollama / vLLM
custom|自定义网关
openai_compatible|OpenAI 兼容接口
anthropic_messages|Anthropic Messages 接口
gemini_generate_content|Gemini GenerateContent 接口
Evaluation Mode|评估模式
Deterministic Fast Check|确定性快检（零外部模型）
Live Target + Judge LLM Deep Eval|真实大模型 + 裁判深度评测
Target Model Profile|被测模型
Judge Model Profile|裁判模型
Enter a model profile ID|输入模型配置 ID
Select a model profile|选择模型配置
Use default model profile|使用默认模型配置
This Eval Dataset disallows external model calls. Use Deterministic Fast Check for this dataset.|此评估数据集禁止调用外部模型，请使用确定性快检。
Delta Mode|差值模式
ABSOLUTE|绝对差值
RELATIVE|相对比例 (如 -0.05 = 跌5%)
Load 3-Layer Deep AI Gate Preset|加载三层深度评测质量门预设
AI Evaluation|AI 评估报告
Eval Run|评估运行
Not Evaluated|未评估
Not Evaluated · Release Blocked|未评估 · 发布已阻断
No valid AI evaluation report was produced. Protected delivery cannot proceed, even if traditional unit tests passed.|本次运行未生成有效的 AI 评估报告。即使传统单元测试已通过，也无法继续受质量门保护的发布。
No AI evaluation report yet|暂无 AI 评估报告
Immutable Audit Log|不可变审计日志
Endpoint URL|端点 URL
Model|模型
New Credential|新建凭据
Rotate|轮换
Secret|密钥
Kind|类型
Git PAT|Git 个人访问令牌
Jenkins API token|Jenkins API 令牌
Model API key|模型 API 密钥
Operation|操作
Correlation ID|关联 ID
Resource|资源
Search|搜索
Refresh|刷新
Previous|上一页
Next|下一页
Saved|已保存
Unavailable|不可用
Unknown|未知
Loading|正在加载
Request failed|请求失败
Network request failed|网络请求失败
Enter a valid JSON object.|请输入有效的 JSON 对象。
Enter a Workspace ID to sign in.|请输入工作区 ID 以登录。
ACTIVE|活跃
ARCHIVED|已归档
UP|正常
DOWN|异常
UNCONFIGURED|未配置
CREATED|已创建
TRIGGERING|正在触发
QUEUED|排队中
RUNNING|运行中
GATE_EVALUATING|质量门评估中
SUCCEEDED|成功
FAILED|失败
GATE_BLOCKED|质量门阻止
ABORTED|已中止
SYNC_ERROR|同步错误
WAIVED|已豁免
PENDING|待运行
SKIPPED|已跳过
ERROR|错误
CANCELED|已取消
NOT_STARTED|未开始
BLOCKED|受阻
COMPLETED|已完成
MANUAL|手动
SCHEDULED|定时
SCM_POLL|源码轮询
WEBHOOK|Webhook
RETRY|重试
checkout|检出代码
dependency_setup|安装依赖
lint|代码检查
unit_tests|单元测试
integration_tests|集成测试
eval|评估
gate|质量门
build_image|构建镜像
deploy_test|部署到测试环境
smoke|冒烟测试
manual_approval|人工审批
deploy|部署
health_check|健康检查
rollback|回滚
sql|数据库
database|数据库
artifact_storage|制品存储
artifacts|制品存储
github|GitHub
gitee|Gitee
local|本地 Git
GIT_PAT|Git 个人访问令牌
JENKINS_API_TOKEN|Jenkins API 令牌
MODEL_API_KEY|模型 API 密钥
Datasets|数据集
Evaluations|评估
Quality Gates|质量门
All Projects|所有项目
Project|项目
Select a Project|选择项目
New Dataset|新建数据集
Sensitivity|敏感级别
External LLM|外部大语言模型
Allow External LLM|允许调用外部大语言模型
Allowed|允许
Blocked|禁止
PUBLIC|公开
INTERNAL|内部
RESTRICTED|受限
View Versions|查看版本
Dataset Version|数据集版本
Dataset Versions|数据集版本
Import Version|导入版本
Export Version|导出版本
Version Tag|版本标签
Cases|用例数
Critical Cases|关键用例数
Content SHA-256|内容 SHA-256
JSON or JSONL File|JSON 或 JSONL 文件
Paste JSON Array or JSONL|粘贴 JSON 数组或 JSONL
Enter a JSON array or one case object per line.|请输入 JSON 数组或每行一个用例对象。
Evaluator|评估器
Aggregate Metrics|汇总指标
P95 Latency (ms)|P95 延迟（毫秒）
Tokens (Prompt / Completion)|词元数（输入 / 输出）
Cost (USD)|成本（美元）
Details|详情
Pipeline Run|流水线运行
Evaluation Detail|评估详情
Case Results|用例结果
Case|用例
Select Case|选择用例
Critical|关键
Metrics|指标
Human Review|人工审核
UNREVIEWED|未审核
ACCEPTED|已接受
DISMISSED|已驳回
Failure Reason|失败原因
Tool Calls|工具调用
Promote Selected Failures to Regression Dataset|将选中的失败用例加入回归数据集
Promote Failures|加入失败用例
Regression Dataset|回归数据集
Base Version|基础版本
Version Created|版本已创建
Quality Gate Policy|质量门策略
Block Warnings|警告时阻止
Load Recommended AI Gate Preset|加载推荐的 AI 质量门预设
Rule|规则
Rule ID|规则 ID
Source|来源
Metric|指标
Comparison|比较方式
Threshold|阈值
Severity|严重程度
TEST|测试
EVAL|评估
BASELINE_DELTA|基线差值
BLOCK|阻止
WARN|警告
Add Rule|添加规则
Remove Rule|移除规则
Enter unique rule IDs, metrics, and valid decimal thresholds.|请输入唯一的规则 ID、指标和有效的十进制阈值。
Policy Saved|策略已保存
Baseline Eval Run|基线评估运行
Save Baseline|保存基线
Baseline Saved|基线已保存
View Sanitized JUnit Report|查看已脱敏的 JUnit 报告
Quality Gate Decision|质量门判定
PASS|通过
FAIL|失败
WARNING|警告
DIRECT|可直接比较
LIMITED|有限可比
INCOMPATIBLE|不可比较
NO_BASELINE|无基线
Observed|观测值
Outcome|结果
Reason|原因
Approve Gate Waiver|批准质量门豁免
Waiver Actor|豁免批准人
ERROR requires corrected evidence in a new Pipeline Run|错误判定需要在新的流水线运行中提供修正后的证据
git|Git
jenkins|Jenkins
model|模型
llm|大语言模型
`.trim().split('\n').map(row => row.split('|')))

Object.assign(chinese, {
  'Version Comparison': '版本比较',
  'Base Eval Run': '基准评估运行',
  'Target Eval Run': '目标评估运行',
  'Base and Target Metrics': '基准与目标指标',
  Base: '基准', Target: '目标', Delta: '差值',
  'Newly Failed Cases': '新增失败用例',
  'Fixed Cases': '已修复用例',
  'Dataset content and evaluator configuration match.': '数据集内容与评估器配置一致。',
  'Dataset hashes match. Evaluator configuration differs. Deltas are unavailable.': '数据集哈希一致，但评估器配置不同，无法提供差值。',
  'Dataset versions differ. Score differences cannot establish capability gains or losses.': '数据集版本不同，分数差异不能用于判断能力提升或下降。',
  Deployments: '部署',
  'Deployment Environments': '部署环境',
  'New Environment': '新建环境',
  'Compose Project Name': 'Compose 项目名称',
  'Manual Approval': '人工审批',
  'Require Manual Approval': '需要人工审批',
  Required: '必需', Automatic: '自动',
  'Deployment Lock': '部署锁',
  Locked: '已锁定', Available: '可用',
  'Current Healthy Release': '当前健康发布',
  'Releases History': '发布历史',
  'New Release': '新建发布',
  Environment: '环境', Release: '发布',
  'Commit-Tagged Image': '带提交标签的镜像',
  'Image Tag': '镜像标签',
  'Image Digest': '镜像摘要',
  'Approve Release': '批准发布',
  Rollback: '回滚',
  'Original Release': '原始发布',
  'Rollback Target': '回滚目标',
  'Release Lineage': '发布溯源',
  'Lineage & Health': '溯源与健康状态',
  'Health Check Details': '健康检查详情',
  'Eval Run': '评估运行',
  PENDING_APPROVAL: '待审批', ACQUIRING_LOCK: '正在获取锁', DEPLOYING: '正在部署',
  VERIFYING_HEALTH: '正在验证健康状态', HEALTHY: '健康', DEGRADED: '降级',
  ROLLING_BACK: '正在回滚', ROLLED_BACK: '已回滚',
  Diagnostics: '诊断',
  'Failure Diagnostics': '故障诊断',
  'Open Failure Diagnostics': '打开故障诊断',
  'View Reports': '查看报告',
  'Diagnostic Report': '诊断报告',
  'No Diagnostic Reports yet': '暂无诊断报告',
  'Optional Eval Run': '评估运行（可选）',
  'Select a failed or gate-blocked Pipeline Run.': '请选择失败或被质量门阻止的流水线运行。',
  'Use Configured External/Local LLM (subject to dataset egress policy)': '使用已配置的外部或本地大语言模型（受数据集外发策略约束）',
  'Run Failure Diagnosis': '运行故障诊断',
  'Verified Platform Facts': '已验证的平台事实',
  'Model / Heuristic Hypotheses': '模型或启发式假设',
  Confidence: '置信度',
  'Root Cause Category': '根因类别',
  'Recommended Fixes': '建议修复措施',
  'Suggested Regression Cases': '建议的回归用例',
  HELPFUL: '有帮助', UNHELPFUL: '无帮助',
  Language: '语言',
  compose_files: 'Compose 文件',
  compose_services: 'Compose 服务',
  detected_port: '识别端口',
  'Container Port': '容器端口',
  'Entry Service': '主入口服务',
  'Override Container Port': '覆盖容器端口',
  'Override Entry Service': '覆盖主入口服务',
  'Untrusted Console Excerpt (Redacted)': '不可信控制台日志摘要（已脱敏）',
  ssh: 'SSH 私钥',
  webhook: 'Webhook 签名密钥',
  env_bundle: '环境变量加密包',
  'Deploy Mode': '部署模式',
  MANAGED_IMAGE: '平台托管单镜像',
  REPO_COMPOSE: '仓库多容器 Compose',
  'Target Type': '发布目标',
  LOCAL_COMPOSE: '本机 Docker',
  REMOTE_SSH_COMPOSE: '远端 Linux SSH',
  'Compose File': 'Compose 文件路径',
  'Probe Mode': '探针协议',
  HTTP: 'HTTP 状态码 (2xx)',
  TCP: 'TCP 端口连通',
  'Health Path': '健康检查路径 (health_path)',
  'Ready Path (Optional)': '就绪检查路径 (ready_path，留空跳过)',
  'Leave blank to skip /ready': '留空则仅检查 health_path 或 TCP',
  'Encrypted Environment Variables (.env)': '加密环境变量 (.env)',
  'One KEY=VALUE per line (encrypted via AES-GCM, auto-redacted in logs)': '每行一个 KEY=VALUE（AES-GCM 加密存储，日志自动脱敏；留空保持不变）',
  'Configured Env Keys': '已加密配置的变量名',
  'Allowed Host Bind Prefixes': '允许挂载的宿主机持久化目录白名单',
  'One absolute Linux path per line (e.g. /data/models, /opt/storage)': '每行一个 Linux 绝对路径前缀（如 /data/models、/opt/storage）',
  'SSH Host': 'SSH 主机地址',
  'SSH Port': 'SSH 端口',
  'SSH User': 'SSH 用户名',
  'SSH Private Key Credential': 'SSH 私钥凭据',
  'SSH Known Hosts Fingerprint': 'SSH 主机公钥指纹 (known_hosts)',
  'Paste ssh-keyscan line(s) for StrictHostKeyChecking': '粘贴 ssh-keyscan 输出的主机公钥行（强制防中间人校验）',
  'Remote Deploy Directory': '远端部署根目录（可选）',
  'Edit Environment': '编辑环境',
  'Edit': '编辑',
  'Target & Probe': '目标与探针',
  'Commit-Pinned Repository Compose Bundle': '基于当前运行锁定 Commit 的仓库多容器 Compose 包（自动归档与快照回滚）',
  'Webhook & Auto-Deploy': 'Webhook 自动触发与持续交付',
  'Gitee Webhook URL': 'Gitee Webhook 回调地址',
  'GitHub Webhook URL': 'GitHub Webhook 回调地址',
  'Webhook Secret Credential': 'Webhook 密钥凭据',
  'Webhook Branch Filter': '触发分支过滤（默认主分支）',
  'Webhook Blueprint': '触发流水线蓝图（默认最新修订版）',
  'Auto-Deploy Environment (REPO_COMPOSE)': '门禁通过后自动发布环境 (REPO_COMPOSE)',
  'Paste full PEM / OpenSSH private key': '粘贴完整 PEM / OpenSSH 私钥内容（保留换行）',
})

Object.assign(chinese, {
  'Evaluation Concurrency': '评估并发数',
  'Statistical Trials': '统计采样轮数',
  'Enable Safe Evaluation Cache': '启用安全评估缓存',
  'Diagnostic Routing': '诊断路由',
  'Fast Diagnostic Profile': '快速诊断模型配置',
  'Deep Diagnostic Profile': '深度诊断模型配置',
  'Pricing Preset': '定价预设',
  'Select a pricing preset': '选择定价预设',
  'deepseek-v4-pro (peak)': 'deepseek-v4-pro（高峰时段）',
  'deepseek-v4-pro (off-peak)': 'deepseek-v4-pro（非高峰时段）',
  'deepseek-flash (peak)': 'deepseek-flash（高峰时段）',
  'Local / Free': '本地 / 免费',
  'The server did not save diagnostic routing.': '服务器未保存诊断路由。',
  trials: '轮采样',
  Cached: '缓存命中',
  'Cached · No new inference': '缓存命中 · 未执行新推理',
  'Source Eval Run': '来源评估运行',
  'Trial Statistics': '采样统计',
  Mean: '均值', Min: '最小值', Max: '最大值', Stddev: '标准差', Trials: '样本数',
  'Trial Evidence': '采样证据', Trial: '采样轮次',
  FAST: '快速', DEEP: '深度', OFFLINE: '离线',
  DRAFT: '草稿', PROPOSED: '已提出', VERIFYING: '验证中', VERIFIED_PASS: '验证通过',
  VERIFIED_BLOCKED: '验证受阻', APPROVED: '已批准', REJECTED: '已拒绝', CANCELLED: '已取消',
  'Remediation Proposals': '修复提案',
  'Select a diagnostic report': '选择诊断报告',
  'Source Paths (one per line, up to 8)': '源文件路径（每行一个，最多 8 个）',
  'Generate Proposal': '生成修复提案',
  'No remediation proposals yet': '暂无修复提案',
  'Proposal Branch': '提案分支',
  'Touched Files': '涉及文件',
  'Verification Run': '验证运行',
  'Preview Diff': '预览差异',
  'Hide Diff': '隐藏差异',
  'Download Patch': '下载补丁',
  'Verify in Isolated Sandbox': '在隔离沙箱中验证',
  'Remote Verification Branch': '远程验证分支',
  'Remote Verification Commit SHA': '远程验证提交 SHA',
  'Decision Note': '审批说明',
  'Approve for review only': '仅批准提交评审',
  Approve: '批准', Reject: '拒绝',
  'Allow Skipping AI Evaluation': '允许跳过 AI 评估',
  'When AI evaluation is turned off in a Blueprint or single run, AI rules are marked SKIPPED while traditional test rules still run. Protected environments still require verified AI evaluation evidence.': '开启后，当蓝图关闭评估阶段或单次运行选择跳过 AI 评估时，AI 规则会保留配置并标记为「已跳过」，传统单元测试规则照常校验；受保护部署环境仍强制要求有效的 AI 评估证据。',
  'Run AI Evaluation': '运行 AI 评估',
  'Quality Gate currently requires AI evaluation rules': '当前质量门策略要求必须执行 AI 评估',
  'Skipping AI evaluation on this run will cause the Quality Gate to report MISSING_REPORT unless you enable Allow Skipping AI Evaluation in Quality Gates.': '若关闭本次 AI 评估，质量门仍会按当前策略报告 MISSING_REPORT 并阻断；如需保留 AI 规则但允许按需跳过，请先前往「质量门」开启「允许跳过 AI 评估」。',
  'AI evaluation will be skipped for this run. Traditional lint and unit tests still run; protected environments still require AI evaluation evidence.': '本次运行将跳过 AI 评估阶段，仅执行代码检查与单元测试（不消耗 LLM 额度）；受保护部署环境仍要求完整的 AI 评估证据。',
  'AI evaluation skipped due to earlier stage failure': '前置阶段失败，AI 评估已跳过（未执行）',
  'AI evaluation was disabled for this run': '本次运行已关闭 AI 评估',
  'Load Recommended CI Preset': '加载推荐基础 CI 模板',
  'Load Recommended AI CI Preset': '加载推荐 AI 评估 CI 模板',
  'Risk Tier': '风险等级',
  DEV_EXPLORATORY: '开发探索级',
  STANDARD_PRODUCTION: '普通生产级',
  HIGH_RISK_PRODUCTION: '高风险生产级',
  'Review Timeout (minutes)': '人工复核超时（分钟）',
  'Active Calibration Preset': '生效校准预设',
  'Judge Calibrations': '项目级裁判校准',
  'No judge calibrations recorded yet': '暂无项目级裁判校准记录',
  QUALIFIED: '已通过校准',
  INSUFFICIENT_EVIDENCE: '证据不足',
  INVALIDATED: '已失效',
  EXPIRED: '已过期',
  'Derived Status': '后端派生状态',
  'Citation Verification Triplet': '引用三段式核验',
  'Citation Existence': '引用存在性',
  'Citation Integrity': '原文完整性',
  'Citation Support': '结论支撑性',
  'Raw LLM vs Hybrid': '原始模型 vs 混合核验',
  'Executable Artifact Digest': '可执行产物摘要',
  'Gate Human Review': '门禁人工复核',
  'Review Decision Note': '复核裁决说明',
  'Approve Gate Review': '批准放行',
  'Reject Gate Review': '驳回阻断',
  TIMED_OUT: '已超时',
  UNKNOWN: '不确定',
})

const english: Record<string, string> = {
  Subject: 'Username', artifact_storage: 'Artifact storage',
  deepseek: 'DeepSeek', openai: 'OpenAI', qwen: 'Alibaba Qwen (DashScope)', zhipu: 'Zhipu GLM',
  moonshot: 'Moonshot Kimi', doubao: 'Volcengine Doubao (Ark)', siliconflow: 'SiliconFlow',
  anthropic: 'Anthropic Claude', gemini: 'Google Gemini', ollama: 'Local Ollama / vLLM', custom: 'Custom Gateway',
  openai_compatible: 'OpenAI Compatible', anthropic_messages: 'Anthropic Messages', gemini_generate_content: 'Gemini GenerateContent',
  ABSOLUTE: 'Absolute Delta', RELATIVE: 'Relative Ratio (e.g. -0.05 = -5%)',
  HELPFUL: 'Helpful', UNHELPFUL: 'Unhelpful',
  git: 'Git', jenkins: 'Jenkins', model: 'Model', llm: 'LLM',
  github: 'GitHub', gitee: 'Gitee', local: 'Local Git',
  checkout: 'Checkout', dependency_setup: 'Dependency setup', lint: 'Lint', unit_tests: 'Unit tests',
  integration_tests: 'Integration tests', eval: 'Eval', gate: 'Quality gate', build_image: 'Build image',
  deploy_test: 'Deploy to test', smoke: 'Smoke tests', manual_approval: 'Manual approval', deploy: 'Deploy',
  health_check: 'Health check', rollback: 'Rollback', sql: 'Database', database: 'Database', artifacts: 'Artifact storage',
  GIT_PAT: 'Git PAT', JENKINS_API_TOKEN: 'Jenkins API token', MODEL_API_KEY: 'Model API key',
  ssh: 'SSH Private Key', webhook: 'Webhook Secret', env_bundle: 'Encrypted Env Bundle',
  compose_files: 'Compose files', compose_services: 'Compose services', detected_port: 'Detected port',
  MANAGED_IMAGE: 'Managed Single Image', REPO_COMPOSE: 'Repository Multi-Container Compose',
  LOCAL_COMPOSE: 'Local Docker Host', REMOTE_SSH_COMPOSE: 'Remote Linux SSH',
}
function initialLocale(): 'zh-CN' | 'en-US' {
  const saved = localStorage.getItem('aof.locale')
  if (saved === 'zh-CN' || saved === 'en-US') return saved
  return typeof navigator !== 'undefined' && navigator.language?.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en-US'
}
export const locale = ref<'zh-CN' | 'en-US'>(initialLocale())
export const dark = ref(localStorage.getItem('aof.theme') === 'dark')
watchEffect(() => {
  document.documentElement.lang = locale.value
  localStorage.setItem('aof.locale', locale.value)
  document.documentElement.classList.toggle('dark', dark.value)
  localStorage.setItem('aof.theme', dark.value ? 'dark' : 'light')
})
export function t(key: string) {
  if (locale.value === 'zh-CN' && chinese[key]) return chinese[key]
  return english[key] ?? key
}
export function time(value?: string | null) {
  return value ? new Intl.DateTimeFormat(locale.value, { dateStyle: 'medium', timeStyle: 'medium' }).format(new Date(value)) : '—'
}
export function number(value: number | string | null) {
  return value === null ? '—' : new Intl.NumberFormat(locale.value, { maximumFractionDigits: 6 }).format(Number(value))
}
