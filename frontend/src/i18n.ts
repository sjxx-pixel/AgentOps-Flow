import { ref, watchEffect } from 'vue'
import { desktopSetTrayLocale } from './desktop'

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
Vendor Preset|厂商预设
Protocol|协议
Local Endpoint|本地端点
Supports JSON Mode|支持 JSON 模式
Input Cost (USD per 1M tokens)|输入费用（美元/百万 token）
Output Cost (USD per 1M tokens)|输出费用（美元/百万 token）
Enter unique profile IDs, names, endpoints, and model names. Costs must be non-negative decimals.|请填写唯一的配置 ID、配置名称、服务端点及模型名称。费用须为非负小数。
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
Target Model Profile|被测模型
Judge Model Profile|裁判模型
Enter a model profile ID|输入模型配置 ID
Select a model profile|选择模型配置
Use default model profile|使用默认模型配置
Delta Mode|差值模式
ABSOLUTE|绝对差值
RELATIVE|相对比例 (如 -0.05 = 跌5%)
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
Regression Dataset|回归数据集
Base Version|基础版本
Version Created|版本已创建
Quality Gate Policy|质量门策略
Block Warnings|警告时阻止
Load Deterministic Baseline Gate Preset|加载确定性基线质量门预设
Load Full AI Gate Preset|加载全量 AI 质量门预设（含红队）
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
  PENDING_APPROVAL: '待审批', ACQUIRING_LOCK: '正在获取锁', DEPLOYING: '正在部署',
  VERIFYING_HEALTH: '正在验证健康状态', HEALTHY: '健康', DEGRADED: '健康检查异常',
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
  'Pricing Preset': '官方定价快速填充',
  'Select a pricing preset': '选择定价预设（可选）',
  'deepseek-flash (CNY)': 'deepseek-flash（人民币 · 峰谷两档）',
  'deepseek-flash (USD)': 'deepseek-flash（美元 · 峰谷两档）',
  'deepseek-v4-pro (CNY)': 'deepseek-v4-pro（人民币 · 峰谷两档）',
  'deepseek-v4-pro (USD)': 'deepseek-v4-pro（美元 · 峰谷两档）',
  'deepseek-flash (peak)': 'deepseek-flash（高峰时段）',
  'deepseek-flash (off-peak)': 'deepseek-flash（非高峰时段）',
  'Local / Free': '本地 / 免费',
  Peak: '高峰',
  'Off-Peak': '空闲',
  'Display Name (Alias)': '配置名称（自定义别名）',
  'e.g. DeepSeek Judge (Prod)': '例如：DeepSeek 裁判模型（生产）',
  'A model profile with this name already exists.': '已存在同名模型配置，请修改名称。',
  'Profile display names must be unique. Rename duplicate entries before saving.': '配置名称不能重复，请为每个模型配置填写唯一名称后再保存。',
  'Enter unique profile names, endpoints, and API model names. Costs must be non-negative decimals.': '请填写唯一的配置名称、端点 URL 及 API 模型名称，费用须为非负小数。',
  'API Connection & Model Parameters': '模型接口与调用参数',
  'API Model Name (Sent in Request)': 'API 模型名称（实际调用必填）',
  'Exact model ID required by the provider API docs (e.g. deepseek-flash, deepseek-v4-pro, gpt-4.1).': '必须严格填写厂商官方文档要求的 model 参数值（如 deepseek-flash、deepseek-v4-pro、gpt-4.1）。',
  'API Key Credential': 'API Key 凭据',
  'None (Local / Unauthenticated)': '无（本地模型或无需鉴权）',
  '+ New API Key': '+ 新建 API Key',
  'Model Default (Omit Parameter)': '模型默认（不传思考参数）',
  'Thinking Mode (Enabled)': '思考模式（开启推理）',
  'Non-Thinking Mode (Disabled)': '非思考模式（关闭推理）',
  'Follow Model Profile': '跟随模型配置档案',
  'Pricing & Billing (Optional)': '计费与定价（可选）',
  'Billing Currency': '计费货币',
  'USD ($)': '美元 (USD · $)',
  'CNY (¥)': '人民币 (CNY · ¥)',
  'Enable Peak / Off-Peak Tiered Pricing (Optional)': '启用高峰 / 空闲两档计费（可选）',
  'Input Cost (CNY per 1M tokens)': '输入费用（人民币/百万 token）',
  'Output Cost (CNY per 1M tokens)': '输出费用（人民币/百万 token）',
  'Peak Input Cost (USD per 1M tokens)': '高峰时段输入费用（美元/百万 token）',
  'Peak Output Cost (USD per 1M tokens)': '高峰时段输出费用（美元/百万 token）',
  'Peak Input Cost (CNY per 1M tokens)': '高峰时段输入费用（人民币/百万 token）',
  'Peak Output Cost (CNY per 1M tokens)': '高峰时段输出费用（人民币/百万 token）',
  'Off-Peak Input Cost (USD per 1M tokens)': '空闲时段输入费用（美元/百万 token）',
  'Off-Peak Output Cost (USD per 1M tokens)': '空闲时段输出费用（美元/百万 token）',
  'Off-Peak Input Cost (CNY per 1M tokens)': '空闲时段输入费用（人民币/百万 token）',
  'Off-Peak Output Cost (CNY per 1M tokens)': '空闲时段输出费用（人民币/百万 token）',
  'Peak Hours Window (Optional)': '高峰时段说明（可选）',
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
  EXPIRED: '已过期',
  'Derived Status': '后端派生状态',
  'Executable Artifact Digest': '可执行产物摘要',
  'Evaluation Engines': '评估引擎组合',
  override: '自定义版本',
  'Per-Engine Breakdown': '分引擎结果明细',
  'Open Trace': '查看 Trace',
  'Engine Fingerprint': '引擎版本指纹',
  'Deterministic Built-in': '内置确定性基线',
  'Zero-LLM Offline': '零 LLM 离线默认',
  'Deterministic Metrics': '确定性指标',
  'Default deterministic suite': '默认确定性套件',
  'SUT Endpoint URL (Optional)': '被测服务 URL（可选）',
  DeepEval: 'DeepEval',
  'RAG & Trajectory · LLM': 'RAG 与轨迹语义 · LLM',
  'DeepEval Metrics': 'DeepEval 指标',
  'Select DeepEval metrics': '选择 DeepEval 指标',
  Promptfoo: 'Promptfoo',
  'Black-Box HTTP & Red-Team': '黑盒 HTTP 与红队安全',
  'Promptfoo Suites': 'Promptfoo 套件',
  'Select suites': '选择测试套件',
  'Promptfoo Metrics': 'Promptfoo 指标',
  'Select Promptfoo metrics': '选择 Promptfoo 指标',
  'Target URL': '目标服务 URL',
  'Promptfoo Judge Profile (Optional)': 'Promptfoo 裁判模型（可选）',
  'Config Path (Optional)': '配置文件路径（可选）',
  blackbox_e2e: '黑盒 HTTP 端到端',
  redteam_prompt_injection: '红队 · 提示词注入',
  redteam_pii: '红队 · PII 隐私泄露',
  redteam_jailbreak: '红队 · 越狱攻击',
  'Version Override': '引擎版本覆盖',
  'Pinned default': '默认锁定版本',
  'Engine Version (X.Y.Z)': '引擎版本（X.Y.Z）',
  'Pinned worker default (e.g. 1.0.0)': '使用执行节点默认锁定版本（如 1.0.0）',
  'Pinned worker default (e.g. 2.4.0)': '使用执行节点默认锁定版本（如 2.4.0）',
  'Pinned worker default (e.g. 0.105.0)': '使用执行节点默认锁定版本（如 0.105.0）',
  'Enter a strict X.Y.Z version or leave empty for pinned default.': '请输入严格的 X.Y.Z 版本号，或留空使用默认锁定版本。',
  'Enable at least one evaluation engine.': '请至少启用一个评估引擎。',
  'Custom script override is active; built-in engine cards are bypassed so legacy evaluation scripts remain compatible.': '已设置自定义脚本覆盖；将省略内置引擎卡片配置，以保持与历史评估脚本的兼容。',
  'This Eval Dataset disallows external model calls. Disable external LLM engines or choose a local model profile.': '此评估数据集禁止调用外部模型，请关闭外部 LLM 引擎或改选本地模型配置。',
  Observability: '可观测性',
  'Observability (Langfuse)': '外部可观测性（Langfuse）',
  'Optional external tracing & score export. Disabled by default; never blocks CI runs or quality gates.': '可选的外部链路追踪与评分上报；默认关闭，绝不阻塞 CI 运行或质量门禁。',
  'Observability Provider': '可观测性提供方',
  'None (Disabled)': '无（已关闭）',
  'Langfuse (External)': 'Langfuse（外部服务）',
  'Langfuse Base URL': 'Langfuse 服务地址',
  'Langfuse Credential': 'Langfuse 凭据',
  'Project Slug (Optional)': '项目标识 Slug（可选）',
  'Emit Evaluation Scores to Langfuse': '向 Langfuse 上报评估指标分数',
  'Enable Failed-Trace Import into Datasets': '允许从 Langfuse 导入失败 Trace 为候选用例',
  'Enabled Langfuse requires a Base URL and a langfuse Vault credential. Project slug must use letters, digits, dots, hyphens, or underscores.': '启用 Langfuse 需要填写服务地址并绑定 langfuse 类型凭据；项目标识仅支持字母、数字、点、短横线或下划线。',
  langfuse: 'Langfuse 密钥对',
  'Import from Langfuse': '从 Langfuse 导入',
  'Imported failed traces are staged as DRAFT candidates and require human approval before publishing.': '导入的失败 Trace 仅作为 DRAFT 候选用例暂存，必须经人工审核批准后才可发布版本。',
  Limit: '导入上限',
  'Max Score (Optional)': '最高分数过滤（可选）',
  'Tag (Optional)': '标签过滤（可选）',
  'Since (ISO 8601, Optional)': '起始时间（ISO 8601，可选）',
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
  UNHEALTHY: '健康检查未通过',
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
  'External Shared Virtualenv': '外部共享虚拟环境（如公共 .venv）',
  'External Venv Path': '外部虚拟环境绝对路径',
  'Browse Folder': '浏览目录',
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
  'PROCESS_EXITED_NONZERO': '进程启动或运行中异常退出，请点击「查看日志」排查缺失依赖、Python 环境或外部中间件。',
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
  'eval_datasets': '评估数据集',
  'eval_dataset_versions': '数据集版本',
  'eval_cases': '评估用例',
  'eval_executions': '评估执行记录',
  'eval_runs': '评估运行记录',
  'eval_case_results': '用例评分结果',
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
  'Knowledge': '外部知识源',
  'Knowledge Sources': '知识源管理',
  'Knowledge Snapshots': '不可变知识快照',
  'Add Knowledge Source': '新增知识源',
  'Test Connection': '测试只读连接',
  'Capture Snapshot': '采集只读快照',
  'Ownership Scope': '资源归属',
  'WORKSPACE_SHARED': '工作区共享',
  'PROJECT_EXCLUSIVE': '项目独占',
  'LOCAL_FILE': '本地文件/目录',
  'HTTP_API': '通用只读 HTTP API',
  'MYSQL_VIEW': 'MySQL 只读视图',
  'MILVUS_REST': 'Milvus REST 只读',
  'CONTROL_PLANE_ROOT': '控制面授权目录',
  'HOST_COMPANION_ROOT': '宿主机 Companion 目录',
  'Authority Tier': '权威层级',
  'Allow Local / Private Network': '允许已授权本地 / 内网服务',
  'Coverage': '覆盖率状态',
  'COMPLETE': '完整',
  'SAMPLED': '有界抽样',
  'Version Strength': '版本强度',
  'Authority Conflict Check': '权威冲突校验（T1/T2 vs T4）',
  'Run Conflict Check': '执行冲突校验',
  'RUNTIME_GROUNDEDNESS_ONLY': '仅运行时忠实度（非权威真值）',
  'OBSERVATION_ONLY_NOT_ORACLE': '仅观测输出（禁止作标准答案）',
  'INGESTED_CORPUS_NON_AUTHORITATIVE': '已入库语料（非权威原件）',
  'COVERAGE_UNKNOWN': '覆盖率未知',
  'BOUNDED_SAMPLE': '有界抽样',
  'WEAK_OR_UNKNOWN_SOURCE_VERSION': '源版本弱/未知',
  'EXTERNAL_LLM_DISALLOWED': '禁止外发至外部 LLM',
  'knowledge_sources': '项目独占知识源',
  'knowledge_snapshots': '项目独占知识快照',
  'knowledge_snapshot_items': '知识快照条目',
  'workspace_knowledge_sources': '工作区共享知识源',
  'knowledge_http': '知识源 HTTP 只读凭据',
  'knowledge_mysql': '知识源 MySQL 只读凭据',
  'knowledge_milvus': '知识源 Milvus 只读凭据',
  'Evaluation Playbooks': '评估剧本 (Playbooks)',
  'Generate Test Cases': '生成候选测试用例',
  'Generate Candidates': '生成候选用例',
  'Candidates': '候选用例审核',
  'Generation History': '生成历史',
  'Publish Approved Version': '发布已批准版本',
  'Edit Candidate': '编辑候选用例',
  'Editing invalidates prior approval and requires re-approval.': '编辑内容将立即使原批准失效，需重新人工审核批准。',
  'Authoritative Oracle': '权威预期依据',
  'Defect Hypothesis': '缺陷假设',
  'Producer': '生成模式',
  'NATIVE_TEMPLATE': '实验性模板脚手架（零外部 LLM，非通用跨项目智能测试设计）',
  'NATIVE_LLM': '大模型辅助生成（受外发策略约束）',
  'Authoritative Verification Required': '必须权威验证',
  'Requires Authoritative Verification': '必须进行权威验证（UNKNOWN 将阻断正式门禁）',
  'Experimental template scaffold: assumes Demo-like input/output schemas and does not replace cross-project intelligent test design. Review and adapt generated candidates before approval.': '实验性模板脚手架：基于示例项目输入输出结构生成候选草稿，不代表已实现通用跨项目智能测试设计；用于非示例项目前须人工审阅并适配字段与权威依据。',
  'Playbook': '方法论剧本',
  'Reference Knowledge Snapshot (T1/T2)': '权威参考知识快照 (T1/T2)',
  'Runtime Knowledge Snapshot (T4, Optional)': '运行时检索快照 (T4，可选)',
  'No candidates yet': '暂无候选用例',
  'No generation runs yet': '暂无生成记录',
  'Project Context Notes': '项目上下文规则与经验笔记',
  'Add Context Note': '新增上下文笔记',
  'Context Role': '上下文视角',
  'Stage as Regression Candidate': '沉淀为回归候选用例',
  'Runtime Groundedness Only': '仅运行时忠实度（无 T1/T2 权威真值）',
  'T1_VS_T4_DIVERGENCE': 'T1 权威规范与 T4 运行时检索矛盾',
  'StructuredAssertionPass': '结构化断言通过率',
  'AuthoritativeCorrectness': '权威业务正确性（确定性）',
  'AuthoritativeSemanticCorrectness': '权威语义正确性（Judge）',
  'project_context_notes': '项目上下文笔记',
  'test_generation_runs': '测试生成记录',
  'evaluation_candidates': '评估候选用例',
  'local_dev_workspace': '本地开发工作台视角 (local_dev_workspace)',
  'test_design': '测试设计视角 (test_design)',
  'diagnostics': '诊断分析视角 (diagnostics)',
  'Note Kind': '笔记类型',
  'Title': '标题',
  'Note Content': '笔记内容',
  'No context notes yet.': '暂无项目上下文笔记。',
  'Recent Failure Categories': '近期失败分类摘要',
  'Provenance': '溯源与批准',
  'No evaluation candidates yet.': '暂无评估候选用例。',
  'Authoritative Evidence': '权威证据片段',
  'Probe Applicability': '探针适用性',
  'Authoritative Snapshots (T1/T2)': '权威参考知识快照 (T1/T2)',
  'Authoritative Snapshot (T1/T2)': '权威参考知识快照 (T1/T2)',
  'Select T1/T2 snapshots': '选择 T1/T2 权威快照',
  'Runtime Snapshot (T4, Optional)': '运行时检索快照 (T4，可选)',
  'Optional T1/T2 snapshot': '可选绑定 T1/T2 权威快照',
  'Optional T4 runtime snapshot': '可选绑定 T4 运行时快照',
  'Max Candidates': '最大生成数量',
  'Probes (Optional)': '指定探针（可选）',
  'All applicable probes': '自动按剧本运行所有适用探针',
  'Focus Notes': '生成关注点补充说明',
  'Editing a candidate resets its approval status to DRAFT and requires re-approval before publishing.': '编辑候选用例会立即将其审批状态重置为草稿（DRAFT），发布前需重新人工批准。',
  'Tags (comma separated)': '标签（逗号分隔）',
  'Human Adjudication Note': '人工裁决备注',
  'Selected approved candidates': '已选定批准的候选用例数',
  'None (new version)': '无（全新版本）',
  'Knowledge Evaluation': '知识增强评估',
  'Structured Assertions': '声明式结构化断言结果',
  'Candidates Staged': '已沉淀回归候选用例',
  'Thinking Mode': '思考模式',
  'Model Default': '模型默认',
  'Disabled (OpenAI-compatible)': '关闭思考（OpenAI 兼容接口）',
  'DETERMINISTIC_COMPONENT': '确定性组件测试',
  'HYBRID': '确定性 + 语义混合测试',
  'SEMANTIC_OR_HUMAN': '纯语义 / 人工评估',
  'CONTROL_SIGNAL_ONLY_ASSERTION': '仅校验控制信号（未覆盖回答正文）',
  'UNVERIFIED_ANSWER_BODY': '未校验回答正文语义',
  'SEMANTIC_VERIFICATION_PENDING': '待语义验证（禁止凭结构通过放行）',
  'HUMAN_EVALUATION_REQUIRED': '需人工语义评审',
  'VERIFIED_EXACT_SPAN': '引文原文精确匹配',
  'HUMAN_CONFIRMED': '人工已确认支持规则',
  'UNCONFIRMED': '待人工确认支持度',
  'Verification Scope': '验证范围与判定模式',
  'Verification Stages': '分阶段验证状态',
  'Deterministic Check': '确定性检查',
  'Semantic Verification': '语义验证',
  'Final Case Status': '最终用例判定',
  'Coverage Scope': '覆盖范围',
  'Oracle Integrity': '引文完整性',
  'Support Status': '支持度确认',
  'Derived Reasons': '判定原因',
  'Scope Decision Required': '需人工确认验证范围',
  'Upgrade to HYBRID (keep deterministic check + require semantic verification)': '升级为 HYBRID（保留确定性检查并强制语义验证）',
  'Scope to DETERMINISTIC_COMPONENT (component/protocol/routing only)': '限定为 DETERMINISTIC_COMPONENT（仅验证组件/协议/路由，不授予完整业务正确性）',
  'COMPONENT_CONTRACT': '仅组件/协议契约',
  'FULL_BUSINESS_SEMANTIC': '完整业务语义验证',
  'PENDING': '待验证',
  'HUMAN_REQUIRED': '待人工评审',
  'NOT_APPLICABLE': '不适用',
  'SKIPPED_DETERMINISTIC_FAIL': '已跳过（确定性失败）',
  'SKIPPED_ERROR': '已跳过（执行异常）',
  'Agent MCP': 'Agent MCP 接入',
  'Agent MCP Server & Tokens': 'Agent MCP Server 与接入令牌',
  'Connect Claude Code, Cursor, or Antigravity via Anthropic MCP (Streamable HTTP /mcp or stdio bridge). Scoped tokens are restricted to viewer/operator and cannot read secrets, waive gates, self-approve, or deploy releases.': '通过 Anthropic MCP 标准（Streamable HTTP `/mcp` 或 stdio 桥接）接入 Claude Code、Cursor 或 Antigravity。受限令牌仅支持只读/操作员权限，禁止读取密钥、豁免门禁、自审或直接发布。',
  'New Agent Token': '新建 Agent 令牌',
  'Agent token created — copy now, it will not be shown again': 'Agent 令牌已创建——请立即复制，关闭后将不再显示明文',
  'Claude Code (Streamable HTTP)': 'Claude Code 一键接入（Streamable HTTP）',
  'MCP JSON (Streamable HTTP)': 'MCP JSON 配置（Streamable HTTP）',
  'MCP JSON (stdio Bridge)': 'MCP JSON 配置（stdio 桥接）',
  'Streamable HTTP Endpoint': 'Streamable HTTP 端点',
  'stdio Bridge': 'stdio 桥接命令',
  'No Agent API Tokens yet': '暂无 Agent API 令牌',
  Prefix: '前缀',
  'Last Used': '最近使用',
  Expires: '过期时间',
  'Expires in (days)': '有效期（天）',
  'Create Token': '创建令牌',
  'e.g. Claude Code Local': '例如：Claude Code 本地开发',
  'operator (read + local services, trigger runs, diagnose, draft candidates)': 'operator（查询 + 启停已确认本地服务、触发/诊断流水线、提议评测草稿）',
  'viewer (strictly read-only inspection)': 'viewer（仅只读查询）',
  viewer: '只读 (viewer)',
  operator: '操作员 (operator)',
  'CI/CD Onboarding Readiness': '首次 CI/CD 接入体检',
  'Deterministic pre-flight check for first-time CI/CD, compose_guard compliance, missing sensitive env keys, and opt-in Eval/Repair switches.': '确定性接入预检：覆盖 Git、打包、compose_guard 合规、缺失敏感环境变量键名，以及按需开启的评测/修复 Agent 开关。',
  'Copy AI Onboarding Prompt': '复制给 AI 一键改造',
  'Re-check': '重新体检',
  'Target Stage': '目标阶段',
  'CI Only (No Docker)': '仅 CI（无需 Docker）',
  'CI + Local Compose CD': 'CI + 本地 Compose 部署',
  'CI + Remote SSH Compose CD': 'CI + 远端 SSH 部署',
  'Target Environment': '目标环境',
  'Auto-select': '自动匹配',
  'Enable Evaluation Agent': '开启评测 Agent',
  'Enable Repair Agent (Bounded 1-Pass)': '开启修复 Agent（受控单轮）',
  READY: '就绪',
  NEEDS_ATTENTION: '待优化',
  Warnings: '警告',
  'Agent Auto-Fix': 'Agent 可自动修复',
  'Chat Confirm': '聊天确认项',
  'Console Action': '控制台配置项',
  AGENT_AUTO_FIX: 'Agent 自动改造',
  USER_INPUT_IN_CHAT: '需聊天确认',
  USER_ACTION_IN_UI: '需控制台配置',
  'Missing Sensitive Credentials & Secrets (Configure in Console — Never Paste in Chat)': '缺失的敏感凭据与密钥（请前往控制台加密表单配置，严禁粘贴到聊天框）',
  'Open Console Page': '前往控制台配置',
  'Recommended Starter Templates': '推荐合规模板骨架',
  'View Logs': '查看日志',
  'Runtime Logs': '本地运行日志',
  'Bounded redacted tail (secrets automatically masked, capped per runtime).': '有界脱敏日志尾部（自动遮蔽敏感凭据，单实例容量受限）。',
  'Auto-refresh': '自动刷新',
  'No runtime logs captured yet.': '暂未采集到本地运行日志。',
  'Older log lines were evicted to stay within the bounded buffer limit.': '较早日志已按有界缓冲区上限自动裁剪。',
  Lines: '行数',
  Dropped: '已裁剪',
  'Local runtime logs are bounded and automatically redacted (authoritative CI/CD logs remain in Pipeline Runs).': '本地运行日志采用有界缓存并自动脱敏（权威 CI/CD 日志仍以流水线运行记录为准）。',
  'Advanced Generation Parameters': '高级生成参数',
  'Hide Advanced Generation Parameters': '收起高级生成参数',
  'Max Tokens': '最大输出 Token (max_tokens)',
  'Timeout (seconds)': '单次超时（秒）',
  'Reset Defaults': '恢复默认',
  'Applies only to Test Agent NATIVE_LLM generation (defaults: 4 candidates, 8192 tokens, 120s). Diagnostics, remediation, and Judge defaults remain unaffected.': '仅作用于测试智能体 NATIVE_LLM 生成（默认：4 条用例、8192 tokens、120 秒），不影响诊断、修复或 Judge 推理默认参数。',
  'Decommission Environment': '下线退役环境',
  'Decommissioning clears this environment\'s active healthy release pointer in AgentOpsFlow so the environment or project can be retired safely. Historical release records are preserved, and external containers or services are NEVER stopped automatically.': '下线退役仅清除 AgentOpsFlow 中该环境的当前健康发布指针，以便安全退役环境或删除项目。历史发布记录将完整保留，平台绝不会自动停止外部容器或服务。',
  'Decommission Reason': '下线退役原因',
  'Describe how external containers/services were stopped or handed off': '请说明外部容器或服务已停止或完成交接的情况',
  'I confirm that external containers/services for this environment have been stopped or safely handed off.': '我确认该环境对应的外部容器或服务已停止运行或已完成安全交接。',
  'Confirm Decommission': '确认下线退役',
  'ALREADY_DECOMMISSIONED': '该环境当前没有活跃的健康发布记录，无需重复下线退役。',
  '0-Port Desktop': '0 端口桌面端',
  'Start CI Engine': '启动 CI 执行面',
  'CI Engine: Running': 'CI 执行面：运行中',
  'Zero-Port Desktop IPC': '零端口桌面通道',
  'One-Click Zero-Port MCP Setup (Desktop)': '一键写入零端口 MCP 配置（桌面端）',
  'Install into Antigravity': '写入 Antigravity',
  'Install into Cursor': '写入 Cursor',
  'Install into Claude Desktop': '写入 Claude Desktop',
  Written: '已写入',
  'Browse Folder...': '选择本地文件夹...',
  'Add Folder': '添加文件夹',
  'Choose Authorized Folder...': '选择本地授权文件夹...',
  'Choose a trusted local folder to let the built-in Desktop host browse or scan your projects.': '选择一个受信任的本地文件夹后，内置桌面端宿主即可直接浏览或扫描其中的项目。',
  'Add an authorized directory for this host in Settings -> Local Hosts before browsing or scanning projects.': '当前宿主机尚未配置授权目录，请先在「设置与安全 → 本地宿主」中添加授权目录后再浏览或扫描项目。',
  'UNSAFE_ROOT': '不能直接选择磁盘根目录（如 C:\\、D:\\）或网络共享路径，请选择具体的子文件夹。',
  'UNSAFE_PATH': '所选文件夹或其上级目录包含符号链接或重解析点（如 OneDrive 虚拟目录），请选择普通本地文件夹。',
  'HOSTD_LOCKED': '内置桌面端宿主正忙，请稍后重试。',
  'ROOT_KEY_CONFLICT': '该授权目录标识已存在，请重试或更换目录标识。',
  'INVALID_ROOT_KEY': '目录标识仅支持字母、数字、点、下划线与连字符，且须以字母或数字开头。',
  'Built-in Desktop Host (0-Port)': '内置桌面宿主（0 端口）',
  'Authorized directory registered on built-in Desktop host': '授权目录已自动注册到内置桌面端宿主',
  'This folder will be automatically registered with the built-in Desktop companion on save.': '保存时将自动把该本地目录注册到内置桌面端宿主，无需手动执行命令。',
  'Remember username': '记住账号',
  'Auto sign-in on this PC': '下次本机免密码自动登录',
  'Quick Passwordless Sign-In (This PC)': '本机免密码快速进入',
  'Custom password is active on this device. Please sign in with your username and password.': '本机已设置自定义登录密码，请使用账号密码登录。',
  'Account & Login': '账号与登录',
  'Optional convenience for single-user personal PCs (OFF by default). Works only while using the local installation key; setting a custom password automatically turns this off.': '仅适用于个人独享电脑（默认关闭）。仅在使用默认本机安装密钥时生效；设置自定义密码后会自动关闭免密自动登录。',
  'Set or Change Local Admin Password': '设置或修改本地管理员密码',
  'Leave current password blank on first-time setup when signed in via the default Desktop installation key. Once a custom password is set, changing it again requires your current password.': '使用桌面端默认免密入口首次设置密码时，当前密码可留空；设置自定义密码后，后续修改需校验当前密码。',
  'Current Password (optional on first Desktop setup)': '当前密码（桌面端首次设置可留空）',
  'New Password (at least 8 characters)': '新密码（至少 8 位）',
  'Confirm New Password': '确认新密码',
  'Update Password': '保存新密码',
  'Password must be at least 8 characters.': '新密码长度不能少于 8 位。',
  'The two passwords do not match.': '两次输入的新密码不一致。',
  'Local admin password updated. Please use your new password next time you sign in.': '本地管理员密码已更新，下次登录请使用新密码。',
  'Built-in CI Execution Engine (Docker + Jenkins)': '内置 CI 执行面（Docker + Jenkins）',
  'Local project discovery, datasets, knowledge sources, and zero-port MCP work without Docker. Start the built-in CI Engine whenever you want isolated Jenkins builds, container evaluation, or controlled deployments.': '本地项目发现、数据集、外部知识源与零端口 MCP 均无需 Docker；仅在需要隔离 Jenkins 构建、容器评测或受控容器部署时按需启动内置 CI 执行面。',
  '1. Docker Desktop Installation': '1. Docker Desktop 安装状态',
  '2. Docker Engine Status': '2. Docker 引擎运行状态',
  '3. Built-in Jenkins Controller & Eval Agent': '3. 内置零执行器 Jenkins 与隔离评测代理',
  Installed: '已安装',
  'Not installed': '未安装',
  Running: '运行中',
  'Not running': '未运行',
  'Running & Healthy': '运行中且健康',
  'Starting up...': '容器初始化中...',
  'Stopped (0 containers running)': '已停止（0 容器运行，不占内存）',
  'Install Docker Desktop (winget)': '使用 winget 一键安装 Docker Desktop',
  'Open Docker Download Page': '打开 Docker 官网下载页',
  'Launch Docker Desktop': '一键启动 Docker Desktop',
  'Start & Auto-Configure CI Engine': '一键启动并自动配置 CI 执行面',
  'Stop CI Engine (Release RAM)': '停止 CI 执行面（释放内存）',
  'Initializing built-in Jenkins & isolated evaluation agent containers... First-time image pull/build takes 1–3 minutes; subsequent starts take seconds.': '正在初始化内置 Jenkins 与隔离评测代理容器……首次拉取/构建镜像约需 1–3 分钟，后续启动仅需数秒。',
  'CI Engine is running and Jenkins has been auto-configured for this workspace.': 'CI 执行面已启动，且已自动生成随机加密凭据并绑定到当前工作区的 Jenkins 设置。',
  'CI Engine stopped and memory released.': 'CI 执行面已停止，容器内存已释放。',
  'Starting Docker Desktop... waiting for Docker engine to become ready.': '正在启动 Docker Desktop，等待引擎就绪...',
  'Docker engine is now running. You can start the built-in CI Engine.': 'Docker 引擎已就绪，现在可以一键启动内置 CI 执行面。',
  'Docker Desktop is still starting. Click Re-check once Docker finishes launching.': 'Docker Desktop 仍在启动中，待图标就绪后点击「重新体检」。',
  'Opened Windows winget installer for Docker Desktop. After installation finishes, launch Docker Desktop and click Re-check.': '已打开 Windows winget 安装窗口安装 Docker Desktop；安装完成后请启动 Docker Desktop 并点击「重新体检」。',
  'User Guide': '使用指南',
  'Quick Start': '快速上手',
  'First-Time Quick-Start Checklist': '新手快速上手清单',
  'Core setup complete': '核心上手已完成',
  'Get started with AgentOpsFlow in 3 steps': '3 步上手 AgentOpsFlow',
  'Progress updates automatically from your live workspace state.': '进度根据当前工作区真实状态自动更新，无须手工勾选。',
  'Open Full User Guide': '查看完整使用指南',
  'Dismiss Quick-Start Checklist': '收起快速上手清单',
  'Local-First': '本地优先',
  'Code stays on your machine; Desktop runs with 0 TCP ports.': '代码与运行数据留在本地；桌面端 0 端口通信，不占本地 TCP 端口。',
  'LLM-Optional': '无需大模型也可使用',
  'Discover local projects, run services, and enforce deterministic checks with zero API keys.': '发现本地项目、启停服务与运行确定性校验均无需配置任何大模型密钥。',
  'Docker-Optional': '无需 Docker 即可上手',
  'Only needed when running isolated Jenkins builds, container evals, or Compose releases.': '仅在运行隔离 Jenkins 构建、容器化评测或 Compose 受控发布时才需按需启动。',
  'Step 1': '第 1 步',
  'Step 2': '第 2 步',
  'Step 3': '第 3 步',
  'Completed': '已完成',
  'Host Ready': '宿主就绪',
  'To Do': '待完成',
  'Up Next': '下一步',
  'Active': '已启用',
  'Optional': '按需可选',
  'Confirm Local Host & Authorize a Folder': '确认本地宿主机并授权工作目录',
  'Authorize & Discover Folder': '授权并发现目录',
  'Import or Create Your First Project': '导入本地项目或新建首个项目',
  'Enable AI Eval, CI Engine, or Agent MCP on Demand': '按需开启 AI 评测、CI 执行面或 Agent MCP',
  'Configure AI Models': '配置 AI 模型',
  'online host(s)': '台在线宿主机',
  'authorized folder(s)': '个授权目录',
  'active project(s)': '个活跃项目',
  'local service(s) configured': '个已配置本地服务',
  'recent pipeline run(s) recorded': '条近期流水线运行记录',
  'Built-in 0-port Desktop host is ready. Click Discover Local Projects to authorize your first folder in 1 click.': '0 端口内置桌面宿主机已就绪，点击下方「授权并发现目录」即可一键选择首个工作文件夹。',
  'Built-in 0-port Desktop host is ready.': '0 端口内置桌面宿主机已就绪。',
  'Local host is online, but no authorized folder is configured yet. Add one in Local Hosts settings.': '本地宿主机已在线，但尚未添加授权目录，请前往「本地宿主机」添加工作目录。',
  'Waiting for the built-in 0-port Desktop host, or inspect status in Local Hosts settings.': '正在等待 0 端口内置桌面宿主机就绪，也可前往「本地宿主机」查看状态。',
  'Pair a local host companion (aof-hostd) and authorize a folder to discover local projects, or skip straight to Step 2 for Git repositories.': '如需发现本地项目，请先配对本机宿主机伴侣（aof-hostd）并授权目录；若仅接入 Git 仓库可直接跳至第 2 步。',
  'Start as a local-only project without Git, or register a GitHub / Gitee / local Git repository.': '可先以「仅本地项目」零门槛接入本地文件夹（无需 Git），或直接新建 GitHub / Gitee / 本地 Git 仓库项目。',
  'CI Execution Engine is running. You can also connect AI models, datasets, knowledge snapshots, or Agent MCP anytime.': 'CI 执行面正在运行；你也可以随时按需配置 AI 模型、评估数据集、外部知识源或 Agent MCP。',
  'Not required to start: turn on the built-in CI Engine (Docker + Jenkins), configure AI models, or install 0-port Agent MCP only when needed.': '非必需步骤：仅在需要隔离构建部署、AI 深度评测或连接外部编码 Agent 时，按需启动内置 CI 执行面、配置模型或写入零端口 MCP。',
  'Not required to start: configure AI models, Eval Datasets, Jenkins, or Agent MCP tokens whenever you need them.': '非必需步骤：仅在需要时按需配置 AI 模型、评估数据集、Jenkins 执行面或 Agent MCP 令牌。',
  '3 steps from first launch to running a project': '3 步跑通首个项目：授权目录 → 接入项目 → 启动服务或流水线',
  'Local Discovery & Dev Services': '本地项目发现与服务管理',
  '0-port host, folder boundaries, browse vs batch scan': '0 端口内置宿主、目录授权边界与单选/批量接入',
  'AI Evaluation & Quality Gates': 'AI 评测与质量门禁',
  'LLM-optional, 5-state GateEngine, baselines & waivers': 'LLM 可选、五态确定性门禁、基线对比与豁免',
  'CI Engine & Agent MCP': 'CI 执行面与 Agent MCP',
  'On-demand Docker+Jenkins and 1-click zero-port MCP': '按需启停 Docker+Jenkins 与一键写入零端口 MCP',
  'Troubleshooting FAQ': '常见问题排查',
  'Authorized folders, UNSAFE_ROOT, password & Docker': '授权目录为空、磁盘根目录报错、密码开关与端口/Docker',
  'Quick-Start Checklist is currently hidden on Dashboard': '概览页的「快速上手清单」当前已收起',
  'Re-enable it anytime to track live onboarding progress on your overview page.': '可随时重新开启，在工作区概览页实时追踪上手进度。',
  'Show Quick-Start on Dashboard': '在概览页重新显示',
  'User Guide Chapters': '使用指南章节',
  'Core Mental Model: Local-First · LLM-Optional · Docker-Optional': '核心使用方式：本地优先 · LLM 可选 · Docker 可选',
  'You do NOT need Docker or an LLM API key to start using AgentOpsFlow. Begin by discovering your local folders and running services locally, then enable AI evaluation, Jenkins CI, or Agent MCP only when you need them.': '首次使用无需安装 Docker，也无需填写任何大模型 API Key。你可以直接发现并管理本机项目与本地服务，仅在需要 AI 深度评测、隔离 Jenkins 构建或接入外部 Agent 时再按需开启。',
  'Authorize a Local Folder': '授权一个本地工作目录',
  'On Desktop, the built-in 0-port Development Host (aof-hostd) starts automatically. Click Discover Local Projects and pick any trusted subfolder (such as D:\\Work). On Web, pair aof-hostd and register a folder in Settings -> Local Hosts.': '桌面端会自动启动内置 0 端口宿主机（aof-hostd），点击「立即发现本地项目」即可直接选择受信任的本地子文件夹（如 D:\\Work）并自动注册；Web 端请前往「设置与安全 → 本地宿主机」配对 aof-hostd 并添加授权目录。',
  'Discover a Local Project or Register a Git Repository': '发现本地项目或接入 Git 仓库',
  'Import a local directory as a LOCAL_ONLY project with zero Git setup (you can attach a Git repository later while keeping the same Project ID), or create a GitHub / Gitee / Local Git project directly.': '可将本地文件夹以「仅本地项目（LOCAL_ONLY）」形式零门槛接入（日后随时可关联 Git 仓库并保留同一项目 ID），也可直接新建 GitHub / Gitee / 本地 Git 项目。',
  'Launch Local Services or Run CI/CD Pipelines': '启停本地服务或触发 CI/CD 流水线',
  'Open your Project Overview to review & confirm discovered Development Services and start/stop them with bounded redacted logs. For Git-bound projects, save a Pipeline Blueprint revision and trigger deterministic CI + Quality Gate runs.': '进入项目概览页的「本地开发工作台」，先对发现的服务点击「检查并确认」再一键启停，并可查看有界脱敏运行日志；已关联 Git 的项目可在「流水线设计器」保存蓝图修订版并触发 CI 流水线与确定性质量门禁。',
  'Discover Local Projects Now': '立即发现本地项目',
  'Built-in 0-Port Desktop Host vs Companion Host': '0 端口内置桌面宿主 vs 伴侣宿主机',
  'Desktop communicates with its bundled control plane and aof-hostd over a local Windows Named Pipe (0 TCP ports exposed). In Web mode, generate a 10-minute one-time pairing token in Local Hosts settings and run aof-hostd on your Windows or WSL2 machine.': '桌面端通过本机 Windows 命名管道（Named Pipe）与内置控制面及 aof-hostd 通信，全程 0 TCP 端口暴露；Web 端可在「本地宿主机」生成 10 分钟一次性配对令牌，并在 Windows 或 WSL2 本机运行 aof-hostd。',
  'Authorized Root Safety Boundaries': '目录授权安全边界',
  'Drive roots (C:\\, D:\\) and network shares are blocked (UNSAFE_ROOT) — pick a concrete project workspace subfolder.': '禁止直接授权磁盘根目录（如 C:\\、D:\\）或网络共享路径（报错 UNSAFE_ROOT），请选择具体的工作子文件夹。',
  'Symlinks and reparse points (such as OneDrive virtual folders) are blocked (UNSAFE_PATH) — choose a regular local directory.': '禁止授权包含符号链接或重解析点的路径（如 OneDrive 云同步虚拟目录，报错 UNSAFE_PATH），请选择普通本地文件夹。',
  'Discovery is strictly read-only and bounded; deleting or unbinding a project never modifies or deletes your local source code.': '目录扫描严格只读且有界，绝不自动执行仓库脚本；解除绑定或永久删除项目绝不会修改或删除你的本机源代码。',
  'Single-Folder Browse vs Batch Directory Scan': '单项目精准接入 vs 批量目录扫描',
  'Recommended for first-time import. Navigate subfolders inside your authorized root, inspect a single project cleanly, and see bound/overlap conflicts immediately.': '推荐首次使用：在授权目录内逐层浏览文件夹，精准识别单个项目，并实时提示目录已接入或父子路径重叠状态。',
  'Automatically separates recommended application projects from nested/reference repos and supports excluding directories, pinning roots, or merging services.': '自动区分推荐主应用项目与参考/嵌套/备份目录，支持排除目录、固定独立项目以及将多个服务归并到同一项目。',
  'Safe Service Confirmation & Port Leases': '服务人工确认与端口租约保护',
  'Every newly discovered service starts unconfirmed. Click Review & Confirm to verify its Python environment (.venv / Conda / uv) or package.json script (pinned by SHA-256, shell=False). Exclusive Port Leases prevent collisions, and the platform never kills external processes.': '新发现的开发服务默认处于待确认状态，请先点击「检查并确认」核对 Python 环境（.venv / Conda / uv）或 package.json 启动脚本（SHA-256 防篡改、强制 shell=False）。平台通过独占端口租约防冲突，且绝不终止外部进程。',
  'Composable Eval Engines, Datasets & Egress Control': '可组合评估引擎、数据集与外发管控',
  'Compose up to three unified engines per pipeline: Built-in Deterministic (zero-LLM offline default), DeepEval (RAG & agent trajectory metrics), and Promptfoo (black-box HTTP E2E & AI red-team security).': '一条流水线可自由组合三大统一引擎：内置确定性基线（零 LLM 离线默认）、DeepEval（RAG 与 Agent 轨迹指标）以及 Promptfoo（黑盒 HTTP 端到端与 AI 红队安全测试）。',
  'Each engine runs with a pinned worker version by default or an explicit X.Y.Z override; resolved engine versions are recorded for strict baseline comparability.': '各引擎默认使用执行节点锁定版本，也支持按项目显式指定 X.Y.Z 版本覆盖；系统会记录实际运行的引擎版本指纹用于严格基线可比性校验。',
  'Each Eval Dataset carries a sensitivity level (PUBLIC / INTERNAL / RESTRICTED) and an Allow External LLM switch; external model calls and external Langfuse score export are blocked when disabled.': '每个评估数据集均带有敏感级别（公开 / 内部 / 受限）与「允许调用外部大语言模型」开关，关闭时系统会严格阻断外部模型外发及外部 Langfuse 分数上报。',
  'Capture immutable read-only Knowledge Snapshots (local files, HTTP API, MySQL views, Milvus REST) tagged with Authority Tiers T1–T5, and review Playbook or optional Langfuse trace candidates before publishing a Dataset Version.': '支持从只读外部知识源（本地文件、HTTP API、MySQL 视图、Milvus REST）采集不可变知识快照（标注权威层级 T1–T5），并审阅评估剧本或可选 Langfuse 失败 Trace 导入的候选用例后再发布不可变数据集版本。',
  '5-State Deterministic Quality Gate': '五态确定性质量门禁',
  'GateEngine is 100% deterministic and policy-driven — pass/fail release authority is never delegated to free-form LLM judgment.': '质量门引擎（GateEngine）100% 确定性按策略裁决，绝不将发布放行权交给自由文本 LLM 判断。',
  'Missing eval reports, crashed evaluators, empty datasets, or uncomputable metrics yield ERROR. Both FAIL and ERROR block protected deployment stages.': '评估报告缺失、评估器异常崩溃、空数据集或必需指标不可计算均判定为 ERROR；受保护部署阶段在 FAIL 与 ERROR 时一律阻断（Fail Closed）。',
  'Baseline Comparability, Waivers & Human Review': '基线可比性、门禁豁免与人工复核',
  'Baseline deltas are computed only when comparability is DIRECT (matching Dataset Version content hash and evaluator config); mismatches are flagged LIMITED or INCOMPATIBLE.': '仅当基线与目标运行的「可比性」为 DIRECT（数据集版本哈希与评估器配置均一致）时才计算指标差值，否则标记为 LIMITED 或 INCOMPATIBLE 防止误导。',
  'Authorized operators can record an audited Gate Waiver for FAIL or WARNING verdicts, while ERROR always requires corrected evidence in a new Pipeline Run.': '针对 FAIL 或 WARNING 裁决，有权限成员可记录带审计日志的「门禁豁免」；但 ERROR 不可豁免，必须在新一次流水线运行中补齐有效证据。',
  'On-Demand Built-in CI Execution Engine (Docker + Jenkins)': '按需启停内置 CI 执行面（Docker + Jenkins）',
  'Local project discovery, datasets, knowledge snapshots, and zero-port MCP all run with 0 Docker containers.': '本地项目发现、数据集、外部知识快照与零端口 MCP 均以 0 Docker 容器运行。',
  'When you want isolated Jenkins builds, container evaluation, or managed/Compose deployments, open the CI Engine dialog from the top bar to preflight Docker Desktop, start the built-in stack, and auto-bind encrypted workspace credentials.': '需要隔离 Jenkins 构建、容器评测或受控发布时，点击顶部栏「启动 CI 执行面」即可体检 Docker Desktop、一键启动内置容器栈，并自动生成加密凭据绑定到当前工作区。',
  'Stop the CI Engine anytime to release RAM. Deployments acquire an exclusive environment mutex lock and preserve persistent volumes on rollback.': '不需要 CI/CD 时可随时一键停止 CI 执行面释放内存；受控发布自动加环境部署锁防并发，回滚时保留持久化数据卷。',
  'Agent MCP Integration (Antigravity / Cursor / Claude)': 'Agent MCP 接入（Antigravity / Cursor / Claude）',
  'Create a scoped viewer or operator Agent Token in Settings -> Agent MCP (1–365 day expiry, revocable anytime).': '在「设置与安全 → Agent MCP 接入」创建受限作用域令牌（viewer 只读 或 operator 操作员），支持 1–365 天有效期并可随时吊销。',
  'Desktop offers 1-click installation into Antigravity, Cursor, and Claude Desktop over the zero-port stdio pipe (--pipe auto). Web mode provides copyable Streamable HTTP (/mcp) and stdio JSON configs.': '桌面端支持一键写入 Antigravity、Cursor 与 Claude Desktop 的零端口 stdio 配置（--pipe auto）；Web 端提供 Streamable HTTP（/mcp）与 stdio 桥接配置一键复制。',
  'Security boundary: Agent tokens can inspect context, manage confirmed local services, trigger/diagnose runs, and draft candidates — they can NEVER read secrets, waive gates, self-approve, or deploy releases.': '安全边界：Agent 令牌可读取项目上下文、启停已确认本地服务、触发/诊断流水线及起草候选用例，但严禁读取密钥、豁免门禁、自审用例或直接执行发布。',
  'Open CI Execution Engine': '查看 CI 执行面',
  'Create Agent MCP Token': '生成 Agent MCP 令牌',
  'Cannot find my project or Authorized Directory list is empty': '找不到授权目录，或「发现本地项目」提示目录为空',
  'AgentOpsFlow never scans your whole disk automatically. On Desktop, click Choose Authorized Folder directly inside Discover Local Projects to pick a project folder and register it in 1 click. On Web, open Settings -> Local Hosts to pair aof-hostd and add a root.': '平台默认不会扫描全盘。桌面端可直接在「发现本地项目」弹窗中点击「选择本地授权文件夹...」一键注册并浏览；Web 端请前往「设置与安全 → 本地宿主机」配对 aof-hostd 并添加授权目录。',
  'Error UNSAFE_ROOT or UNSAFE_PATH when choosing a folder': '选择目录时报错 UNSAFE_ROOT 或 UNSAFE_PATH',
  'UNSAFE_ROOT means a drive root (e.g. C:\\, D:\\) or network share was selected — choose a specific subfolder like D:\\Projects instead. UNSAFE_PATH means the folder or a parent uses a symlink/reparse point (such as OneDrive virtual folders) — move or select a regular local folder.': 'UNSAFE_ROOT 表示选择了磁盘根目录（如 C:\\、D:\\）或网络共享路径，请改选具体子文件夹（如 D:\\Projects）；UNSAFE_PATH 表示所选目录或其父目录含符号链接/重解析点（常见于 OneDrive 云同步文件夹），请改选普通本地文件夹。',
  'Custom admin password vs Auto sign-in on this PC': '自定义管理员密码与「下次本机免密码自动登录」如何联动？',
  'Desktop starts with a machine-local installation key and keeps auto sign-in OFF by default. You can set a custom password in Settings -> Account & Login (leave current password blank on first Desktop setup). Setting a custom password automatically disables passwordless auto sign-in.': '桌面端初次安装使用本机随机安装密钥，且免密自动登录默认关闭。前往「设置与安全 → 账号与登录」首次设置密码时，当前密码可留空；一旦设置了自定义密码，免密自动登录将自动关闭，后续登录和改密均需验证密码。',
  'Local service port conflict (PORT_IN_USE_EXTERNAL / PORT_LEASE_CONFLICT)': '本地服务端口被占用（PORT_IN_USE_EXTERNAL / PORT_LEASE_CONFLICT）',
  'By design, AgentOpsFlow never terminates external host processes. Use Resolve Port Conflict in the Local Dev Workbench to launch temporarily on a free port without editing source code, or edit the permanent service port in Configure.': '出于安全红线，平台绝不会强杀本机其他外部进程。请在本地开发工作台点击「处理端口冲突」使用空闲端口临时启动（不改源代码），或点击「配置」永久修改服务端口。',
  'Docker not running or Jenkins shows UNCONFIGURED / DOWN': 'Docker 未运行，或系统状态中 Jenkins 显示「未配置 / 异常」',
  'If you only manage local projects, datasets, knowledge sources, or Agent MCP, Docker and Jenkins are optional. When you need CI/CD builds or Compose deployments, open the CI Execution Engine to check Docker Desktop and start/auto-configure Jenkins.': '若仅使用本地项目发现、数据集、外部知识源或 Agent MCP，可以完全忽略 Docker 与 Jenkins。仅在需要跑 CI/CD 流水线或容器部署时，点击「查看 CI 执行面」检查 Docker Desktop 并一键启动自动配置的内置 Jenkins。',
  'Read-only external knowledge sources, immutable snapshots, and T1–T5 authority verification.': '只读外部知识源、不可变快照与 T1–T5 权威层级核验。',
  'No knowledge sources configured yet.': '尚未配置任何外部知识源。',
  'No snapshots captured yet.': '尚未采集任何知识快照。',
  Connector: '连接器类型',
  View: '查看',
  'Reference (T1/T2)': '权威参考快照 (T1/T2)',
  'Comparison (T2/T3/T4/T5)': '待比对快照 (T2/T3/T4/T5)',
  'Query (Optional)': '检索条件（可选）',
  'Max Items': '最大采集条目数',
  Role: '角色',
  Revoke: '吊销',
  Local: '本地',
  Rejected: '已拒绝',
  Created: '创建时间',
  Boundary: '目录边界',
  'Root Name': '根目录名',
  Host: '宿主机',
  'Authorized Root': '授权目录',
  'Relative Path': '相对路径',
  'Base URL': '基础地址 (Base URL)',
  'Default Path': '默认路径',
  'Auth Scheme': '认证方式',
  'Bearer Token': 'Bearer 令牌',
  'Custom Header': '自定义请求头',
  'Auth Header': '认证请求头名称',
  Database: '数据库名称',
  'View Name': '视图名称',
  'ID Column': '主键列',
  'Content Columns (comma)': '正文列（逗号分隔）',
  'Milvus REST Base URL': 'Milvus REST 地址',
  Collection: '集合名称 (Collection)',
  'Content Field': '正文字段',
  'Rule:': '规则说明：',
  'Rationale:': '设计依据：',
  'Confirm cited oracle supports expected outcome': '确认所引权威证据足以支撑预期结果',
  Input: '输入',
  'Expected / Assertions': '预期输出 / 结构化断言',
  'Expected Tools': '预期工具调用',
  '[] (0 tools expected)': '[]（预期不调用工具）',
  'Expected Contexts': '预期参考上下文',
  'Input JSON': '输入 JSON',
  'Expected Output / $aof_assertions JSON': '预期输出 / $aof_assertions JSON',
  'Python Script (.py)': 'Python 脚本 (.py)',
  'Python Uvicorn (ASGI)': 'Python Uvicorn (ASGI)',
  'Node.js Script (.js/.mjs/.cjs)': 'Node.js 脚本 (.js/.mjs/.cjs)',
  'Node Package Script (npm/pnpm/yarn)': 'Node 包脚本 (npm/pnpm/yarn)',
  'Too many sign-in attempts. Please wait a moment and try again.': '登录尝试过于频繁，请稍候片刻后重试。',
  'Desktop sign-in bridge failed': '桌面端免密登录通道异常',
  'Desktop sign-in bridge failed. Please try again or sign in with password.': '桌面端免密登录通道异常，请重试或改用账号密码登录。',
  'Custom password is active on this device; passwordless auto sign-in cannot be enabled.': '本机已设置自定义管理员密码，无法开启免密自动登录。',
  'Please click Browse Folder... to choose a local folder for the built-in Desktop host.': '请先点击「选择本地文件夹...」为内置桌面宿主机选择一个具体的本地目录。',
  'Pair an additional external companion host (Advanced)': '手动配对其他外部宿主机（高级）',
  'Revoking the built-in Desktop host will disconnect local project discovery and service management until it is paired again. Are you sure you want to continue?': '吊销内置桌面宿主机将断开本地项目发现与服务管理功能，需重新配对后才能恢复。确认继续吊销吗？',
  'Revoking this host disconnects its companion daemon and blocks future local workspace commands until re-paired.': '吊销后将断开该宿主伴侣连接，并阻止后续本地工作台命令，直至重新配对。',
  'For local folders without Git, use Discover Local Projects.': '未接入 Git 的本地文件夹请使用「发现本地项目」。',
  'Only needed when attaching Git & CI/CD': '仅在接入 Git 与 CI/CD 时需要',
  'Local-only projects run directly in the Local Dev Workbench above with zero Docker or Git setup. Expand or attach a Git repository whenever you want CI/CD pipelines and deployments.': '仅本地项目无需 Docker 或 Git，直接在上方「本地开发工作台」即可运行管理；如需配置 CI/CD 流水线或受控部署，可展开体检或先关联 Git 仓库。',
  '0-Port Desktop mode does not expose an inbound HTTP port for external Git webhooks. Run CI pipelines manually/on schedule here, or expose the Web/Server control plane to receive GitHub/Gitee webhooks.': '0 端口桌面端默认不开放入站 HTTP 端口，无法直接接收外部 Git Webhook 回调。你可以在此处手动或定时触发 CI 流水线；如需 GitHub/Gitee Webhook 自动触发，请使用 Web / 服务端部署模式。',
  '0-Port Desktop mode does not expose an inbound HTTP port for external Git webhooks. Run CI pipelines manually/on schedule here, or expose the Web/Server control plane to receive GitHub/Gitee/GitLab/Gitea webhooks.': '0 端口桌面端默认不开放入站 HTTP 端口，无法直接接收外部 Git Webhook 回调。你可以在此处手动或定时触发 CI 流水线；如需接收 GitHub/Gitee/GitLab/Gitea Webhook，请使用 Web / 服务端部署模式。',
  gitlab: 'GitLab（自托管 / 云端）',
  gitea: 'Gitea / Forgejo',
  generic_git: '通用 Git（HTTPS / SSH）',
  'Local Git (Server Mount)': '本地 Git（服务端挂载）',
  git_ssh: 'Git SSH 私钥',
  'Project Source Mode': '项目来源模式',
  'Git Repository': 'Git 仓库',
  'Local / Snapshot Project': '本地 / 源码快照项目',
  'Git SSH Private Key Credential': 'Git SSH 私钥凭据',
  'Select a git_ssh private key credential': '请选择 git_ssh 私钥凭据',
  'SSH checkout uses dedicated git_ssh keys (separate from deployment server keys) and workspace ssh_known_hosts.': 'SSH 拉取使用专用 git_ssh 私钥（与部署服务器 ssh 私钥严格隔离）及工作区共享 ssh_known_hosts。',
  'Internal / self-hosted Git servers must be allowlisted in Git & Network settings (custom CA PEM also supported; no insecure TLS skip).': '公司内网 / 自托管 Git 服务器须先在「Git 与网络」加入白名单（支持上传内网根证书 CA PEM，绝不跳过 TLS 校验）。',
  'Supports HTTPS PAT or SSH URLs (git@host:org/repo.git). Manage internal hosts & ssh_known_hosts in Git & Network settings.': '支持 HTTPS PAT 或 SSH 地址（git@host:org/repo.git）。可在「Git 与网络」配置内网白名单与 ssh_known_hosts。',
  'Use an HTTPS URL with a PAT credential here, or choose Generic Git (HTTPS / SSH) for SSH URLs. Manage internal hosts & ssh_known_hosts in Git & Network settings.': '此处请填写 HTTPS 仓库地址并搭配 PAT 凭据；如需使用 SSH 地址，请切换为「通用 Git（HTTPS / SSH）」。可在「Git 与网络」配置内网白名单与 ssh_known_hosts。',
  'SSH URLs are only supported with the Generic Git (HTTPS / SSH) provider': 'SSH 仓库地址仅支持「通用 Git（HTTPS / SSH）」提供方',
  'REST providers (GitHub, Gitee, GitLab, Gitea) require an HTTPS/HTTP URL. Switch to Generic Git to use SSH + git_ssh keys.': 'GitHub、Gitee、GitLab、Gitea 均基于 REST API 扫描，需填写 HTTPS/HTTP 地址；使用 SSH + git_ssh 私钥请一键切换至「通用 Git」。',
  'Switch to Generic Git (HTTPS / SSH)': '切换为通用 Git（HTTPS / SSH）',
  'Settings -> Git & Network': '设置 → Git 与网络',
  'Creates a LOCAL_ONLY project with zero Git setup. Run CI, AI Eval, Quality Gates, and Compose deployments via immutable Source Snapshots (capture from bound local folder or upload .tar.gz / .zip), and attach a Git repository anytime later while keeping the same Project ID.': '零 Git 配置创建本地项目（LOCAL_ONLY）：通过不可变源码快照（一键采集绑定本地目录或上传 .tar.gz / .zip）即可运行完整 CI、AI 评测、质量门禁与 Compose 部署，后续也可随时关联 Git 仓库并保留同一项目 ID。',
  'Git & Network': 'Git 与网络',
  'Git & Network Policy': 'Git 与网络策略',
  'Strict SSRF Denylist Always Enforced': '强制 SSRF 拒绝名单（不可绕过）',
  'Loopback (127.0.0.0/8, ::1, localhost), link-local (169.254.0.0/16), cloud metadata (169.254.169.254, 100.100.100.200), own platform services, and internal infra/control-plane ports remain unconditionally blocked even if allowlisted. TLS verification is never skipped (upload an internal CA PEM instead).': '回环地址（127.0.0.0/8、::1、localhost）、链路本地地址（169.254.0.0/16）、云元数据地址（169.254.169.254、100.100.100.200）、平台自身服务及内网基础设施/控制面端口始终无条件阻断，即使加入白名单亦不可访问。绝不跳过 TLS 校验（请上传内网 CA 证书 PEM）。',
  'Allowed Internal Git Hosts & CIDRs': '允许访问的内网 Git 主机与 CIDR 白名单',
  'One host, host:port, *.corp.internal, or RFC1918/ULA CIDR per line (e.g. gitlab.corp.internal, 10.20.0.0/24)': '每行一个主机名、host:port、*.corp.internal 或 RFC1918/ULA 网段（如 gitlab.corp.internal、10.20.0.0/24）',
  'Required for private/self-hosted GitLab, Gitea/Forgejo, or Generic Git servers resolving to internal private IPs.': '接入解析到内网私有 IP 的自托管 GitLab、Gitea/Forgejo 或通用 Git 服务器时必须配置。',
  'Allow Plaintext HTTP Hosts (Internal Only)': '允许明文 HTTP 的内网主机（仅限私有网段）',
  'Optional subset of Allowed Internal Git Hosts permitted to use http:// (never allowed for public IPs)': '可选，须为上方内网白名单的子集，仅允许对内网私有 IP 使用 http://（公网 IP 始终禁止明文 HTTP）',
  'Workspace Shared SSH known_hosts': '工作区共享 SSH known_hosts',
  'Paste ssh-keyscan lines shared across all SSH Git repositories in this workspace (StrictHostKeyChecking=yes; @cert-authority / @revoked rejected)': '粘贴 ssh-keyscan 公钥指纹，供本工作区所有 SSH Git 仓库共享（强制 StrictHostKeyChecking=yes；拒绝 @cert-authority / @revoked）',
  'Internal Root / Intermediate CA Bundle (PEM, Optional)': '内网根证书 / 中间证书链 CA Bundle（PEM，可选）',
  'Paste -----BEGIN CERTIFICATE----- X.509 PEM certificate(s) for internal TLS verification (private keys rejected)': '粘贴 -----BEGIN CERTIFICATE----- 格式的 X.509 证书链，用于验证内网 Git HTTPS 证书（严禁粘贴私钥）',
  'Paste unencrypted OpenSSH / PEM private key for Git checkout (separate from deploy SSH keys)': '粘贴用于 Git 拉取的未加密 OpenSSH / PEM 私钥（与部署目标服务器 SSH 私钥严格隔离）',
  'Source & Snapshots': '源码与快照',
  'Source Snapshot': '源码快照',
  Snapshot: '快照',
  'Snapshot & Run CI': '采集快照并运行 CI',
  'Capture Snapshot & Run CI': '采集快照并运行 CI',
  'Capture Local Snapshot': '采集本地源码快照',
  '+ Capture Fresh Local Snapshot': '+ 采集最新本地快照',
  'Capture & Run': '采集并运行',
  'Upload Archive (.tar.gz / .zip)': '上传源码归档 (.tar.gz / .zip)',
  'Upload Archive': '上传归档',
  '+ Upload Archive': '+ 上传源码归档',
  'Upload Snapshot': '上传快照',
  'Start Built-in CI Engine': '启动内置 CI 执行面',
  'Built-in CI Engine is currently stopped': '内置 CI 执行面当前已停止',
  'No Source Snapshot captured yet. Capture from your bound local folder or upload a .tar.gz / .zip archive to run CI, AI Eval, Quality Gates, and Compose deployments without Git.': '尚未采集源码快照。点击采集已绑定的本地文件夹或上传 .tar.gz / .zip 归档，无需 Git 即可运行 CI、AI 评测、质量门禁与 Compose 受控部署。',
  'Recent Source Snapshots': '近期源码快照',
  'Snapshot SHA-256': '快照 SHA-256',
  'Snapshot ID': '快照 ID',
  Origin: '来源',
  HOSTD_LOCAL: '本地宿主采集 (aof-hostd)',
  ARCHIVE_UPLOAD: '归档上传',
  Files: '文件数',
  files: '个文件',
  Label: '标签',
  'Label (Optional)': '标签（可选）',
  'Snapshot Label (Optional)': '快照标签（可选）',
  'Archive File': '归档文件',
  'e.g. pre-release-check': '例如：pre-release-check',
  'e.g. local-ci-check': '例如：local-ci-check',
  'Max 50 MiB compressed / 200 MiB uncompressed / 10,000 files. Secret files (.env*, *.pem, *.key, id_rsa) are rejected (422 SECRET_FILE_DETECTED) — store runtime secrets in encrypted env_bundle credentials.': '限制：压缩包最大 50 MiB / 解压后最大 200 MiB / 最多 10,000 个文件。直接上传会严格拒绝敏感文件（.env*、*.pem、*.key、id_rsa，返回 422 SECRET_FILE_DETECTED）— 运行时密钥请配置在加密 env_bundle 凭据中。',
  'Captures a fresh immutable Source Snapshot from your bound local folder (auto-excluding .git/, .venv/, node_modules/, .env*, and keys) and triggers a CI Pipeline Run immediately.': '将从已绑定的本地文件夹采集最新不可变源码快照（自动排除 .git/、.venv/、node_modules/、.env* 与私钥），并立即触发 CI 流水线运行。',
  'Select a Source Snapshot': '选择一个源码快照',
  'No Source Snapshots yet': '暂无源码快照',
  'Detection snapshot': '检测快照',
  'Capture or upload a Source Snapshot first to detect stack manifests automatically.': '请先采集或上传一个源码快照，以自动识别技术栈与容器清单。',
  'Jenkinsfile detected in the selected Source Snapshot.': '在所选源码快照中检测到已有 Jenkinsfile。',
  'Source Revision': '源码修订',
  'Cross-project Jenkins CI/CD pipeline history and triggers across Git repositories and Local Source Snapshot projects.': '跨项目 Jenkins CI/CD 流水线运行历史与触发入口（统一支持 Git 仓库项目与本地源码快照项目）。',
  'GitLab Webhook URL': 'GitLab Webhook 地址',
  'Gitea Webhook URL': 'Gitea Webhook 地址',
  'Configure HMAC-SHA256 secret (X-Hub-Signature-256) matching the Webhook Secret Credential below.': '请配置与下方 Webhook 密钥凭据一致的 HMAC-SHA256 密钥（X-Hub-Signature-256）。',
  'Configure Gitee WebHook token/signature matching the Webhook Secret Credential below.': '请配置与下方 Webhook 密钥凭据一致的 Gitee WebHook 令牌或签名密钥。',
  'Configure Secret Token (X-Gitlab-Token) matching the Webhook Secret Credential below. AgentOpsFlow also verifies live branch head before triggering.': '请配置与下方 Webhook 密钥凭据一致的 Secret Token（X-Gitlab-Token）。AgentOpsFlow 触发前还会实时核验分支最新提交哈希。',
  'Configure HMAC-SHA256 secret (X-Gitea-Signature) matching the Webhook Secret Credential below.': '请配置与下方 Webhook 密钥凭据一致的 HMAC-SHA256 密钥（X-Gitea-Signature）。',
  'This Git provider does not use a standardized inbound webhook endpoint. Trigger pipelines manually or configure Schedule / SCM poll cron in Pipeline Designer.': '该 Git 提供方无统一入站 Webhook 协议。请手动触发流水线，或在流水线设计器中配置定时（Schedule）或轮询（SCM poll）计划。',
  SCANNED: '仓库已扫描',
  SNAPSHOT_SCANNED: '快照已扫描',
  UNREACHABLE: '仓库不可达',
  AUTH_REQUIRED: '需要认证凭据',
  HOST_NOT_ALLOWED: '主机未在 Git 与网络白名单中放行或命中 SSRF 拒绝名单（请前往「设置与安全 → Git 与网络」配置）',
  SECRET_FILE_DETECTED: '归档中检测到敏感文件（如 .env、*.pem、*.key、id_rsa），已拒绝上传；请移除敏感文件并将密钥配置至加密 env_bundle 凭据',
  SNAPSHOT_CAPTURE_FAILED: '本地源码快照采集失败，请确认宿主机在线且授权目录可访问',
  SNAPSHOT_CAPTURE_TIMEOUT: '本地源码快照采集超时，请检查宿主机状态后重试',
  SNAPSHOT_NOT_FOUND: '未找到对应的源码快照',
  SNAPSHOT_REQUIRED: '请先采集或上传源码快照后再执行此操作',
  SOURCE_SNAPSHOT_REQUIRED: '请先采集或上传源码快照后再执行此操作',
  SNAPSHOT_ARCHIVE_UNAVAILABLE: '该源码快照归档文件不可用或已清理，请重新采集或上传源码快照',
  LOCAL_BINDING_REQUIRED: '当前项目尚未绑定在线的本地工作区目录，请先绑定本地目录或改为上传归档',
  ALREADY_GIT_BOUND: '该项目已关联 Git 仓库，无需重复绑定',
  DESKTOP_UPLOAD_TOO_LARGE: '归档体积超过桌面端单次直接上传上限（11 MiB）。请改用一键「采集本地源码快照」（aof-hostd 4 MiB 分块传输，最高支持 50 MiB）',
  'Import a local directory as a LOCAL_ONLY project with zero Git setup (and run full CI/Eval/Gate/Compose pipelines via immutable Source Snapshots — 1-click local capture or .tar.gz / .zip upload), or register a GitHub, Gitee, self-hosted GitLab, Gitea/Forgejo, or Generic Git (HTTPS / SSH) repository directly.': '可将本地文件夹以「仅本地项目（LOCAL_ONLY）」零门槛接入，直接通过不可变源码快照（一键采集本地目录或上传 .tar.gz / .zip）跑通完整 CI / AI 评测 / 质量门禁 / Compose 部署；也可直接新建 GitHub、Gitee、自托管 GitLab、Gitea/Forgejo 或通用 Git（HTTPS / SSH）仓库项目。',
  'Open your Project Overview to manage local Development Services, capture/upload a Source Snapshot for 1-click Snapshot & Run CI, or save a Pipeline Blueprint revision and trigger deterministic CI + AI Evaluation + Quality Gate runs.': '进入项目概览页管理本地开发服务，或一键采集/上传源码快照并执行「采集快照并运行 CI」；也可在流水线设计器保存蓝图修订版并触发确定性 CI + AI 评测 + 质量门禁运行。',
  'Internal GitLab / Gitea / SSH blocked (HOST_NOT_ALLOWED) or Snapshot upload rejected (SECRET_FILE_DETECTED)': '公司内网 GitLab / Gitea / SSH 被拦截（HOST_NOT_ALLOWED）或源码快照上传报错（SECRET_FILE_DETECTED）',
  'Private/self-hosted Git servers must be added to Settings -> Git & Network (Allowed Internal Git Hosts, shared ssh_known_hosts, and optional internal CA PEM; loopback/metadata/platform ports remain unconditionally blocked and TLS verification is never skipped). For SSH repositories, store a dedicated git_ssh credential in Credentials Vault. When capturing Local Source Snapshots via aof-hostd, .git/, .venv/, node_modules/, .env*, and private keys are auto-excluded (.env.example/.sample/.template allowed); direct .tar.gz/.zip upload hard-rejects secret files with 422 SECRET_FILE_DETECTED so secrets stay inside encrypted env_bundle credentials.': '接入内网/自托管 Git 服务器前，请先在「设置与安全 → Git 与网络」配置内网主机白名单、工作区共享 ssh_known_hosts 及可选内网根证书 CA PEM（回环/元数据/平台端口始终无条件阻断，且绝不跳过 TLS 校验）；SSH 仓库须在凭据库中新建专用 git_ssh 私钥凭据。通过 aof-hostd 一键采集本地快照时，会自动排除 .git/、.venv/、node_modules/、.env* 与私钥（保留 .env.example/.sample/.template）；直接上传 .tar.gz / .zip 归档若含敏感文件则会严格返回 422 SECRET_FILE_DETECTED，确保密钥仅通过加密 env_bundle 注入。',
  'No baseline evaluation is pinned yet': '当前项目尚未设置基线评估',
  'Baseline delta rules require a pinned Baseline Eval Run. Verify this evaluation result, pin it as the project baseline, then re-run the pipeline.': '当前策略包含「基线差值」规则，必须先固定一个基线评估运行。请核对本次评估结果，确认无误后将其设为项目基线，再重新运行流水线。',
  'Dataset version changed — re-baseline required': '数据集版本已变更，需要重建基线',
  'This run used a different dataset content hash than the pinned baseline. Review the new evaluation results, pin this run as the new baseline, then re-run.': '本次运行使用的数据集内容哈希与旧基线不一致，无法直接计算差值。请核对新版评估结果无误后，将其设为新基线再重新运行。',
  'Evaluator settings or engine versions differ from baseline': '评估器配置或引擎版本与基线不一致',
  'Baseline deltas require matching evaluator configuration, trial settings, and engine versions. Pin this evaluation as the new baseline after verification, or restore matching settings.': '基线差值要求评估器配置、试验设置与引擎版本均与基线一致。请核对本次结果后更新基线，或恢复一致配置再重跑。',
  'Set This Evaluation as Baseline': '将本次评估设为基线',
  'Pinned as Current Baseline · Re-run pipeline to re-evaluate': '已设为当前项目基线 · 重新运行流水线即可重新校验门禁',
  'Open Quality Gates': '前往质量门',
  'Baseline delta rules require a pinned Baseline Eval Run': '基线差值规则需要先设置基线评估运行',
  'No baseline is set for this project yet. After the first evaluation completes, review its results and save it as the baseline below, then re-run.': '当前项目尚未设置基线。首次运行完成后，请核对评估结果并在下方将其保存为基线，随后重新运行即可正常比对。',
  'Error Code': '错误码',
  'e.g. C:\\path\\to\\shared\\.venv or /path/to/.venv': '例如：C:\\path\\to\\shared\\.venv 或 /path/to/.venv',
  'Python Module (python -m)': 'Python 包模块 (python -m)',
  'App factory mode (--factory, e.g. create_app)': '应用工厂模式（--factory，适用于 create_app() 工厂函数）',
  'Process is running, but the health check ({target}) failed. If your app has no such endpoint, stop the service and update the probe path or switch to TCP under Configure -> Advanced Options.': '服务进程已运行，但健康检查（{target}）未通过；如项目没有该接口，请先停止服务，再在「配置 → 自定义启动命令与高级参数」修改探针路径或改用 TCP。',
  'More': '更多',
  'Re-detect': '重新自动识别',
  'Re-detect Services': '重新自动识别服务',
  'Re-detect this service': '自动识别填充',
  'Apply Detected Config': '应用识别结果',
  'Confirm & Start': '一键确认并启动',
  'Adjust Config': '调整配置',
  'Network Access (--host)': '网络访问范围 (--host)',
  'Local Only (127.0.0.1)': '仅本机 (127.0.0.1)',
  'Tailscale Only': '仅 Tailscale 访问',
  'LAN & Mobile (0.0.0.0)': '本机 + 局域网 / 手机 (0.0.0.0)',
  'Custom IP Address': '自定义监听 IP',
  'Tailscale IP': 'Tailscale 地址',
  'Listen IP Address': '监听 IP 地址',
  'Listening on 0.0.0.0 allows other devices on your LAN or Tailscale network to reach this dev service. Make sure your app has appropriate access control.': '监听 0.0.0.0 后，同一局域网或 Tailscale 网络内的手机/电脑均可访问该开发服务，请确认项目已具备必要的访问控制。',
  'No Tailscale IP detected automatically; enter your Tailscale 100.x IP below.': '未自动检测到 Tailscale 网卡 IP，请在下方手动输入 100.x 地址。',
  'Hot Reload (--reload)': '热重载 (--reload)',
  'Auto-reload on Python code changes (uvicorn --reload)': '代码改动时自动重启（uvicorn --reload）',
  'Custom Launch Command & Advanced Options': '自定义启动命令与高级参数',
  'Hide Custom Launch & Advanced Options': '收起自定义启动命令与高级参数',
  'Launch Preview': '启动命令预览',
  'Extra CLI Arguments': '额外启动参数（可选）',
  'e.g. --config configs/app.yaml --log-level debug': '例如：--config configs/app.yaml --log-level debug',
  'Dev Environment Variables (KEY=VALUE per line)': '服务临时环境变量（每行 KEY=VALUE，可选）',
  'For non-secret dev flags only (e.g. LOG_LEVEL=debug). Do not store API keys or passwords here.': '仅用于非敏感开发开关（如 LOG_LEVEL=debug），切勿在此填写密钥或密码。',
  'Invalid bind IP address. Enter a valid IPv4 or IPv6 address (e.g. 100.64.0.10 or 0.0.0.0).': '监听 IP 格式无效，请输入合法的 IPv4 或 IPv6 地址（例如 100.64.0.10 或 0.0.0.0）。',
  'Invalid environment variable line: {line}. Use KEY=VALUE format.': '环境变量格式错误：{line}，请使用 KEY=VALUE 格式。',
  'Auto-detected {count} service(s) using the latest static analyzer (zero code execution). Review and apply below.': '已通过最新静态发现引擎重新识别到 {count} 个服务（零代码执行），核对后可一键应用：',
  'No runnable services were detected in this directory.': '当前目录未识别到可运行服务。',
  'Update Existing': '更新已有服务',
  'Add New': '新增服务',
  'Stop service before applying': '请先停止运行中的服务再应用',
  'Matched {matched}/{total} deps': '已匹配 {matched}/{total} 项依赖',
  'Quick Fix Suggestion': '智能排查与一键修复',
  'Last run exited with missing Python package "{pkg}". Project virtualenv "{venv}" is available locally.': '上次运行日志显示缺少依赖「{pkg}」，检测到项目自带虚拟环境「{venv}」。',
  'Switch to Project .venv & Restart': '一键切换到项目 .venv 并重启',
  'Last run exited with missing Python package "{pkg}". Install it in the selected environment, switch Python Environment under Configure, or run AI Root-Cause Diagnosis.': '上次运行日志显示缺少依赖「{pkg}」，请在目标环境中安装依赖、在「配置」中切换 Python 环境，或点击「AI 根因诊断」。',
  'Last run could not connect to external dependency {dep}. Start that dependency first (e.g. docker compose up -d) and retry.': '上次运行无法连接外部依赖 {dep}，请先启动对应依赖服务（如 docker compose up -d）后重试。',
  'Last run hit a connection refused error to an external dependency (DB/Redis/broker). Start required dependencies first and retry.': '上次运行遇到外部依赖连接被拒（数据库 / Redis / 消息队列未启动），请先启动依赖服务后重试。',
  'Last run failed because required environment variable "{name}" is missing. Add it to .env or Launch Env Vars under Configure.': '上次运行缺少必填环境变量「{name}」，请在本地 .env 或服务「配置 → 高级选项 → 环境变量」中补充。',
  'Last run failed with a relative import error when launched as a bare script. Switch to Uvicorn or python -m mode under Configure, or run AI Root-Cause Diagnosis.': '上次运行以脚本方式启动触发了相对导入错误，请在「配置」中切换为 Uvicorn 或 python -m 模式，或点击「AI 根因诊断」。',
  'Port appears to be already in use.': '目标端口似乎已被其他进程占用。',
  'Root Cause & Fix Guide': '查看根因与解决指南',
  'Root Cause & Troubleshooting Guide': '故障根因与解决指南',
  'Copy Summary': '复制诊断摘要',
  'Why This Happened (Root Cause)': '为什么会这样（根因分析）',
  'View Recent Log Excerpt': '查看最近日志摘录',
  'How to Try Resolving It': '如何尝试解决',
  'AI Root-Cause Diagnosis': 'AI 根因诊断',
  'Local Model · Offline & Private': '本地模型 · 离线无外发',
  'Cloud Model · Redacted & Confirmed': '云端模型 · 脱敏后确认发送',
  'No Model Configured': '尚未配置 AI 模型',
  'Checking workspace AI model configuration...': '正在检查工作区 AI 模型配置...',
  'No AI model is configured yet. We recommend setting up a local model first (e.g. Ollama) so logs never leave your machine with zero privacy risk. You can also configure a cloud model — sensitive secrets and host paths are automatically redacted and shown for your confirmation before sending.': '当前尚未配置 AI 模型。推荐优先配置本地模型（例如 Ollama），日志与配置完全不出本机、零隐私泄露风险；如无本地算力也可配置云端模型，平台会自动脱敏密钥与本机路径，并在发送前展示完整脱敏内容经您确认。',
  'Configure Local / Cloud AI Model': '前往配置本地 / 云端模型',
  'View Setup Guide': '查看配置教程',
  'Cloud': '云端',
  'Run AI Root-Cause Diagnosis': '开始 AI 根因诊断',
  'Preview & Diagnose with Cloud AI': '预览脱敏内容并云端诊断',
  'Inspect Redacted Payload': '查看脱敏发送内容',
  'External cloud AI is blocked because this project contains restricted data. Configure a local model (Ollama) to diagnose offline.': '当前项目包含受限数据（RESTRICTED / 禁止外发），已阻止发送到外部云端模型。建议配置本地模型（Ollama）进行离线诊断。',
  'Configure Local Model': '前往配置本地模型',
  'Exact redacted evidence that will be sent to your local model (no .env, secrets masked, host paths stripped):': '以下为发送给本地模型的完整脱敏证据（不含 .env，密钥已打码，本机绝对路径已剥离）：',
  'Review the exact redacted payload below before sending to the cloud model (no .env, secrets masked, host paths stripped):': '发送给云端模型前请确认以下脱敏证据（不含 .env，密钥已打码，本机绝对路径已剥离）：',
  'Confirm & Send to Cloud Model': '确认发送到云端模型',
  'Local AI Analysis': '本地模型分析结果',
  'Cloud AI Analysis': '云端模型分析结果',
  'Likely Root Causes': '最可能根因',
  'View Redacted Evidence Sent to Model': '查看实际发送给模型的脱敏证据',
  'Service config updated — previous failure cleared. Click Start to run with the new config.': '服务配置已更新，上次运行报错已清除。点击「启动」以新配置运行。',
  'Apply & Start': '应用并启动',
  'Applied detected config and started: {items}.': '已应用识别配置并触发启动：{items}。',
  'Updated service config ({items}). Previous errors cleared — click Start to run with the new config.': '已更新服务配置（{items}），旧报错已清除，请点击「启动」按新配置运行。',
  'Install "{pkg}" in the active Python environment or switch Python Environment in Configure.': '在当前 Python 环境中安装「{pkg}」，或在「配置」中切换到已安装该依赖的 Python 环境。',
  'Start external dependencies (such as PostgreSQL, Redis, or Docker Compose services) before starting this backend.': '请先启动所需的外部依赖服务（例如 PostgreSQL、Redis 或 docker compose 服务），再重新启动后端。',
  'Set "{name}" in your local .env file or Service Configure -> Advanced Options -> Environment Variables.': '请在本地 .env 文件或服务「配置 → 高级选项 → 环境变量」中设置「{name}」。',
  'The service process exited unexpectedly during startup.': '服务进程在启动阶段异常退出。',
  'Troubleshooting & AI Diagnosis': '常见问题与 AI 根因诊断',
  'Auto root-cause popups, local Ollama vs cloud AI, & FAQ': '全局报错根因弹窗、本地 Ollama / 云端 AI 配置与 FAQ',
  'Launch Local Services, Troubleshoot with AI, or Run CI/CD': '启动本地服务、AI 根因诊断或运行 CI/CD 流水线',
  'Open your Project Overview to manage local Development Services, capture/upload a Source Snapshot for 1-click Snapshot & Run CI, or trigger CI + AI Evaluation + Quality Gate runs. Whenever any error or service crash occurs, the unified Root Cause & Troubleshooting Guide dialog opens automatically with root cause, steps, and optional AI Root-Cause Diagnosis (local Ollama recommended for zero privacy risk).': '打开项目概览管理本地开发服务、一键采集源码快照运行 CI，或触发 CI + AI 评估 + 质量门禁。任意操作报错或服务启动失败时，系统都会自动弹出「故障根因与解决指南」弹窗，给出根因、排查步骤与可选的「AI 根因诊断」（推荐优先配置本地 Ollama，零隐私风险）。',
  'Authoritative Discovery, Re-detect & Safe Port Leases': '权威清单识别、重新识别与安全端口租约',
  'Static discovery reconciles Python/Node entrypoints and ports against Dockerfile CMD/ENTRYPOINT, docker-compose command, Vite/Next proxy configs, and launch scripts so legacy duplicate entrypoints are not falsely listed. Use More -> Re-detect anytime to Apply or Apply & Start updated configs (stale crash errors clear automatically once updated). Exclusive Port Leases prevent collisions, and the platform never kills external processes.': '静态发现引擎会自动结合 Dockerfile 的 CMD/ENTRYPOINT、docker-compose 的 command、Vite/Next 代理配置与启动脚本收敛主入口与端口，避免把同目录遗留文件误认成重复服务。通过「更多 → 重新自动识别」可一键应用或应用并启动（更新后旧报错会自动清除）；独占端口租约防止冲突，且绝不强杀外部进程。',
  'How to Configure AI Root-Cause Diagnosis (Local Ollama vs Cloud Models)': '如何配置「AI 根因诊断」（推荐本地 Ollama / 可选云端模型）',
  'Whenever an operation fails or a local service crashes, AgentOpsFlow opens the Root Cause & Troubleshooting Guide dialog with deterministic causes and steps. For complex tracebacks, click AI Root-Cause Diagnosis inside the dialog:': '当任意操作报错或本地服务崩溃时，AgentOpsFlow 会自动弹出「故障根因与解决指南」窗口给出确定性根因与排查步骤。遇到复杂堆栈时，可在弹窗内点击「AI 根因诊断」：',
  'Recommended — Local Model (Ollama / vLLM / LM Studio)': '推荐 — 本地模型（Ollama / vLLM / LM Studio）',
  'Install Ollama locally (e.g. ollama pull qwen2.5-coder:7b), then add a profile in Settings -> Models with endpoint http://127.0.0.1:11434/v1 and Local Model enabled. All logs stay 100% on your PC with zero privacy risk and work even on RESTRICTED projects.': '本机安装 Ollama（如执行 ollama pull qwen2.5-coder:7b），在「设置 → AI 模型」新增配置，端点填 http://127.0.0.1:11434/v1 并开启「本地模型」。日志与配置 100% 不出本机、零隐私泄露风险，且在受限项目（RESTRICTED）下同样可用。',
  'Optional — Cloud Model (OpenAI / DeepSeek / Anthropic / Gemini)': '可选 — 云端模型（OpenAI / DeepSeek / Anthropic / Gemini）',
  'Add a cloud profile with an encrypted API key credential. Before sending anything outside your machine, AgentOpsFlow automatically masks secrets, strips host absolute paths to <HOST_PATH>, excludes .env files, shows the exact redacted preview, and asks for your explicit confirmation.': '新增云端模型并绑定加密 API Key 凭据。向外部发送前，平台会自动打码已知密钥与令牌、将本机绝对路径剥离为 <HOST_PATH>、严格排除 .env，并先展示完整脱敏内容经您显式确认后才发送。',
  'No Model Configured Yet': '尚未配置任何模型时',
  'Deterministic root-cause guidance still works out of the box, and the troubleshooting dialog will remind you with a 1-click button to set up a local or cloud model when you need AI diagnosis.': '确定性根因分析与分步排查指南默认开箱即用；排查弹窗中也会提示您，并提供一键跳转按钮前往配置本地或云端模型。',
  'Local Only': '仅本机',
  'LAN (0.0.0.0)': '局域网 0.0.0.0',
  'Tailscale': 'Tailscale',
  'LAN': '局域网',
  'Detected in project': '项目内已检测到',
  'No Dockerfile detected': '未检测到 Dockerfile',
  'No container manifest (Dockerfile) detected in this project. Keep Build image disabled or add a Dockerfile / custom script override.': '未在项目中检测到容器清单（Dockerfile）。建议保持「构建镜像」关闭，或先添加 Dockerfile / 自定义脚本覆盖。',
  'Run Failure Reason': '运行失败原因',
  '4. Trusted CD Agent': '4. 受信任 CD 执行代理',
  'Running & Ready for Controlled Deployments (--profile cd active)': '运行中，已就绪可执行受控部署（--profile cd 已启用）',
  'Starting Trusted CD Agent container...': '正在启动受信任 CD 代理容器...',
  'Unavailable while Docker engine is offline': 'Docker 引擎未运行时不可用',
  'Stopped (opt-in via --profile cd; required for local Compose CD deployments)': '已停止（需按需开启 --profile cd；本地 Compose 受控部署必需）',
  'Enable Trusted CD Agent (--profile cd)': '启用受信任 CD 代理（--profile cd）',
  'Starts the isolated trusted-cd-1 agent with local Docker Compose deployment access. Required for controlled CD deployments; kept off by default for CI-only workloads.': '启动具备本地 Docker Compose 受控部署权限的独立 trusted-cd-1 代理。执行受控 CD 部署时必需；纯 CI 场景默认关闭以保持最小权限。',
  'Start Trusted CD Agent': '启动受信任 CD 代理',
  'Restart Without Trusted CD Agent': '重启并关闭受信任 CD 代理',
  'CI Engine restarted without Trusted CD Agent.': 'CI 执行引擎已重启（已关闭受信任 CD 代理）。',
  UNAVAILABLE: '不可用',
  'Environment variable "{key}" cannot be both updated and marked for removal.': '环境变量「{key}」不能同时更新又标记删除，请保留其一。',
  '{count} key(s) marked for removal': '已标记删除 {count} 个键',
  Keep: '保留',
  Remove: '删除',
  'Add or Update Encrypted Environment Variables (.env)': '新增或更新加密环境变量 (.env)',
  'Entered keys are merged into existing encrypted secrets; unmentioned keys are preserved unless marked Remove above.': '此处输入的键将按 key 合并至现有加密凭据包；未提及的已有密钥会完整保留，除非上方显式标记删除。',
  'Protection Level': '环境保护级别',
  STANDARD: '标准模式 (STANDARD)',
  PROTECTED: '受保护模式 (PROTECTED)',
  'STANDARD · Allows Compose build: & tag references': '标准模式 (STANDARD) · 允许 Compose build: 与镜像标签',
  'PROTECTED · Digest-locked @sha256 images only, no build:': '受保护模式 (PROTECTED) · 仅允许 @sha256 摘要锁定镜像，禁止 build:',
  'prod / production environments always require PROTECTED mode and manual approval.': 'prod / production 环境强制启用受保护模式（PROTECTED）及人工审批。',
  'PROTECTED enforces strict supply-chain rules: all REPO_COMPOSE services must use @sha256 digest-locked images, Compose build: directives are forbidden, and skipped quality gates are blocked.': '受保护模式（PROTECTED）强制执行严格供应链校验：所有 REPO_COMPOSE 服务必须使用 @sha256 摘要锁定镜像、禁止 Compose build: 构建指令，且阻止跳过质量门禁的运行发布。',
  'STANDARD allows Compose build: directives and non-digest image tags, and can be combined independently with Manual Approval.': '标准模式（STANDARD）允许使用 Compose build: 指令和非摘要镜像标签，并可独立搭配「需要人工审批」。',
  'Cancel / Reject': '取消 / 拒绝',
  'Cancel / Reject Release': '取消 / 拒绝待审批发布',
  'Cancelling or rejecting this pending-approval release records an audited termination and removes it from active releases so the environment can be decommissioned or new releases created.': '取消或拒绝该待审批发布将写入审计记录并将其置为终止状态，立即释放活跃发布占用，以便后续下线环境或创建新发布。',
  'Cancellation / Rejection Reason (Optional)': '取消 / 拒绝原因（可选）',
  'Optional audit reason (e.g. environment config changed or superseded release)': '可选审计原因（例如：环境配置已变更或已被新版本替代）',
  'Confirm Cancel / Reject': '确认取消 / 拒绝',
  'Force Mark Exited & Release Lease': '强制标记退出并释放租约',
  'This audited action marks the UNKNOWN runtime as EXITED in AgentOpsFlow and releases its active port lease so the service, directory binding, or project can be managed or retired. It does NOT connect to the host or terminate any external OS process.': '此审计操作会在 AgentOpsFlow 中将该 UNKNOWN 运行态标记为 EXITED 并释放端口租约，从而解锁服务编辑、目录解绑、项目归档或删除。它不会连接宿主机，也不会终止任何外部系统进程。',
  'Active Port Lease': '当前端口租约',
  'Audit Reason (Optional)': '审计原因（可选）',
  'Optional reason (3-256 characters), or leave blank for default': '可选原因（3–256 个字符，留空将使用默认说明）',
  'Reason must be at least 3 characters or left blank.': '原因至少需要 3 个字符，或留空使用默认说明。',
  'I confirm the host is offline/revoked or the process is no longer managed here, and I want to force-mark this runtime exited and release its port lease.': '我确认宿主机已离线/吊销或该进程不再受平台托管，同意强制标记退出并释放端口租约。',
  // Batch 3 missing core, status, and cross-page translations
  'Host offline': '宿主机离线',
  Connected: '已连接',
  REMEDIATION: '自动修复验证',
  DECOMMISSIONING: '正在下线退役',
  DECOMMISSIONED: '已下线退役',
  VERIFIED: '已验证',
  APPLIED: '已应用',
  SUPERSEDED: '已替代',
  Published: '已发布',
  'Use This Folder / Inspect Anyway': '强制接入 / 仍要识别此目录',
  'Inspect Anyway': '仍要识别',
  'No Pipeline Blueprint configured yet': '尚未配置流水线蓝图',
  'Create and save a Pipeline Blueprint in Pipeline Designer before triggering Snapshot & Run CI, or capture a local snapshot first to detect your stack.': '请先前往「流水线设计器」创建并保存蓝图修订版，再触发「采集快照并运行 CI」；也可先采集本地快照以自动识别技术栈。',
  'Local folder snapshot capture is unavailable because no local directory is bound yet. Upload an archive above, or discover and attach your local folder.': '当前未绑定本地目录，无法直接采集本地快照。你可以直接上传归档，或先发现并绑定本地文件夹。',
  'Local folder snapshot capture is unavailable because the authorized directory was revoked. Re-authorize it in Local Hosts settings or upload an archive.': '当前绑定的授权目录已被吊销，无法采集本地快照。请在「本地宿主机」重新授权目录或改为上传归档。',
  'Local folder snapshot capture is unavailable while the bound host is offline. Start the Desktop app or local host companion (aof-hostd), or upload an archive.': '绑定的本地宿主机当前离线，无法采集本地快照。请启动桌面端或宿主机伴侣（aof-hostd），或改为上传归档。',
  'Use observed port :{port} & Restart': '改用实测端口 :{port} 并重启',
  'Service did not finish stopping within 15 seconds. Refresh to verify status before starting again.': '等待服务停止超时（15 秒），已中止重启；请刷新确认服务已停止后再启动。',
  'Editing an approved context note resets its review status to DRAFT and requires re-approval.': '编辑已批准的上下文笔记会立即将其审核状态重置为草稿（DRAFT），需重新人工批准。',
  'IO_CONTRACT Schema (JSON)': 'IO_CONTRACT 契约结构（JSON）',
  'Insert IO_CONTRACT Template': '插入 IO_CONTRACT 模板',
  'Required JSON fields: endpoint_path, question_path, answer_path (optional: fixed_fields, sources_path, abstain_signal, refusal_signal, tool_calls_path).': '必填 JSON 字段：endpoint_path、question_path、answer_path（可选：fixed_fields、sources_path、abstain_signal、refusal_signal、tool_calls_path）。',
  'IO_CONTRACT requires JSON object fields: endpoint_path (starting with /), question_path, and answer_path.': 'IO_CONTRACT 必须为 JSON 对象，且包含必填字段：endpoint_path（以 / 开头）、question_path 与 answer_path。',
  'Update Note': '更新笔记',
  'Delete Context Note': '删除上下文笔记',
  'This context note is APPROVED and may be referenced by candidate generation or oracle checks. Deleting it cannot be undone.': '该上下文笔记已处于「已批准」状态，可能被候选用例生成或权威核验引用。删除操作不可撤销。',
  'Are you sure you want to delete context note': '确认永久删除上下文笔记',
  'Runtime Snapshot (T3/T4, Optional)': '运行时快照 (T3/T4，可选)',
  'Semantic Verifier': '语义核验方式',
  'LLM Judge (requires configured Judge model)': 'LLM 裁判模型（需配置裁判模型）',
  'Human Review (no external LLM required)': '人工评审（无需外部 LLM）',
  'Published or superseded candidates are immutable.': '已发布或已替代的候选用例不可修改或驳回。',
  'Gate Human Reviews': '门禁人工复核队列',
  'No gate human reviews yet': '暂无门禁人工复核记录',
  'Due At': '截止时间',
  'Decided By': '裁决人',
  'Open Run': '查看运行',
  'Enabled policy requires at least one rule.': '启用的质量门策略至少需要一条规则。',
  'Pending Cases': '待复核用例',
  'Open Evaluation': '查看评估详情',
  'Only workspace admins can adjudicate pending gate human reviews.': '仅工作区管理员可裁决待处理的门禁人工复核。',
  'Only workspace admins can approve gate waivers.': '仅工作区管理员可批准质量门豁免。',
  'Waivers are only available for GATE_BLOCKED non-remediation runs without a rejected or timed-out human review.': '仅在非修复验证的 GATE_BLOCKED 运行且人工复核未被驳回或超时时允许豁免。',
  'Supported TEST metrics: passed, failed, skipped, errors, duration_ms.': '支持的 TEST 指标：passed、failed、skipped、errors、duration_ms。',
  'No valid evaluation or test report was produced for this run. Check pipeline stages or Quality Gate settings.': '本次运行未产出有效的评估或测试报告，请检查流水线阶段或质量门配置。',
  'The evaluator failed or the configured model was unavailable. Inspect the evaluation detail or model settings.': '评估器执行失败或配置的模型不可用，请检查评估详情或模型配置。',
  'A gate rule references a metric that could not be computed from the report. Verify rule metrics in Quality Gates.': '质量门规则引用了报告中无法计算的指标，请在质量门策略中核对规则指标。',
  'The bound evaluation dataset version contains no cases. Add or publish test cases in Datasets.': '绑定的评估数据集版本为空，请前往数据集页面添加或发布测试用例。',
  'Mandatory human review was rejected or timed out and cannot be waived. Fix issues and start a new Pipeline Run.': '强制人工复核已被驳回或已超时，无法通过豁免绕过，请修复问题后发起新的流水线运行。',
  'Dataset egress policy blocked an external LLM call. Use a local model profile or adjust dataset egress settings.': '数据集外发策略已阻止外部大模型调用，请改用本地模型配置或调整数据集外发策略。',
  'Open Pipeline Designer': '前往流水线设计器',
  'Open Model Settings': '前往模型设置',
  'Open Datasets': '前往数据集',
  'Open Evaluation Detail': '查看评估详情',
  'Quality Metrics (0–1)': '质量指标（0–1 归一化）',
  'Resource & Latency Metrics': '资源与延迟指标',
  'Base Evaluation': '基准评估详情',
  'Target Evaluation': '目标评估详情',
  'Pin Target as Baseline': '将目标设为新基线',
  'Target pinned as new baseline.': '已将目标评估设为新的项目基线。',
  'Prompt Tokens': '输入 Token 数',
  'Completion Tokens': '输出 Token 数',
  'All review statuses': '所有审核状态',
  'Review Status': '审核状态',
  'Case Input': '用例输入',
  'Expected Output': '预期输出',
  'Actual Output': '实际输出',
  'Trust Level': '可信等级',
  Integrity: '完整性',
  UNVERIFIED: '未验证',
  SELF_REPORTED: '自报结果',
  OBSERVED: '平台观测',
  ATTESTED: '签名受证',
  MANUAL_IMPORT: '手动导入',
  REPOSITORY_RUNNER: '仓库执行器',
  PLATFORM_RUNNER: '平台受证执行器',
  CACHE: '安全缓存',
  LEGACY: '历史模式',
  'Review in Datasets': '前往数据集审核',
  'Output truncated for display.': '输出内容较长，已按上限截断展示。',
  'Edit Knowledge Source': '编辑知识源',
  Disable: '禁用',
  Enable: '启用',
  DISABLED: '已禁用',
  'Delete Knowledge Source': '删除知识源',
  'Are you sure you want to delete this knowledge source? Sources with captured snapshots cannot be deleted and should be disabled instead.': '确认删除该知识源？已有快照的知识源无法删除，建议改为禁用。',
  'Confirm Delete': '确认删除',
  'Disabled sources cannot capture new snapshots.': '已禁用的知识源无法采集新快照。',
  'Test Model Connection': '测试模型连接',
  'Connection OK': '连接成功',
  'Connection Failed': '连接失败',
  Latency: '延迟',
  'HTTP Status': 'HTTP 状态',
  'Resolved Endpoint': '实际探测端点',
  'State Topology': '数据状态拓扑',
  STATELESS: '无状态服务',
  EMBEDDED_STATE: '嵌入式本地状态',
  EXTERNAL_STATE: '外部数据库/存储',
  HYBRID_STATE: '混合状态（本地+外部）',
  Embedded: '嵌入式',
  External: '外部引擎',
  'Migration Tool': '迁移工具',
  'Cross-Engine Upgrade': '跨引擎升级提示',
  'Heavy Local Assets Detected': '检测到大型只读本地资产',
  'Bootstrap Locked': '数据导入锁定中',
  'Data Bootstrap': '数据导入',
  'Pre-Deploy Schema Migration (Fail-Closed)': '部署前 Schema 迁移（失败即中止）',
  'Why single argv command?': '为何禁用 && 拼接？',
  'Multi-Step Migration Best Practice': '多步迁移最佳实践',
  'For security, pre-deploy migrations execute directly as an argv list (shell=False) without sh -c, &&, ;, or |. If you have multi-step migration logic, encapsulate it in a versioned repository script (e.g. scripts/migrate.py) and run "python scripts/migrate.py" — safer, reviewable, and auditable.': '出于安全考虑，部署前迁移命令以 argv 数组（shell=False）直接执行，禁用 sh -c、&&、; 或 | 拼接。若确实有多步迁移逻辑，请封装进项目仓库里的 scripts/migrate.py 后执行 "python scripts/migrate.py"——更安全、可审查且可审计。',
  'Chained shell syntax (&&, ;, |, $()) is blocked for security. Encapsulate multi-step migration logic into a versioned repository script (e.g. python scripts/migrate.py) and invoke it directly.': '出于安全原因，禁止在迁移命令中使用 &&、;、|、$() 拼接。若有多步迁移逻辑，请封装进项目仓库里的 scripts/migrate.py 再直接执行（如 python scripts/migrate.py）。',
  'Shell launchers (sh / bash / cmd / powershell) are forbidden. Call your migration tool directly (e.g. alembic upgrade head) or put multi-step logic into scripts/migrate.py in your repository.': '禁止通过 sh / bash / cmd / powershell 启动迁移命令。请直接调用迁移工具（如 alembic upgrade head），或将多步逻辑封装进仓库中的 scripts/migrate.py 后执行。',
  'Migration Service': '执行迁移的服务名',
  'Migration Command (argv, shell=False)': '迁移命令（argv 参数列表，shell=False）',
  'Pre-deploy migration command is required when enabled.': '启用部署前迁移时必须填写迁移命令。',
  'Take atomic backup before running migration': '执行迁移前先做原子备份',
  'Backup Target Type': '备份目标类型',
  'SQLite File (WAL-safe backup)': 'SQLite 文件（WAL 安全在线备份）',
  'Volume Directory (.tar.gz)': '持久化目录（.tar.gz 压缩备份）',
  'MySQL Dump (service)': 'MySQL 逻辑导出（服务名）',
  'PostgreSQL Dump (service)': 'PostgreSQL 逻辑导出（服务名）',
  'Database Service Name': '数据库服务名',
  'Container Target Path': '容器内目标路径',
  'Confirm Schema Compatibility Before Rollback': '回滚前确认数据库 Schema 兼容性',
  'The target release has a different schema migration digest than the current release. Persistent volumes are preserved and downgrade migrations are NEVER executed automatically. Confirm that the older application code is compatible with the current database schema.': '目标回滚版本与当前版本的数据库迁移指纹不同。回滚会保留持久化数据卷且绝不会自动执行 downgrade 降级脚本，请先确认旧版应用代码兼容当前数据库结构。',
  'I confirm forward schema compatibility and want to roll back code while preserving persistent data.': '我已确认旧版代码兼容当前数据库 Schema，仅回滚代码并保留持久化数据。',
  'Proceed with Rollback': '确认继续回滚',
  'One-Time Data Bootstrap': '一次性数据初始化 / 种子导入',
  'Decoupled from Source Snapshot & untrusted CI. SQLite files are packaged via WAL-safe sqlite3.backup(); default IF_EMPTY refuses overwriting non-empty targets.': '与源码快照及非受信 CI 彻底隔离。SQLite 通过 WAL 安全的 sqlite3.backup() 打包；默认 IF_EMPTY 模式下发现目标非空会自动拒绝覆写。',
  'Source Kind': '数据来源方式',
  'Local Project Path (via aof-hostd)': '本地项目路径（经 aof-hostd 安全打包）',
  'Direct File Upload (<= 128 MiB)': '直接上传文件（≤ 128 MiB）',
  'Payload Kind': '数据类型',
  'SQLite Database (WAL-safe)': 'SQLite 数据库（WAL 安全）',
  'Directory Archive (.tar.gz / Vector / JSON)': '目录归档（.tar.gz / 向量库 / JSON）',
  'SQL Dump (.sql / .sql.gz)': 'SQL 导出文件（.sql / .sql.gz）',
  'Target Service': '目标服务',
  'Target Container Path': '目标容器内路径',
  'Source Relative Path (Inside Local Project)': '本地项目内相对路径',
  'Seed Data File': '种子数据文件',
  'Conflict Guard Mode': '覆盖保护模式',
  'IF_EMPTY · Safe default (abort if target already has data)': 'IF_EMPTY · 安全默认（目标非空时自动中止）',
  'BACKUP_AND_REPLACE · Admin-only (atomic backup before replace)': 'BACKUP_AND_REPLACE · 仅管理员（先原子备份再替换）',
  'BACKUP_AND_REPLACE is restricted to human workspace admins. An atomic backup is verified before replacing existing target data.': 'BACKUP_AND_REPLACE 仅限人工登录的工作区管理员执行，替换前会强制完成并校验原子备份。',
  'Confirm Environment Name': '输入环境名称确认',
  'Audit Reason': '审计原因',
  'Explain why existing data is being replaced': '请说明为何需要覆盖现有环境数据',
  'Start Data Bootstrap': '开始数据导入',
  'Recent Data Bootstrap Jobs': '最近数据导入任务',
  'Abort & Release Lock': '中止并释放环境锁',
  'Please select a seed data file to upload.': '请先选择要上传的种子数据文件。',
  // v1.9.4 First-Deploy Dependencies & Per-Environment Compose Options
  'Customized First-Deploy Compose manifest (compose_guard compliant)': '已按所选依赖生成的首次部署 Compose 清单（符合 compose_guard 安全规范）',
  'Environment variable template (never commit real secrets; fill values in Deployments env_bundle)': '环境变量模板示例（切勿提交真实密钥；请在「部署」环境的加密 env_bundle 中填写）',
  'First-Deploy Dependencies & Versions': '首次部署依赖组件与版本定制',
  'Select infrastructure dependencies for your first deployment, choose Compose container vs external cloud URL, and customize image version tags or @sha256 digests.': '勾选首次部署所需的基础设施依赖，按组件选择「Compose 容器自建」或「外部云服务 URL」，并可自由指定镜像版本标签或 @sha256 摘要。',
  'Generate Custom Compose & .env Template': '生成定制 Compose 与 .env 模板',
  'PROTECTED mode requires digest-locked @sha256:<64-hex> image references on every Compose dependency.': '受保护模式（PROTECTED）要求每个 Compose 依赖服务均使用 @sha256:<64位十六进制> 摘要锁定镜像。',
  'Detected in {source}': '已在 {source} 中检测到',
  'Run in Compose (Auto-create volume & healthcheck)': 'Compose 容器运行（自动挂载持久化卷与健康检查）',
  'Use External / Cloud Service (env_bundle URL only)': '使用外部 / 云服务（仅通过 env_bundle 注入连接 URL）',
  'Version / Image': '版本 / 镜像引用',
  Presets: '常用版本预设',
  'Required env_bundle secret keys in Deployments': '需在「部署」环境加密 env_bundle 中配置的敏感变量键',
  'PROTECTED environment requires @sha256:<64-hex> digest on every image override. Missing digest on: {services}': '受保护环境（PROTECTED）要求所有镜像版本覆盖均包含 @sha256:<64位十六进制> 摘要；以下服务缺少合法摘要：{services}',
  '{count} service(s)': '{count} 个服务',
  Profiles: 'Profiles',
  'Reload Services': '重新读取服务',
  'Compose Services & Dependency Versions': 'Compose 部署服务勾选与依赖版本覆盖',
  'All default services enabled': '已启用全部默认服务',
  '{count} service(s) selected': '已指定 {count} 个服务',
  'Uncheck local infra containers (e.g. postgres) when using external cloud services, enable optional Compose profiles, or override image version tags per environment without editing repository files.': '改用外部云数据库/中间件时可取消勾选本地基础设施容器（如 postgres），按环境启用可选 Compose Profile，或直接覆盖服务镜像版本标签（无需修改仓库代码）。',
  'PROTECTED environment: any custom image override must include an immutable @sha256:<64-hex> digest (e.g. redis:7.4-alpine@sha256:...).': '受保护环境（PROTECTED）提示：任何自定义镜像覆盖均须附带不可变 @sha256:<64位十六进制> 摘要（例如 redis:7.4-alpine@sha256:...）。',
  Infra: '基础设施',
  App: '应用服务',
  Entry: '主入口',
  'Override image@sha256:...': '覆盖镜像引用 image@sha256:...',
  'Override image / version tag (optional)': '覆盖镜像 / 版本标签（可选）',
  'No services parsed from Compose manifest yet. You can still add profiles or service image overrides below.': '暂未从 Compose 文件解析到服务列表；你仍可在下方手动添加 Profile 或指定服务镜像覆盖。',
  'Add service name (optional)': '输入服务名（可选）',
  'Add Service Row': '添加服务覆盖项',
  'Compose Profiles': 'Compose Profiles',
  'Custom profile (e.g. full)': '自定义 Profile（如 full）',
  'Add Profile': '添加 Profile',
  'Customize first-deploy dependencies & versions via Starter Compose Customizer in Onboarding Readiness, or configure per-environment service subsets, Compose profiles, and image version overrides in Deployments.': '可在「首次 CI/CD 接入体检」中按需定制首次部署数据库/中间件与版本模板，或在「部署」中按环境勾选启用的服务、开启 Compose Profile 及覆盖依赖镜像版本。',
  'How to customize database/middleware dependencies, versions, or use external cloud RDS in Compose CD': '如何在 Compose 部署中定制数据库/中间件版本，或按环境切换外部云数据库（RDS）？',
  'You can tailor infrastructure dependencies and image tags both before creating a docker-compose.yml and per deployment environment without rewriting repository manifests:': '无论项目尚未编写 docker-compose.yml，还是需要让不同部署环境使用不同依赖版本或外部云服务，都无需反复改写仓库配置：',
  'New Projects — Starter Compose Customizer': '新项目接入 — 首次部署依赖与版本定制器',
  'In Project Overview -> CI/CD Onboarding Readiness (Compose CD stage), expand First-Deploy Dependencies & Versions to toggle auto-detected or catalog services (PostgreSQL, MySQL, MariaDB, Redis, MongoDB, MinIO, Qdrant, RabbitMQ), switch each between Run in Compose (persistent volume + healthcheck) and External / Cloud Service (env_bundle URL only), pick an image tag or @sha256 digest, and generate a compose_guard-compliant docker-compose.yml & .env.example.': '在「项目概览 → 首次 CI/CD 接入体检」（选择 Compose 部署阶段）中展开「首次部署依赖组件与版本定制」，即可自由开关自动识别或目录内置的组件（PostgreSQL、MySQL、MariaDB、Redis、MongoDB、MinIO、Qdrant、RabbitMQ），为每个组件选择「Compose 容器运行（自动挂载持久化卷与健康检查）」或「使用外部 / 云服务（仅 env_bundle 注入 URL）」，挑选预设版本或输入任意镜像标签 / @sha256 摘要，一键生成符合 compose_guard 规范的 docker-compose.yml 与 .env.example。',
  'Per-Environment Overrides in Deployments': '多环境差异化 — 按环境勾选服务与覆盖镜像版本',
  'In Deployments -> New / Edit Environment (REPO_COMPOSE), uncheck local infra containers (such as postgres when pointing production at cloud RDS while keeping entry_service locked), enable Compose profiles, and set Custom Image / Version Overrides (PROTECTED environments enforce @sha256 digests).': '在「部署 → 新建 / 编辑环境（仓库多容器 Compose）」中，可取消勾选不需要在当前环境启动的本地基础设施容器（例如生产环境改连云 RDS 时取消勾选本地 postgres，主入口 entry_service 保持锁定必选），勾选启用 Compose Profile，并为任意服务设置镜像版本覆盖（受保护 PROTECTED 环境强制校验 @sha256 摘要）。',
  // v1.9.4 Local Dev Workspace Docker Dependency Recognition & Auto-Start
  'Docker Dependencies': 'Docker 依赖容器',
  'Docker Ready': 'Docker 已就绪',
  'Docker Stopped': 'Docker 未启动',
  'Docker Not Installed': '未安装 Docker',
  'External Ready': '外部已就绪',
  'Port Conflict': '端口冲突',
  'Not Running': '未启动',
  'No Host Port': '未映射宿主机端口',
  'Start Dependencies': '启动依赖',
  'Stop Dependencies': '停止依赖',
  'Auto-start with app': '随应用自动拉起',
  'Customize Dependencies': '自定义依赖',
  'Stop All (incl. Dependencies)': '全部停止（含依赖容器）',
  'No Compose manifest found in project directory. Active local services are auto-detected; use Onboarding Readiness to generate a starter docker-compose.yml without altering existing files.': '项目目录中未检测到 Compose 文件（已自动探测本机端口就绪状态；如需容器化拉起，可前往「接入体检」生成 Compose 模板，平台不会擅自改动项目文件）。',
  'Generate Starter Compose': '前往生成 Compose 模板',
  'Customize Local Docker Dependencies': '自定义本地开发 Docker 依赖容器',
  'Select which Compose services should be managed as local dev dependencies. App/build/gateway services are excluded by default so they never steal your local debug ports; your choice is saved per project.': '勾选需要作为本地开发依赖拉起的 Compose 服务。应用构建容器、反向代理网关与一次性迁移任务已默认排除（防止抢占本地调试端口），勾选结果会按项目持久记住。',
  'Reset to Smart Defaults': '恢复智能默认勾选',
  // Evaluation Tier 1 & Tier 2 (Binary Rubrics, Multi-Turn, Trajectory)
  'BinaryRubricPassRate': '证据锚定二值 Rubric 通过率',
  'TrajectoryEfficiency': '轨迹步数与防死循环效率',
  'ToolRecoveryRate': '工具异常自愈率',
  'Binary Rubric Checklist': '证据锚定二值 Rubric 清单',
  'Evidence Anchor': '证据锚点',
  'Agent Trajectory': 'Agent 调用轨迹诊断',
  'Steps / Budget': '执行步数 / 上限',
  'Identical Retries': '重复死循环次数',
  'Recovered Tool Errors': '工具报错自愈数',
  'Multi-Turn Transcript': '多轮对话记录',
  Turn: '轮次',
  User: '用户',
  Assistant: '助手',
  Error: '错误',
  Tokens: 'Token（输入/输出）',
  'SUT Protocol': '被测服务协议',
  'Auto (JSON / SSE)': '自动识别（JSON / SSE）',
  'JSON (application/json)': '标准 JSON（application/json）',
  'SSE Stream (text/event-stream)': '原生 SSE 流式（text/event-stream）',
  'SSE Protocol Mapping (Optional)': 'SSE 事件与字段映射（可选）',
  'Delta Text Path': '流式文本路径（text_path）',
  'Final Output Path': '最终回答路径（final_output_path）',
  'Contexts Path': '检索上下文路径（contexts_path）',
  'Context Text Field': '上下文文本字段（context_text_field）',
  'Tools Path': '工具调用路径（tools_path）',
  'Session ID Field': '会话 ID 字段名（session_id_field）',
  'Delta Events': '增量事件名（逗号分隔）',
  'Done Events': '结束事件名（逗号分隔）',
  'Save Selection': '保存依赖勾选',
  'Dev Tool': '开发辅助工具',
  'Gateway Proxy': '网关代理（默认排除）',
  'One-Shot Job': '一次性任务（默认排除）',
  'Custom Service': '自定义服务',
  'Matched infrastructure image': '命中标准中间件镜像',
  'Matched canonical port & data volume': '命中标准端口与数据卷特征',
  'Declared in app depends_on': '应用服务 depends_on 下游依赖',
  'Matched middleware service alias': '命中中间件服务别名',
  'Explicit aof.dev.role label': '显式 aof.dev.role 标签指定',
  'Dev admin UI (opt-in)': '开发管理面板（可按需勾选）',
  'Has build directive (local app code)': '含 build 构建指令（本地应用代码）',
  'Conflicts with local service port': '与本地调试服务端口重叠',
  'Reverse-proxy gateway': '应用前端反向代理网关',
  'One-shot migration / init job': '一次性迁移或初始化任务',
  'Unclassified custom image (opt-in)': '未分类自定义镜像（可按需勾选）',
  'No host port published in Compose — host-native apps on 127.0.0.1 cannot reach this container directly.': 'Compose 中未配置宿主机端口映射（ports），宿主机原生进程无法通过 127.0.0.1 直连该容器。',
  'Started dependencies: {items}.': '已拉起依赖容器：{items}。',
  'All selected dependencies are already ready ({items}).': '所选依赖均已就绪（{items}）。',
  'Stopped dependency containers: {items}.': '已停止依赖容器：{items}。',
  '4-layer Compose dependency recognition automatically identifies 50+ middleware engines (databases, caches, vector stores, queues, object storage, local LLMs, OTLP) while excluding app/gateway containers and skipping ports already satisfied by external containers or native host services.': '4 层 Compose 依赖识别引擎可自动识别 50+ 类数据库、缓存、向量库、消息队列、对象存储与本地模型容器，精准排除应用构建与网关容器，并在本机已有外部同类实例监听端口时自动标绿跳过，支持随应用 Start 自动预拉起与按项目自定义勾选记忆。',
})

