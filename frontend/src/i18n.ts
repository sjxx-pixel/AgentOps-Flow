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
  'Local Hosts': '本地宿主机',
  'Local Dev Workspace': '本地开发工作台',
  'Discover Local Projects': '发现本地项目',
  'Local Project': '本地项目',
  LOCAL_ONLY: '仅本地项目',
  GIT_BOUND: '已关联 Git',
  ONLINE: '在线',
  PENDING_PAIRING: '待配对',
  REVOKED: '已吊销',
  STARTING: '启动中',
  STOPPING: '停止中',
  STOPPED: '已停止',
  EXITED: '已退出',
  UNHEALTHY: '异常',
  PARTIAL: '部分运行',
  NEEDS_CONFIRMATION: '待确认配置',
  FRONTEND: '前端',
  BACKEND: '后端',
  FULLSTACK: '全栈',
  WORKER: '后台任务',
  AGENT: '智能体',
  OTHER: '其他',
  'Pair New Host': '配对新宿主机',
  'Host Name': '宿主机名称',
  'Operating System': '操作系统',
  'Generate Pairing Token': '生成配对令牌',
  'One-Time Pairing Token': '一次性配对令牌',
  'Token is shown once and expires in 10 minutes. Run the companion commands on your local machine:': '令牌仅展示一次，10 分钟后过期。请在本机终端执行以下宿主机伴侣命令：',
  'Connected Hosts': '已连接宿主机',
  'No local hosts paired yet': '尚未配对任何本地宿主机',
  'Last seen': '最近心跳',
  'Revoke Host': '吊销宿主机',
  'Authorized Directories': '授权目录',
  'No authorized directories yet': '尚未添加授权目录',
  'Add Authorized Directory': '添加授权目录',
  'Directory Label': '目录名称',
  'Root Key': '目录标识 (opaque_root_key)',
  'Revoke Directory': '吊销目录',
  'Also register this local folder on your companion host:': '请同步在本地宿主机伴侣中注册该目录映射：',
  'Windows-native companion is supported in v1.5 (Linux/macOS deferred to P10-D).': 'v1.5 优先支持 Windows 原生宿主机伴侣（Linux/macOS 将在后续 P10-D 支持）。',
  'Copy': '复制',
  'Copied': '已复制',
  'Scan Directory': '扫描目录',
  'Scanning local directory...': '正在扫描授权目录...',
  'Select Host': '选择宿主机',
  'Select Authorized Directory': '选择授权目录',
  'Go to Local Hosts Settings': '前往配置本地宿主机',
  'Discovered Services & Projects': '发现的服务与项目',
  'No runnable services discovered in this directory.': '当前授权目录下未发现可运行服务。',
  'Register Project & Services': '注册项目与服务',
  'Project Registration': '项目注册设置',
  'Create New Local Project': '创建新的本地项目',
  'Attach to Existing Project': '关联到已有项目',
  'Select at least one discovered service to register.': '请至少勾选一个发现的服务进行注册。',
  'Start All': '全部启动',
  'Stop All': '全部停止',
  'Add Service': '添加服务',
  'Project Context': '项目上下文',
  'Start': '启动',
  'Stop': '停止',
  'Restart': '重启',
  'Configure': '配置',
  'Review & Confirm': '检查并确认',
  'Confirmed': '已确认',
  'Needs Confirmation': '待确认',
  'Confirm Launch Profile': '确认运行配置',
  'Save & Confirm': '保存并确认',
  'Service Name': '服务名称',
  'Service Role': '服务角色',
  'Relative Directory': '相对子目录',
  'Runtime Type': '运行方式',
  'Entrypoint': '入口文件 / 模块',
  'Port': '端口',
  'Health Check': '健康检查',
  'No Health Probe': '不启用探针',
  'Probe Path': '探针路径',
  'Interval (s)': '间隔（秒）',
  'Timeout (s)': '超时（秒）',
  'Trusted local project only (shell=False, no shell command execution).': '仅用于受信任的本地开发项目（强制 shell=False，不执行任意 Shell 脚本）。',
  'Services running': '运行中服务',
  'Healthy': '健康',
  'Active Endpoints': '访问地址',
  'Service Topology': '前后端服务关系',
  'Local runtime logs are disabled in this build (authoritative logs are available in CI/CD Pipeline Runs).': '本地运行日志当前已禁用（正式 CI/CD 流水线运行中仍提供完整权威日志）。',
  'Attach Git Repository': '关联 Git 仓库',
  'This is a local-only project. Attach a Git repository anytime to enable CI/CD pipelines and deployments while keeping the same project ID.': '当前为仅本地项目，可随时关联 Git 仓库以开启 CI/CD 流水线与受控发布（保留同一项目 ID）。',
  'No services configured yet. Add a frontend or backend service to start managing it here.': '尚未配置本地服务，请添加前端或后端服务开始运行管理。',
  'Schema Version': 'Schema 版本',
  'Consumer Role': '消费角色',
  'Provenance Digest': '溯源摘要 (SHA-256)',
  'External LLM Egress': '外部大模型外发策略',
  'Copy JSON': '复制 JSON',
  'Raw JSON Preview': '结构化 JSON 预览',
  'PORT_IN_USE_EXTERNAL': '端口已被本机其他外部进程占用（平台未终止该外部进程），请修改服务端口后重试。',
  'PORT_LEASE_CONFLICT': '该端口已被另一个本地开发服务占用，请调整端口避免冲突。',
  'SERVICE_UNCONFIRMED': '服务尚未确认启动配置，请先点击「检查并确认」。',
  'HOST_UNAVAILABLE': '宿主机伴侣当前离线或不可用，请先在本机启动 aof-hostd。',
  'ROOT_REVOKED': '该授权目录已被吊销，请重新授权后再操作。',
  'OWNERSHIP_UNVERIFIED': '无法确认目标进程归属权，出于安全保护未执行终止操作。',
  'NO_EGRESS_AUTHORIZATION': '默认关闭外发（尚未配置允许外发的评估数据集）',
  'DATASET_EGRESS_RESTRICTED': '禁止外发（存在受限评估数据集）',
  'WORKSPACE_EXTERNAL_LLM_UNCONFIGURED': '禁止外发（工作区未配置外部大模型端点）',
  'MISSING_PROVENANCE_DIGEST': '禁止外发（缺少发现摘要或提交溯源信息）',
  'PROJECT_ARCHIVED': '禁止外发（项目已归档）',
  'AUTHORIZED': '允许外发（所有数据集与溯源均已授权）',
  'LOCAL_LOGS_DISABLED': '本地运行日志当前已禁用',
  'INVALID_ENTRYPOINT': '启动入口文件或 ASGI 模块无效，请检查服务目录与入口配置。',
  'EXECUTABLE_UNAVAILABLE': '本机未找到所需运行程序（如 Node.js 或 Python），请先安装并确认 PATH 配置。',
  'PYTHON_ENV_UNAVAILABLE': '目标 Python 环境不可用（未找到项目 .venv、uv 或指定 Conda 环境），请切换环境或手动确认。',
  'PACKAGE_MANAGER_UNAVAILABLE': '本机未安装所选 Node.js 包管理器（npm / pnpm / yarn），请安装或切换包管理器。',
  'SCRIPT_CHANGED_RECONFIRM_REQUIRED': 'package.json 中的启动脚本内容已变更，出于安全保护已阻止启动，请重新检查并确认脚本内容。',
  'Batch Discover': '批量发现项目',
  'Browse & Pick Folder': '浏览目录精准接入',
  'Scan Depth': '扫描深度',
  'Recommended Projects': '推荐主项目',
  'Reference & Nested': '参考 / 嵌套 / 备份',
  'All Discovered': '全部发现',
  'APP_PROJECT': '主应用项目',
  'NESTED_REPO': '嵌套 / 参考仓库',
  'LIBRARY_OR_CLI': '纯库 / CLI',
  'AUXILIARY_OR_BACKUP': '备份 / 辅助目录',
  'UNCERTAIN': '归属待确认',
  'Exclude': '排除目录',
  'Excluded Directories': '已排除目录（后续扫描自动跳过）',
  'Restore': '恢复',
  'Merge Into': '归并到项目',
  'Pin as Project': '固定为独立项目',
  'Inspect Folder': '精准识别此目录',
  'Inspect Current Folder': '识别当前目录',
  'Open': '进入',
  'Up': '上级目录',
  'Root Directory': '根目录',
  'Register Selected Projects': '批量注册已选项目',
  'External Dependencies (Manual)': '外部依赖（需自行启动，平台不自动编排）',
  'Check Ports': '检测端口占用',
  'Port Available': '端口空闲',
  'Port Occupied Externally': '端口已被外部进程占用（只读，未纳管）',
  'Delete Service': '删除服务',
  'Python Environment': 'Python 运行环境',
  'Host Default Python': '宿主机默认 Python',
  'Project Virtualenv (.venv / venv)': '项目独立虚拟环境 (.venv / venv)',
  'Conda Environment': 'Conda 已有环境',
  'uv (uv run --no-sync)': 'uv 已有环境 (uv run --no-sync)',
  'Venv Relative Directory': '虚拟环境相对目录',
  'Conda Env Name': 'Conda 环境名称',
  'Package Manager': '包管理器',
  'Script Name': '脚本名称 (package.json scripts)',
  'Confirmed Script Command': '已确认脚本原文 (package.json)',
  'Package scripts run project-defined commands under your local OS user (trusted local projects only). script_sha256 pins the confirmed script against silent drift and is not an OS sandbox.': 'package.json 启动脚本将在本机当前用户权限下执行项目自定义命令（仅限受信任的本地项目）。script_sha256 仅用于防止脚本被静默篡改，不等同于完整操作系统沙箱。',
  'Python env selection recommended': '建议确认独立 Python 环境',
  'Pick a Project Folder': '选单个文件夹接入',
  'Scan Directory (Batch)': '扫描整个目录批量导入',
  'Browse inside your authorized directory and pick one project folder to import cleanly.': '在已授权目录中直接浏览文件夹，选中目标项目后单独确认并接入。',
  'Scan the authorized directory to discover multiple projects at once and choose which ones to import.': '自动扫描授权目录下的多个项目并按推荐分类展示，可勾选后批量导入。',
  'Start Scan': '开始扫描目录',
  'Back to Folders': '返回目录列表',
  'Use This Folder': '接入此文件夹',
  'Selected Project Preview': '已选项目确认',
  'Advanced Options': '高级选项',
  'Hide Advanced': '收起高级选项',
  'Split Merged': '拆分回独立项目',
  'Selected summary': '已选汇总',
  'projects': '个项目',
  'services': '个服务',
  'Active workspace projects': '活跃项目快捷入口',
  'Showing latest 3 active projects': '仅展示最近 3 个活跃项目',
  'Open Local Workbench': '打开本地工作台',
  'Local Dev Status': '本地开发状态',
  'Online Hosts': '在线宿主机',
  'Running Services': '运行中服务',
  'Attention Needed': '异常 / 待处理',
  'Manage Hosts': '管理宿主机',
  'No local hosts paired': '尚未配对宿主机',
  'Step 1: Click Review & Confirm on each unconfirmed service to verify runtime environment and port. Step 2: Click Start or Start All to launch.': '新手引导：第 1 步，点击下方待确认服务的「检查并确认」核对运行环境与端口；第 2 步，点击「启动」或「全部启动」运行服务。',
  'Resolve Port Conflict': '处理端口冲突',
  'Port Conflict Detected': '检测到端口冲突',
  'Conflicted Port': '冲突端口',
  'Occupied By': '占用进程与归属',
  'External process (platform will never terminate it)': '本机外部进程（安全红线：平台不会终止外部进程）',
  'Managed by AgentOpsFlow': '本平台托管服务占用',
  'Unknown process (permission restricted)': '外部进程（权限受限，未读取进程名）',
  'Start Temporarily on Recommended Port': '使用推荐空闲端口临时启动',
  'Custom Temporary Port': '自定义临时端口',
  'Start on Custom Temporary Port': '使用自定义临时端口启动',
  'Edit Permanent Config': '永久修改运行配置',
  'Temporary port applies only to this running instance and never modifies your source code or default launch profile.': '临时端口仅对本次运行实例生效，不会修改你的项目源代码或原有默认运行配置。',
  'Backend port changes may affect frontend proxy, API Base URL, or CORS settings. AgentOpsFlow will not automatically rewrite your project code.': '注意：后端临时更换端口可能影响前端代理（proxy）、API Base URL 或 CORS 配置；平台不会自动修改你的项目代码。',
  'Dynamic Port Override Not Supported': '当前配置不支持临时动态换端口',
  'PORT_FIXED_IN_SCRIPT': 'package.json 启动脚本中显式写死了端口号，不支持临时动态换端口。请先释放外部占用端口，或在源码/配置中修改端口后重新确认。',
  'PORT_OVERRIDE_CLI_UVICORN': '通过 Uvicorn --port 参数生效，支持临时或永久更换端口。',
  'PORT_OVERRIDE_CLI_VITE': '通过 Vite --port --strictPort 参数生效，支持临时或永久更换端口。',
  'PORT_OVERRIDE_CLI_VUE_CLI': '通过 Vue CLI --port 参数与 PORT 环境变量生效，启动后将验证实际监听端口。',
  'PORT_OVERRIDE_CLI_NEXT': '通过 Next.js -p 参数与 PORT 环境变量生效，启动后将验证实际监听端口。',
  'PORT_OVERRIDE_ENV_BEST_EFFORT': '通过 PORT 环境变量尝试传入端口，启动后将验证实际监听与进程归属；若项目代码写死了端口将如实报错。',
  'PORT_OVERRIDE_FAILED': '临时端口覆盖未生效（服务实际监听了其他端口），已自动停止该实例，未虚报运行成功。',
  'LISTENING_PORT_MISMATCH': '服务实际监听端口与目标端口不一致，已自动停止该实例，请检查项目配置。',
  'PORT_NOT_LISTENING': '进程已运行但尚未在目标端口监听，请检查运行环境或启动参数。',
  'PORT_OVERRIDE_UNSUPPORTED': '该服务启动配置固定了端口，不支持临时端口覆盖。',
  'Default Port': '默认端口',
  'Temporary Port': '临时端口',
  'Verified Listening': '已验证监听',
  'Observed Port': '实测监听端口',
  'Restart (Keep Temporary Port)': '重启（沿用临时端口）',
  'No nearby free port found automatically; enter a custom port below.': '未自动找到附近空闲端口，请在下方手动输入自定义临时端口。',
  'Working Directory': '工作目录（相对路径）',
  'Pipeline Runs (CI/CD)': '全局流水线运行（CI/CD）',
  'Archived Projects': '已归档项目',
  'Active Projects': '活跃项目',
  'New or Discover Project': '新建或发现项目',
  'No active projects': '暂无活跃项目',
  'No archived projects': '暂无已归档项目',
  'Delete Project': '永久删除项目',
  'Delete': '删除',
  'Permanently Delete': '确认永久删除',
  'Unbind Directory': '解除目录绑定',
  'Restore Project': '恢复项目',
  'Open Project': '打开项目',
  'Scan This Folder': '扫描此目录',
  'Container Directory': '多项目容器目录',
  'CONTAINER': '多项目容器目录',
  'PROJECT_ROOT': '独立项目目录',
  'INTERNAL_SERVICE': '项目内部服务目录',
  'Bound (Active)': '已接入',
  'Bound (Archived)': '已归档（可恢复）',
  'Contains Bound Projects': '包含已接入子项目',
  'Inside Bound Project': '属于已接入项目',
  'Local Binding': '本地目录绑定',
  'No local binding': '未绑定本地目录',
  'DIRECTORY_ALREADY_BOUND': '该目录已被项目绑定，无法重复接入。请直接打开已有项目，或先恢复/解除原绑定。',
  'DIRECTORY_OVERLAP_CONFLICT': '该目录与已有项目存在父子路径重叠。v1.5 暂不支持嵌套项目分别纳管同一目录范围，请进入子目录或调整已有绑定。',
  'DIRECTORY_IDENTITY_REQUIRED': '跨授权根目录接入需要宿主机重新扫描以核验物理目录不重叠，请先在对应授权目录执行发现后重试。',
  'DIRECTORY_IDENTITY_MISMATCH': '目标本地目录的物理路径已发生变化（可能因授权目录重映射），已阻止启动。',
  'PROJECT_DELETION_BLOCKED': '当前项目存在活动资源或受保护部署，暂不允许永久删除。',
  'PROJECT_REFERENCED_BY_OTHER_PROJECT': '其他项目仍引用了该项目的蓝图、数据集或评估记录，为避免破坏历史数据已阻止删除。',
  'DELETION_IMPACT_CHANGED': '项目关联数据在预览后发生了变化，请重新查看删除影响范围后再确认。',
  'CONFIRMATION_NAME_MISMATCH': '输入的项目名称与当前项目不一致，无法确认永久删除。',
  'ACTIVE_LOCAL_RUNTIME': '存在运行中或状态未知的本地托管进程，请先停止或等待状态收敛。',
  'ACTIVE_PORT_LEASE': '存在尚未释放的本地端口租约，请先停止对应服务。',
  'ACTIVE_HOST_COMMAND': '存在待执行或执行中的宿主机命令，请稍候完成后重试。',
  'PORT_LEASE_ACTIVE': '该服务仍持有活动端口租约，请先停止服务释放端口。',
  'HOST_COMMAND_ACTIVE': '该服务存在未完成的宿主机命令，请稍候重试。',
  'ACTIVE_PIPELINE_RUN': '存在正在执行的 CI/CD 流水线运行，请等待完成或中止后再操作。',
  'ENVIRONMENT_LOCKED': '存在持有部署锁的活动发布任务，请等待发布完成。',
  'ACTIVE_RELEASE': '存在待审批、部署中、健康校验中或回滚中的发布记录，请先完成处理。',
  'LIVE_DEPLOYMENT_PRESENT': '该项目存在带有当前健康发布记录的部署环境，为避免在线部署失管已阻止永久删除。',
  'ACTIVE_EVAL_RUN': '存在运行中或排队中的评估任务，请等待完成。',
  'ACTIVE_EVAL_EXECUTION': '存在未过期且尚未完成的受证评估执行，请等待完成或过期。',
  'PENDING_GATE_HUMAN_REVIEW': '存在待处理的质量门禁人工复核，请先完成裁决。',
  'ACTIVE_REMEDIATION_PROPOSAL': '存在进行中的自动修复提案或验证任务，请等待完成或取消。',
  'This folder contains multiple independent projects. Open it to pick a specific project or run a batch scan inside it.': '该目录包含多个独立子项目，属于上级容器目录。请点击「进入」选择具体子项目，或点击「扫描此目录」批量发现。',
  'No runnable services were detected here. You can go back to drill into child folders, rescan, or confirm below to register this folder as a project without services.': '当前目录未识别到可运行服务。你可以返回继续「进入」子目录查看、重新扫描，或在下方明确确认仅注册该项目目录（稍后手动添加服务）。',
  'I confirm registering this folder as a project without detected runnable services.': '我确认将该目录仅作为项目注册（不含自动识别的服务，稍后可手动配置）。',
  'This folder looks like an internal service directory inside a parent project.': '该目录疑似某个父项目内部的服务子目录，建议返回上一级接入完整父项目。',
  'Cross-project Jenkins CI/CD pipeline history and triggers. Local dev services are managed inside each project\'s Local Dev Workbench.': '跨项目查看 Jenkins CI/CD 流水线历史、状态与触发入口（本地开发服务请在对应项目的「本地开发工作台」中管理）。',
  'Choose an active Git-bound project to view runs or trigger a new pipeline.': '选择已关联 Git 的活跃项目以查看运行记录或触发新流水线。',
  'All current projects are local-only. Attach a Git repository to a project to enable CI/CD pipeline runs, or manage local services in your Local Dev Workbench.': '当前工作区项目均为仅本地项目（LOCAL_ONLY）。为项目关联 Git 仓库后即可启用 CI/CD 流水线，或前往项目详情的本地开发工作台管理本地服务。',
  'No active Git-bound projects available for CI/CD runs.': '暂无可用于 CI/CD 流水线的活跃 Git 项目。',
  'Archived projects are read-only and excluded from daily workspace selectors. Restore a project to resume work or permanently delete it to free its local directory.': '已归档项目处于只读状态，不会出现在日常工作区选择器中。你可以恢复原项目继续使用，或永久删除以释放其本地目录占用。',
  'Restore this archived project to resume daily operations? Original project ID, directory bindings, and history will be preserved.': '确认恢复该已归档项目？将复用原项目 ID，并保留其目录绑定与全部历史记录。',
  'This project is archived (read-only). Restore it to resume operations.': '当前项目已归档（只读历史视图），恢复后可继续执行操作。',
  'Permanent deletion only removes AgentOpsFlow records and bindings. Your local source code, Git repositories, external databases, and containers are NEVER modified or deleted.': '永久删除仅清理 AgentOpsFlow 平台内的配置、绑定与记录，绝不会修改或删除你电脑上的源代码、Git 仓库、外部数据库或容器。',
  'This action cannot be undone.': '此操作不可撤销，请谨慎确认。',
  'Data to be permanently deleted': '将被永久删除的项目专属数据',
  'Shared resources preserved': '以下共享与外部资源将被完整保留',
  'Deletion blocked by active resources or references': '检测到活动资源或跨项目引用，当前无法删除',
  'Type the exact project name to confirm': '请输入完整项目名称以确认永久删除',
  'No business history detected. Deleting this project will immediately remove its configuration and free its bound local directory.': '未检测到流水线、数据集、评估或部署等业务历史。删除后将立即清理项目配置并释放本地目录占用，可随时重新接入。',
  'Business history detected. Permanent deletion will remove all project-owned history listed below and requires typing the project name.': '该项目包含历史业务记录。永久删除将一并移除下方列出的项目专属历史，需输入完整项目名称进行强确认。',
  'Unbinding removes only AgentOpsFlow\'s local directory binding and inactive service records. Your local files and Project history are preserved.': '解除绑定仅移除 AgentOpsFlow 的本地目录绑定与非活动服务配置，不会删除你的本地代码，也会保留原项目身份及历史数据。',
  'Project deleted, but some artifact files failed to unlink on disk.': '项目数据库记录已删除，但部分磁盘制品文件清理失败，请检查制品存储目录权限。',
  'Project deleted successfully.': '项目已永久删除。',
  'credentials': '工作区凭据（Credentials）',
  'development_hosts': '本地开发宿主机（Hosts）',
  'authorized_roots': '宿主机授权目录（Authorized Roots）',
  'workspace_settings': '工作区与模型配置',
  'audit_entries': '审计日志记录（保留删除审计）',
  'host_source_files': '本机源代码与 Git 仓库',
  'local_bindings': '本地目录绑定',
  'development_services': '本地开发服务配置',
  'development_runtimes': '本地历史运行记录',
  'host_commands': '本地已终结宿主命令记录',
  'pipeline_blueprints': '流水线蓝图',
  'pipeline_runs': '流水线运行记录',
  'stage_executions': '阶段执行记录',
  'artifacts': '构建与评估制品记录',
  'eval_datasets': '评估数据集',
  'eval_dataset_versions': '数据集版本',
  'eval_cases': '评估用例',
  'eval_executions': '评估执行记录',
  'eval_runs': '评估运行记录',
  'eval_case_results': '用例评分结果',
  'eval_call_records': '模型调用记录',
  'judge_calibrations': 'Judge 校准记录',
  'custom_gate_policies': '自定义质量门禁策略',
  'quality_gate_decisions': '质量门禁裁决',
  'gate_waivers': '门禁豁免记录',
  'gate_human_reviews': '门禁人工复核',
  'deployment_environments': '部署环境配置',
  'releases': '发布记录',
  'diagnostic_reports': '失败诊断报告',
  'remediation_proposals': '自动修复提案',
  'Checking directory status...': '正在校验目录占用与归属状态...',
  'Scanning scoped directory': '当前扫描范围',
  'Reset scope to root': '切回授权根目录',
  'Register a Git repository or discover a local project to configure pipelines, run local services, and track runs here.': '接入 Git 仓库或发现本地项目后，即可管理本地服务、配置流水线并在这里追踪运行情况。',
  'Exclude directory (skips scanning only; never deletes local files and can be restored anytime)': '排除此目录（仅跳过扫描，不会删除任何本地文件，可随时在上方恢复）',
  'Restore this excluded directory so it appears in future scans': '恢复此目录，使其重新参与扫描',
  'Back to Scan Results': '返回扫描结果',
  'Select & Preview': '选择并预览',
  'No importable projects were found in this directory.': '此目录下未发现可接入的子项目。',
  'Browse Inside': '进入目录浏览',
  'Scan reached depth or entry limit; some nested directories may not be shown.': '扫描已达到深度或目录数量上限，部分深层子目录可能未完整展示。',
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