const english: Record<string, string> = {
  Subject: 'Username', artifact_storage: 'Artifact storage',
  deepseek: 'DeepSeek', openai: 'OpenAI', qwen: 'Alibaba Qwen (DashScope)', zhipu: 'Zhipu GLM',
  moonshot: 'Moonshot Kimi', doubao: 'Volcengine Doubao (Ark)', siliconflow: 'SiliconFlow',
  anthropic: 'Anthropic Claude', gemini: 'Google Gemini', ollama: 'Local Ollama / vLLM', custom: 'Custom Gateway',
  openai_compatible: 'OpenAI Compatible', anthropic_messages: 'Anthropic Messages', gemini_generate_content: 'Gemini GenerateContent',
  ABSOLUTE: 'Absolute Delta', RELATIVE: 'Relative Ratio (e.g. -0.05 = -5%)',
  HELPFUL: 'Helpful', UNHELPFUL: 'Unhelpful',
  git: 'Git', jenkins: 'Jenkins', model: 'Model', llm: 'LLM', langfuse: 'Langfuse Keys',
  blackbox_e2e: 'Black-Box HTTP E2E',
  redteam_prompt_injection: 'Red-Team · Prompt Injection',
  redteam_pii: 'Red-Team · PII Leakage',
  redteam_jailbreak: 'Red-Team · Jailbreak',
  github: 'GitHub', gitee: 'Gitee', gitlab: 'GitLab (Self-Hosted / Cloud)', gitea: 'Gitea / Forgejo',
  generic_git: 'Generic Git (HTTPS / SSH)', local: 'Local Git', git_ssh: 'Git SSH Private Key',
  HOSTD_LOCAL: 'Local Host Capture (aof-hostd)', ARCHIVE_UPLOAD: 'Archive Upload',
  SCANNED: 'Repository Scanned', SNAPSHOT_SCANNED: 'Snapshot Scanned',
  UNREACHABLE: 'Repository Unreachable', AUTH_REQUIRED: 'Authentication Required',
  HOST_NOT_ALLOWED: 'Host is not allowlisted in Git & Network settings or blocked by SSRF denylist',
  SECRET_FILE_DETECTED: 'Sensitive file(s) detected in archive (.env, *.pem, *.key, id_rsa). Remove them and store runtime secrets in encrypted env_bundle credentials.',
  SNAPSHOT_CAPTURE_FAILED: 'Local source snapshot capture failed; verify host is online and authorized directory is accessible.',
  SNAPSHOT_CAPTURE_TIMEOUT: 'Local source snapshot capture timed out; check host status and retry.',
  SNAPSHOT_NOT_FOUND: 'Source snapshot not found.',
  SNAPSHOT_REQUIRED: 'Capture or upload a Source Snapshot first.',
  SOURCE_SNAPSHOT_REQUIRED: 'Capture or upload a Source Snapshot first.',
  SNAPSHOT_ARCHIVE_UNAVAILABLE: 'This source snapshot archive is unavailable or has been purged. Capture or upload a fresh snapshot.',
  LOCAL_BINDING_REQUIRED: 'No online local directory binding found for this project. Bind a local folder first or upload an archive.',
  ALREADY_GIT_BOUND: 'This project is already bound to a Git repository.',
  DESKTOP_UPLOAD_TOO_LARGE: 'Archive exceeds Desktop direct upload limit (11 MiB). Use 1-click Capture Local Snapshot (aof-hostd 4 MiB chunked upload, up to 50 MiB).',
  checkout: 'Checkout', dependency_setup: 'Dependency setup', lint: 'Lint', unit_tests: 'Unit tests',
  integration_tests: 'Integration tests', eval: 'Eval', gate: 'Quality gate', build_image: 'Build image',
  deploy_test: 'Deploy to test', smoke: 'Smoke tests', manual_approval: 'Manual approval', deploy: 'Deploy',
  health_check: 'Health check', rollback: 'Rollback', sql: 'Database', database: 'Database', artifacts: 'Artifact storage',
  GIT_PAT: 'Git PAT', JENKINS_API_TOKEN: 'Jenkins API token', MODEL_API_KEY: 'Model API key',
  ssh: 'SSH Private Key', webhook: 'Webhook Secret', env_bundle: 'Encrypted Env Bundle',
  compose_files: 'Compose files', compose_services: 'Compose services', detected_port: 'Detected port',
  MANAGED_IMAGE: 'Managed Single Image', REPO_COMPOSE: 'Repository Multi-Container Compose',
  LOCAL_COMPOSE: 'Local Docker Host', REMOTE_SSH_COMPOSE: 'Remote Linux SSH',
  NATIVE_TEMPLATE: 'Experimental Template Scaffold (offline, non-universal)',
  NATIVE_LLM: 'LLM-Assisted Generation (subject to egress policy)',
  'Advanced Generation Parameters': 'Advanced Generation Parameters',
  'Hide Advanced Generation Parameters': 'Hide Advanced Generation Parameters',
  'Max Tokens': 'Max Tokens',
  'Timeout (seconds)': 'Timeout (seconds)',
  'Reset Defaults': 'Reset Defaults',
  'Applies only to Test Agent NATIVE_LLM generation (defaults: 4 candidates, 8192 tokens, 120s). Diagnostics, remediation, and Judge defaults remain unaffected.': 'Applies only to Test Agent NATIVE_LLM generation (defaults: 4 candidates, 8192 tokens, 120s). Diagnostics, remediation, and Judge defaults remain unaffected.',
  UNSAFE_ROOT: 'Cannot authorize a drive root (e.g. C:\\, D:\\) or network share; choose a specific subfolder.',
  UNSAFE_PATH: 'The selected folder or an ancestor is a symlink/reparse point (such as OneDrive); choose a regular local folder.',
  HOSTD_LOCKED: 'The built-in Desktop host is busy; please try again in a moment.',
  PROCESS_EXITED_NONZERO: 'Process exited unexpectedly. Click View Logs to inspect missing packages, Python environment, or external dependencies.',
  ROOT_KEY_CONFLICT: 'That authorized root key already exists; retry or choose another key.',
  INVALID_ROOT_KEY: 'Root key must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens.',
  DEGRADED: 'Health Check Failing',
  UNHEALTHY: 'Health Check Failed',
  'More': 'More',
  'Re-detect': 'Re-detect',
  'Re-detect Services': 'Re-detect Services',
  'Re-detect this service': 'Auto-detect & Fill',
  'Apply Detected Config': 'Apply Detected Config',
  'Confirm & Start': 'Confirm & Start',
  'Adjust Config': 'Adjust Config',
  'Network Access (--host)': 'Network Access (--host)',
  'Local Only (127.0.0.1)': 'Local Only (127.0.0.1)',
  'Tailscale Only': 'Tailscale Only',
  'LAN & Mobile (0.0.0.0)': 'LAN & Mobile (0.0.0.0)',
  'Custom IP Address': 'Custom IP Address',
  'Tailscale IP': 'Tailscale IP',
  'Listen IP Address': 'Listen IP Address',
  'Listening on 0.0.0.0 allows other devices on your LAN or Tailscale network to reach this dev service. Make sure your app has appropriate access control.': 'Listening on 0.0.0.0 allows other devices on your LAN or Tailscale network to reach this dev service. Make sure your app has appropriate access control.',
  'No Tailscale IP detected automatically; enter your Tailscale 100.x IP below.': 'No Tailscale IP detected automatically; enter your Tailscale 100.x IP below.',
  'Hot Reload (--reload)': 'Hot Reload (--reload)',
  'Auto-reload on Python code changes (uvicorn --reload)': 'Auto-reload on Python code changes (uvicorn --reload)',
  'Custom Launch Command & Advanced Options': 'Custom Launch Command & Advanced Options',
  'Hide Custom Launch & Advanced Options': 'Hide Custom Launch & Advanced Options',
  'Launch Preview': 'Launch Preview',
  'Extra CLI Arguments': 'Extra CLI Arguments (Optional)',
  'e.g. --config configs/app.yaml --log-level debug': 'e.g. --config configs/app.yaml --log-level debug',
  'Dev Environment Variables (KEY=VALUE per line)': 'Dev Environment Variables (KEY=VALUE per line, Optional)',
  'For non-secret dev flags only (e.g. LOG_LEVEL=debug). Do not store API keys or passwords here.': 'For non-secret dev flags only (e.g. LOG_LEVEL=debug). Do not store API keys or passwords here.',
  'Invalid bind IP address. Enter a valid IPv4 or IPv6 address (e.g. 100.64.0.10 or 0.0.0.0).': 'Invalid bind IP address. Enter a valid IPv4 or IPv6 address (e.g. 100.64.0.10 or 0.0.0.0).',
  'Invalid environment variable line: {line}. Use KEY=VALUE format.': 'Invalid environment variable line: {line}. Use KEY=VALUE format.',
  'Auto-detected {count} service(s) using the latest static analyzer (zero code execution). Review and apply below.': 'Auto-detected {count} service(s) using the latest static analyzer (zero code execution). Review and apply below.',
  'No runnable services were detected in this directory.': 'No runnable services were detected in this directory.',
  'Update Existing': 'Update Existing',
  'Add New': 'Add New',
  'Stop service before applying': 'Stop service before applying',
  'Matched {matched}/{total} deps': 'Matched {matched}/{total} deps',
  'Quick Fix Suggestion': 'Quick Fix Suggestion',
  'Last run exited with missing Python package "{pkg}". Project virtualenv "{venv}" is available locally.': 'Last run exited with missing Python package "{pkg}". Project virtualenv "{venv}" is available locally.',
  'Switch to Project .venv & Restart': 'Switch to Project .venv & Restart',
  'Port appears to be already in use.': 'Port appears to be already in use.',
  'Local Only': 'Local Only',
  'LAN (0.0.0.0)': 'LAN (0.0.0.0)',
  'Tailscale': 'Tailscale',
  'LAN': 'LAN',
  'Detected in project': 'Detected in project',
  UNAVAILABLE: 'Unavailable',
  STANDARD: 'STANDARD',
  PROTECTED: 'PROTECTED',
  'BinaryRubricPassRate': 'Binary Rubric Pass Rate',
  'TrajectoryEfficiency': 'Trajectory Efficiency',
  'ToolRecoveryRate': 'Tool Recovery Rate',
  'Binary Rubric Checklist': 'Binary Rubric Checklist',
  'Evidence Anchor': 'Evidence Anchor',
  'Agent Trajectory': 'Agent Trajectory',
  'Steps / Budget': 'Steps / Budget',
  'Identical Retries': 'Identical Retries',
  'Recovered Tool Errors': 'Recovered Tool Errors',
  'Multi-Turn Transcript': 'Multi-Turn Transcript',
  Turn: 'Turn',
  User: 'User',
  Assistant: 'Assistant',
  Error: 'Error',
  Tokens: 'Tokens (Prompt/Completion)',
  'SUT Protocol': 'SUT Protocol',
  'Auto (JSON / SSE)': 'Auto (JSON / SSE)',
  'JSON (application/json)': 'JSON (application/json)',
  'SSE Stream (text/event-stream)': 'SSE Stream (text/event-stream)',
  'SSE Protocol Mapping (Optional)': 'SSE Protocol Mapping (Optional)',
  'Delta Text Path': 'Delta Text Path',
  'Final Output Path': 'Final Output Path',
  'Contexts Path': 'Contexts Path',
  'Context Text Field': 'Context Text Field',
  'Tools Path': 'Tools Path',
  'Session ID Field': 'Session ID Field',
  'Delta Events': 'Delta Events',
  'Done Events': 'Done Events',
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
  void desktopSetTrayLocale(locale.value)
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
