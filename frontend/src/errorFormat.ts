import type { ApiError } from './api'
import { resolveErrorGuidance, type ErrorQuickAction } from './errorGuidance'
import { locale, t } from './i18n'

export interface FormattedError {
  title: string
  detail?: string
  code?: string
  correlationId?: string
  cause: string
  steps: string[]
  quickAction?: ErrorQuickAction
}

interface BilingualText {
  zh: string
  en: string
}

const ERROR_CATALOG: Record<string, BilingualText> = {
  // Generic & HTTP transport
  NETWORK_ERROR: {
    zh: '网络连接失败，无法连接到后端服务，请检查服务是否正常运行。',
    en: 'Network request failed. Check that the backend service is running.',
  },
  CLIENT_ERROR: {
    zh: '客户端操作异常，请刷新页面后重试。',
    en: 'Client operation failed. Refresh and try again.',
  },
  HTTP_ERROR: {
    zh: '请求被服务端拒绝，请检查输入或稍后重试。',
    en: 'The request was rejected by the server.',
  },
  ERROR: {
    zh: '操作失败，请稍后重试。',
    en: 'Operation failed. Please try again.',
  },
  HTTP_400: {
    zh: '请求参数或请求头格式不正确。',
    en: 'Invalid request parameters or headers.',
  },
  HTTP_401: {
    zh: '登录状态无效或已过期，请重新登录。',
    en: 'Authentication is invalid or expired. Please sign in again.',
  },
  HTTP_403: {
    zh: '权限不足，当前账号无法执行此操作。',
    en: 'You do not have permission to perform this action.',
  },
  HTTP_404: {
    zh: '请求的资源不存在或已被删除。',
    en: 'The requested resource was not found.',
  },
  HTTP_409: {
    zh: '操作冲突，当前资源状态不允许该操作或存在重复记录。',
    en: 'Conflict with existing resource or current state.',
  },
  HTTP_413: {
    zh: '提交的内容体积超过大小限制。',
    en: 'The uploaded payload exceeds the size limit.',
  },
  HTTP_422: {
    zh: '提交的配置或参数未通过校验，请检查后重试。',
    en: 'The submitted parameters failed validation.',
  },
  HTTP_429: {
    zh: '请求过于频繁，请稍候片刻再试。',
    en: 'Too many requests. Please wait a moment and try again.',
  },
  HTTP_500: {
    zh: '服务端发生内部错误，请查看日志或稍后重试。',
    en: 'Internal server error. Check logs or try again later.',
  },
  HTTP_502: {
    zh: '上游服务响应异常，请稍后重试。',
    en: 'Bad gateway response from upstream service.',
  },
  HTTP_503: {
    zh: '依赖服务暂时不可用，请稍后重试。',
    en: 'A required service is temporarily unavailable.',
  },
  HTTP_504: {
    zh: '服务响应超时，请稍后重试。',
    en: 'The request timed out. Please try again.',
  },

  // Common control-plane errors
  UNAUTHENTICATED: {
    zh: '认证失败，请检查账号密码或重新登录。',
    en: 'Authentication failed. Check your credentials or sign in again.',
  },
  FORBIDDEN: {
    zh: '权限不足，当前账号无法执行此操作。',
    en: 'Insufficient permission to perform this action.',
  },
  NOT_FOUND: {
    zh: '未找到对应的资源，可能已被删除。',
    en: 'The requested resource was not found.',
  },
  INVALID_HEADER: {
    zh: '缺少必要的请求头或请求头格式无效。',
    en: 'Required request header is missing or invalid.',
  },
  VALIDATION_ERROR: {
    zh: '提交的参数未通过校验，请检查输入项。',
    en: 'Validation failed. Check the highlighted fields.',
  },
  CONFLICT: {
    zh: '操作冲突，可能已存在同名记录或状态已变化。',
    en: 'Conflict with an existing record or current resource state.',
  },
  STALE_VERSION: {
    zh: '数据已被其他操作更新，请刷新页面后重新提交。',
    en: 'This resource was modified concurrently. Refresh and try again.',
  },
  TOO_LARGE: {
    zh: '上传或提交的内容超过允许的大小限制。',
    en: 'The payload or archive exceeds the maximum size limit.',
  },
  PAYLOAD_TOO_LARGE: {
    zh: '请求或上传的内容超出大小限制。',
    en: 'The request or uploaded payload exceeds the size limit.',
  },
  PERSISTENCE_FAILED: {
    zh: '持久化存储写入失败，请检查数据库或磁盘空间后重试。',
    en: 'Failed to persist changes to storage. Check database or disk space and try again.',
  },
  PERSISTENCE_FAILED_CLEANUP_UNCERTAIN: {
    zh: '数据持久化失败且部分清理状态不确定，请刷新确认当前资源状态。',
    en: 'Persistence failed and partial cleanup status is uncertain. Refresh to verify current resource state.',
  },
  RATE_LIMITED: {
    zh: '尝试次数过多，请稍后再试。',
    en: 'Too many attempts. Please wait and try again.',
  },
  INTERNAL_ERROR: {
    zh: '服务端发生内部错误，请查看日志或稍后重试。',
    en: 'An internal server error occurred.',
  },
  INTERNAL: {
    zh: '服务端发生内部错误，请查看日志或稍后重试。',
    en: 'An internal server error occurred.',
  },
  DEPENDENCY_UNAVAILABLE: {
    zh: '所需依赖服务暂时不可用，请检查配置或稍后重试。',
    en: 'A required service or dependency is currently unavailable.',
  },
  AI_MODEL_UNCONFIGURED: {
    zh: '尚未配置可用的 AI 模型（推荐优先配置本地模型如 Ollama）。',
    en: 'No AI model is configured yet (a local model such as Ollama is recommended).',
  },
  CLOUD_CONFIRMATION_REQUIRED: {
    zh: '发送到外部云端模型前需要先查看脱敏内容并确认授权。',
    en: 'Explicit confirmation is required before sending redacted context to a cloud model.',
  },
  MISCONFIGURED: {
    zh: '系统或工作区相关功能尚未完成配置。',
    en: 'This feature is not properly configured.',
  },
  SECRET_PROVIDER_UNAVAILABLE: {
    zh: '密钥存储服务当前不可用，无法读写加密凭据。',
    en: 'The secret provider is currently unavailable.',
  },
  REPLAY_DETECTED: {
    zh: '检测到重复的设备请求随机数，已拒绝重放请求。',
    en: 'Duplicate device request nonce detected.',
  },
  REPLAY_CACHE_FULL: {
    zh: '请求防重放缓存已满，请稍后重试。',
    en: 'Replay protection cache is full. Please retry shortly.',
  },
  CURRENT_PASSWORD_REQUIRED: {
    zh: '修改自定义密码时必须先输入当前密码。',
    en: 'Enter your current password to change it.',
  },
  PASSWORD_TOO_SHORT: {
    zh: '新密码长度不能少于 8 位。',
    en: 'Password must be at least 8 characters.',
  },
  PASSWORD_MISMATCH: {
    zh: '两次输入的密码不一致，请重新核对。',
    en: 'The two passwords do not match.',
  },
  WORKSPACE_REQUIRED: {
    zh: '请输入工作区 ID 后再登录。',
    en: 'Enter a Workspace ID to sign in.',
  },
  INVALID_JSON: {
    zh: 'JSON 格式无效，请输入合法的 JSON 对象。',
    en: 'Invalid JSON. Enter a valid JSON object.',
  },
  INVALID_CASES: {
    zh: '测试用例格式无效，请输入 JSON 数组或每行一条 JSON 对象。',
    en: 'Invalid cases format. Enter a JSON array or one JSON object per line.',
  },
  STREAM_INTERRUPTED: {
    zh: '实时日志流连接已中断，请重新打开或刷新。',
    en: 'Live log stream was interrupted.',
  },
  STREAM_UNAVAILABLE: {
    zh: '实时日志流暂时不可用。',
    en: 'Live log stream is currently unavailable.',
  },

  // Local Dev Workspace & Host Companion (aof-hostd)
  INVALID_LAUNCH_PROFILE: {
    zh: '服务启动配置无效，请检查运行方式、入口、端口及 Python 环境路径。',
    en: 'Invalid launch profile. Check the runtime mode, entrypoint, port, and Python environment.',
  },
  INVALID_PROFILE: {
    zh: '服务启动配置格式不正确，请重新检查并确认。',
    en: 'Invalid service profile format.',
  },
  INVALID_PORT: {
    zh: '端口号无效，请输入 1 到 65535 之间的有效 TCP 端口。',
    en: 'Invalid port. Enter a valid TCP port between 1 and 65535.',
  },
  INVALID_ADDRESS: {
    zh: '监听地址无效，请输入合法的本机回环（127.0.0.1）、局域网（0.0.0.0）、Tailscale 或自定义 IPv4/IPv6 地址。',
    en: 'Invalid bind address. Enter a valid loopback (127.0.0.1), LAN (0.0.0.0), Tailscale, or custom IPv4/IPv6 address.',
  },
  BIND_FAILED: {
    zh: '服务端口或监听地址绑定失败，请检查端口占用及所选 IP 地址是否属于本机网卡。',
    en: 'Failed to bind the service port or listen address. Verify the port is free and the IP belongs to a local interface.',
  },
  COMMAND_FAILED: {
    zh: '本地宿主机命令执行失败，请检查目标路径、运行环境或宿主机日志后重试。',
    en: 'Host companion command failed. Check target path, runtime environment, or host logs and try again.',
  },
  RESTART_STOP_TIMEOUT: {
    zh: '等待服务停止超时（15 秒），已中止重启以避免冲突；请刷新确认服务已停止后再启动。',
    en: 'Timed out waiting for the service to stop (15s). Restart was aborted to avoid conflicts; refresh and start once stopped.',
  },
  INVALID_RELATIVE_PATH: {
    zh: '相对路径格式无效，请使用项目内的安全相对路径（不能包含 .. 或绝对路径）。',
    en: 'Invalid relative path. Use a safe project-relative path without "..".',
  },
  INVALID_PATH: {
    zh: '目标路径无效或类型不匹配（不是预期的目录或文件）。',
    en: 'Target path is invalid or has the wrong file type.',
  },
  INVALID_DEPTH: {
    zh: '目录扫描深度超出允许范围。',
    en: 'Directory discovery depth is out of bounds.',
  },
  INVALID_ENTRYPOINT: {
    zh: '启动入口无效，请确认入口文件或模块存在且格式正确。',
    en: 'Invalid service entrypoint.',
  },
  INVALID_LEASE: {
    zh: '端口租约过期时间无效。',
    en: 'Invalid port lease expiry time.',
  },
  INVALID_OFFSET: {
    zh: '日志读取游标无效或超出当前日志范围。',
    en: 'Log cursor is invalid or out of bounds.',
  },
  INVALID_HEALTH_STATUS: {
    zh: '服务健康检查状态值无效。',
    en: 'Invalid runtime health status.',
  },
  INVALID_RUNTIME: {
    zh: '未找到对应宿主机上正在启动的运行实例。',
    en: 'Matching starting runtime was not found on this host.',
  },
  INVALID_RUNTIME_TRANSITION: {
    zh: '服务运行状态已变更，无法执行当前操作，请刷新后重试。',
    en: 'This action is not allowed in the runtime\'s current state. Refresh and try again.',
  },
  PORT_IN_USE_EXTERNAL: {
    zh: '目标端口已被本机其他外部进程占用（平台不会强行终止外部进程），请更换端口后启动。',
    en: 'Port is already in use by an external process (the platform will not terminate it). Choose another port.',
  },
  PORT_LEASE_CONFLICT: {
    zh: '该端口已被另一个受平台管理的本地服务占用，请调整端口避免冲突。',
    en: 'This port is already reserved by another managed local service. Choose a different port.',
  },
  PORT_LEASE_ACTIVE: {
    zh: '该服务仍持有活动端口租约，请先停止服务释放端口。',
    en: 'This service still holds an active port lease. Stop the service first.',
  },
  ACTIVE_PORT_LEASE: {
    zh: '存在尚未释放的本地端口租约，请先停止对应服务。',
    en: 'An active local port lease is still held. Stop the service first.',
  },
  PORT_OVERRIDE_UNSUPPORTED: {
    zh: '当前启动脚本已写死端口参数，不支持临时更换端口，请直接修改脚本配置。',
    en: 'This launch script fixes its port and does not support temporary port overrides.',
  },
  PROCESS_EXITED_NONZERO: {
    zh: '服务进程异常退出，请点击「查看日志」排查缺少依赖、Python 环境或外部中间件问题。',
    en: 'Process exited unexpectedly. Click View Logs to inspect missing packages, Python environment, or external dependencies.',
  },
  SERVICE_UNCONFIRMED: {
    zh: '服务尚未确认启动配置，请先点击「检查并确认」后再启动。',
    en: 'Confirm the service launch profile before starting it.',
  },
  SERVICE_CHANGED: {
    zh: '服务的已确认配置或目录绑定已发生变更，请刷新后重试。',
    en: 'The service configuration or binding changed concurrently. Refresh and try again.',
  },
  RUNTIME_ACTIVE: {
    zh: '服务当前正在运行中，请先停止服务后再修改或删除。',
    en: 'Service has an active runtime. Stop it before making changes.',
  },
  RUNTIME_TERMINAL: {
    zh: '该运行实例已结束，无需重复停止。',
    en: 'This runtime has already finished.',
  },
  RUNTIME_NOT_UNKNOWN: {
    zh: '仅处于 UNKNOWN 状态的运行实例可执行强制释放，请刷新确认最新状态。',
    en: 'Only runtimes in UNKNOWN state can be force-released. Refresh to verify current status.',
  },
  FORCE_RELEASED_BY_OPERATOR: {
    zh: '已由操作员强制标记退出并释放端口租约。',
    en: 'Force-marked exited and port lease released by operator.',
  },
  EXECUTABLE_UNAVAILABLE: {
    zh: '本机未找到所需运行程序（如 Node.js 或 Python），请先安装并确认 PATH 配置。',
    en: 'Required runtime executable (such as Node.js or Python) was not found on this host.',
  },
  PYTHON_ENV_UNAVAILABLE: {
    zh: '目标 Python 环境不可用（未找到指定的 .venv、外部共享环境、uv 或 Conda 环境），请检查路径或切换环境。',
    en: 'Target Python environment is unavailable. Verify the .venv path, uv, or Conda environment.',
  },
  PACKAGE_MANAGER_UNAVAILABLE: {
    zh: '本机未安装所选 Node.js 包管理器（npm / pnpm / yarn），请安装或切换包管理器。',
    en: 'Selected Node.js package manager (npm / pnpm / yarn) is not installed on this host.',
  },
  SCRIPT_CHANGED_RECONFIRM_REQUIRED: {
    zh: 'package.json 中的启动脚本内容已变更，出于安全保护已阻止启动，请重新检查并确认配置。',
    en: 'The script in package.json changed since confirmation. Review and re-confirm the service before launching.',
  },
  HOST_OFFLINE: {
    zh: '本地宿主机当前不在线，请确认桌面端或宿主机伴侣进程已启动。',
    en: 'The development host is offline. Ensure the Desktop app or host companion is running.',
  },
  HOST_UNAVAILABLE: {
    zh: '未找到可用的在线本地宿主机，请先完成宿主机配对并保持在线。',
    en: 'No online development host is available. Pair and start a host first.',
  },
  HOST_COMMAND_ACTIVE: {
    zh: '该服务仍有正在执行中的宿主机命令，请等待完成后重试。',
    en: 'This service has an in-progress host command. Wait for it to finish and try again.',
  },
  HOST_COMPANION_UNAVAILABLE: {
    zh: '服务端未启用宿主机伴侣文件读取能力。',
    en: 'Host Companion file reader is not configured on this server.',
  },
  HOSTD_LOCKED: {
    zh: '内置桌面宿主机正忙，请稍候片刻后重试。',
    en: 'The built-in Desktop host is busy. Please try again in a moment.',
  },
  DESKTOP_HOST_ERROR: {
    zh: '内置桌面宿主机操作失败，请检查目录权限或重启桌面端后重试。',
    en: 'Built-in Desktop host operation failed.',
  },
  PAIR_FIRST: {
    zh: '本地宿主机尚未完成配对，请先配对后再试。',
    en: 'Local host is not paired yet. Pair the host first.',
  },
  COMMAND_EXPIRED: {
    zh: '下发给本地宿主机的命令已超时，请重试。',
    en: 'The host command expired before completion. Please try again.',
  },
  COMMAND_INACTIVE: {
    zh: '宿主机命令已结束或不再处于执行状态。',
    en: 'The host command is no longer active.',
  },
  UNSUPPORTED_COMMAND: {
    zh: '本地宿主机版本不支持该命令，请更新至最新版本。',
    en: 'This command is not supported by the connected host companion.',
  },
  JOB_ALREADY_EXISTS: {
    zh: '该服务对应的本地进程已在运行中。',
    en: 'A managed process for this service is already running.',
  },
  OWNERSHIP_MISMATCH: {
    zh: '检测到进程归属已变化，为避免误杀无关进程已拒绝停止操作。',
    en: 'Process identity changed. Stop aborted to avoid affecting an unrelated process.',
  },
  OBSERVATION_REQUIRED: {
    zh: '缺少进程启动观测证据，无法更新运行状态。',
    en: 'Process observation evidence is required to confirm startup.',
  },
  MISSING_ROOT: {
    zh: '请先选择或添加一个授权根目录。',
    en: 'Select or add an authorized root directory first.',
  },
  ROOT_REVOKED: {
    zh: '该授权根目录已被吊销，请重新授权后再操作。',
    en: 'This authorized root directory has been revoked.',
  },
  ROOT_UNAVAILABLE: {
    zh: '授权根目录在宿主机上不可访问或已被移动，请检查路径。',
    en: 'The authorized root directory is unavailable on the host.',
  },
  ROOT_KEY_CONFLICT: {
    zh: '该授权目录标识已存在，请重试或更换名称。',
    en: 'That authorized root key already exists. Choose another key.',
  },
  INVALID_ROOT_KEY: {
    zh: '目录标识需以字母或数字开头，且只能包含字母、数字、点、下划线或连字符。',
    en: 'Root key must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens.',
  },
  AUTHORIZED_ROOT_HOST_MISMATCH: {
    zh: '所选授权根目录不属于当前宿主机。',
    en: 'The selected authorized root does not belong to this host.',
  },
  UNSAFE_ROOT: {
    zh: '不能直接授权整个磁盘根目录（如 C:\\、D:\\）或网络共享目录，请选择具体的子文件夹。',
    en: 'Cannot authorize a drive root (e.g. C:\\, D:\\) or network share. Choose a specific subfolder.',
  },
  UNSAFE_PATH: {
    zh: '所选路径不安全（包含越界路径、符号链接或 OneDrive 等重解析点），请选择常规本地文件夹。',
    en: 'Unsafe path (path traversal, symlink, or reparse point such as OneDrive). Choose a regular local folder.',
  },
  DIRECTORY_ALREADY_BOUND: {
    zh: '该目录已被项目绑定，无法重复接入，请直接打开已有项目或先解除原绑定。',
    en: 'This directory is already bound to a project. Open the existing project or unbind it first.',
  },
  DIRECTORY_OVERLAP_CONFLICT: {
    zh: '该目录与已有项目存在父子路径重叠，请调整目录范围或解除冲突绑定。',
    en: 'This directory overlaps with an existing bound project directory.',
  },
  DIRECTORY_IDENTITY_REQUIRED: {
    zh: '缺少宿主机目录指纹校验信息，请重新扫描目录后再试。',
    en: 'Authenticated directory identity is required. Re-run discovery and try again.',
  },
  DIRECTORY_IDENTITY_MISMATCH: {
    zh: '宿主机目录指纹与绑定记录不一致，请重新发现目录后再试。',
    en: 'Directory identity does not match the bound folder. Re-run discovery.',
  },
  DISCOVERY_FAILED: {
    zh: '本地目录发现失败，请确认宿主机在线且目录可读。',
    en: 'Local project discovery failed. Check host status and directory permissions.',
  },
  LOCAL_BINDING_REQUIRED: {
    zh: '当前项目尚未绑定在线的本地工作区目录，请先绑定本地目录或改为上传归档。',
    en: 'No online local directory binding found for this project. Bind a local folder or upload an archive.',
  },
  LOCAL_BINDING_REVOKED: {
    zh: '该项目的本地目录绑定已被移除。',
    en: 'The local directory binding for this project has been removed.',
  },

  // Projects, Git & Source Snapshots
  PROJECT_ARCHIVED: {
    zh: '项目已归档，无法执行此操作，请先恢复项目。',
    en: 'This project is archived. Restore it before performing this action.',
  },
  PROJECT_DELETION_BLOCKED: {
    zh: '当前项目存在未结束的运行、部署或依赖资源，暂无法删除。',
    en: 'This project cannot be deleted while active runs, releases, or dependencies exist.',
  },
  PROJECT_REFERENCED_BY_OTHER_PROJECT: {
    zh: '其他项目正在引用本项目的资源，请先解除关联后再删除。',
    en: 'Another project references this project\'s resources.',
  },
  CONFIRMATION_REQUIRED: {
    zh: '请先完成删除确认操作。',
    en: 'Deletion confirmation is required.',
  },
  CONFIRMATION_NAME_MISMATCH: {
    zh: '输入的项目名称与当前项目不一致，请输入完全一致的项目名称以确认永久删除。',
    en: 'Type the exact project name to confirm permanent deletion.',
  },
  DELETION_IMPACT_CHANGED: {
    zh: '项目关联资源在预览后发生了变化，请刷新删除影响预览后再次确认。',
    en: 'Project resources changed after the deletion preview. Refresh the preview and confirm again.',
  },
  ALREADY_GIT_BOUND: {
    zh: '该项目已关联 Git 仓库，无需重复绑定。',
    en: 'This project already has a Git repository attached.',
  },
  GIT_REPOSITORY_REQUIRED: {
    zh: '此功能需要项目先关联 Git 仓库。',
    en: 'This action requires an attached Git repository.',
  },
  HOST_NOT_ALLOWED: {
    zh: '目标主机未在「设置与安全 → Git 与网络」白名单中放行，或命中 SSRF 安全拦截规则。',
    en: 'Target host is not allowlisted in Git & Network settings or is blocked by SSRF rules.',
  },
  SECRET_FILE_DETECTED: {
    zh: '检测到敏感文件（如 .env、*.pem、*.key、id_rsa），已拒绝上传；请移除敏感文件并将密钥存入加密 env_bundle 凭据。',
    en: 'Sensitive file(s) detected (.env, *.pem, *.key, id_rsa). Remove them and store runtime secrets in encrypted env_bundle credentials.',
  },
  SNAPSHOT_REQUIRED: {
    zh: '请先采集或上传源码快照后再执行此操作。',
    en: 'Capture or upload a Source Snapshot first.',
  },
  SOURCE_SNAPSHOT_REQUIRED: {
    zh: '请先采集或上传源码快照后再执行此操作。',
    en: 'Capture or upload a Source Snapshot first.',
  },
  SNAPSHOT_NOT_FOUND: {
    zh: '未找到对应的源码快照。',
    en: 'Source snapshot not found.',
  },
  SNAPSHOT_ARCHIVE_UNAVAILABLE: {
    zh: '该源码快照归档文件不可用或已清理，请重新采集或上传。',
    en: 'This source snapshot archive is unavailable or has been purged. Capture or upload a fresh snapshot.',
  },
  SNAPSHOT_CAPTURE_FAILED: {
    zh: '本地源码快照采集失败，请确认宿主机在线且授权目录可访问。',
    en: 'Local source snapshot capture failed. Verify the host is online and the directory is accessible.',
  },
  SNAPSHOT_CAPTURE_TIMEOUT: {
    zh: '本地源码快照采集超时，请检查宿主机状态后重试。',
    en: 'Local source snapshot capture timed out. Check host status and retry.',
  },
  SNAPSHOT_ARCHIVE_TOO_LARGE: {
    zh: '源码快照压缩包体积超出上限（50 MiB），请排查大文件后重试。',
    en: 'Source snapshot archive exceeds the compressed size limit (50 MiB).',
  },
  SNAPSHOT_UNCOMPRESSED_TOO_LARGE: {
    zh: '源码快照解压后总大小超出上限（200 MiB），请排查大文件后重试。',
    en: 'Source snapshot exceeds the uncompressed size limit (200 MiB).',
  },
  SNAPSHOT_FILE_TOO_LARGE: {
    zh: '源码目录中包含超出单文件体积上限的大文件，已拒绝打包。',
    en: 'A single file in the directory exceeds the snapshot file size limit.',
  },
  SNAPSHOT_TOO_MANY_FILES: {
    zh: '源码目录文件数量超出上限（10,000 个），请排除无关构建产物或缓存目录。',
    en: 'Too many files in directory (exceeds 10,000-file snapshot limit).',
  },
  SNAPSHOT_EMPTY: {
    zh: '可采集的源码文件为空，请确认所选目录包含项目代码。',
    en: 'No source files were found to include in the snapshot.',
  },
  SNAPSHOT_CASE_COLLISION: {
    zh: '源码目录中存在仅大小写不同的重名文件，无法跨平台打包快照。',
    en: 'Directory contains filenames that differ only by letter case.',
  },
  SNAPSHOT_UPLOAD_FAILED: {
    zh: '源码快照上传失败，请检查网络连接后重试。',
    en: 'Source snapshot upload failed. Please try again.',
  },
  DESKTOP_UPLOAD_TOO_LARGE: {
    zh: '归档体积超过桌面端直接上传上限（11 MiB），请改用一键「采集本地源码快照」（支持最高 50 MiB）。',
    en: 'Archive exceeds Desktop direct upload limit (11 MiB). Use Capture Local Snapshot (up to 50 MiB).',
  },
  CHECKSUM_MISMATCH: {
    zh: '快照文件校验和不一致，传输可能已损坏，请重新采集或上传。',
    en: 'Snapshot checksum mismatch. Re-capture or upload the archive again.',
  },
  INCOMPLETE_UPLOAD: {
    zh: '分块上传不完整，缺少部分文件分片，请重新上传。',
    en: 'Upload is incomplete (missing chunk). Please retry.',
  },
  GRANT_EXPIRED: {
    zh: '源码快照拉取凭证已过期，请重新触发运行。',
    en: 'Snapshot fetch grant has expired. Trigger a new run.',
  },
  GRANT_NOT_ACTIVE: {
    zh: '源码快照拉取凭证已失效或关联任务已结束。',
    en: 'Snapshot fetch grant is no longer active.',
  },
  GRANT_FETCH_LIMIT_EXCEEDED: {
    zh: '源码快照拉取次数已达上限。',
    en: 'Snapshot fetch limit has been exceeded.',
  },

  // Evaluation, Quality Gates, Datasets & Knowledge
  GATE_BLOCKED: {
    zh: '未通过质量门禁校验，当前发布已被安全拦截。',
    en: 'Blocked by quality gate policy.',
  },
  UNSUPPORTED_TEST_METRIC: {
    zh: '质量门 TEST 规则使用了不支持的指标名（支持：passed、failed、skipped、errors、duration_ms）。',
    en: 'Unsupported TEST metric in quality gate policy (supported: passed, failed, skipped, errors, duration_ms).',
  },
  BASELINE_INELIGIBLE: {
    zh: '该评估运行不满足设为基线的证据可信度要求，请使用真实执行的评估结果。',
    en: 'This evaluation run is not eligible to be pinned as a baseline.',
  },
  MANDATORY_HUMAN_REVIEW_REQUIRED: {
    zh: '高风险评判门禁必须经过人工复核批准，不能通过豁免直接绕过。',
    en: 'High-risk Judge-gated runs require approved human review and cannot be waived.',
  },
  HUMAN_REVIEW_TIMEOUT: {
    zh: '人工复核已超时，该运行已按安全策略结算为不可豁免的错误状态。',
    en: 'Human review timed out and the run settled to a non-waivable ERROR state.',
  },
  HUMAN_APPROVAL_REQUIRED: {
    zh: '此操作需要明确的人工审批确认后才能继续。',
    en: 'Explicit human operator approval is required to continue.',
  },
  EGRESS_DENIED: {
    zh: '受数据外发策略限制，已阻止向外部大模型发送数据（请检查数据集或项目的允许外部 LLM 设置）。',
    en: 'Blocked by data egress policy. External LLM access is disabled for this dataset or project.',
  },
  ARTIFACT_DRIFT: {
    zh: '发布产物摘要与已评估的被测对象摘要不一致，已阻止发布。',
    en: 'Release artifact digest does not match the evaluated artifact.',
  },
  ARTIFACT_INTEGRITY_ERROR: {
    zh: '评估或快照产物的完整性校验失败，数据可能已缺失或被篡改。',
    en: 'Artifact integrity verification failed.',
  },
  AUTHORIZATION_DRIFT: {
    zh: '发布授权创建后环境配置或部署模式已发生变化，请重新创建发布申请。',
    en: 'Environment configuration drifted since release authorization. Create a new release.',
  },
  ENVIRONMENT_LOCKED: {
    zh: '该部署环境当前有正在进行的发布锁，请等待当前部署完成后再操作。',
    en: 'This deployment environment is locked by an active deployment.',
  },
  ACTIVE_RELEASE: {
    zh: '当前环境仍有进行中或待审批的发布，无法执行下线操作。',
    en: 'Cannot proceed while an in-progress or pending-approval release exists.',
  },
  ALREADY_DECOMMISSIONED: {
    zh: '该环境当前没有正在运行的健康发布，无需重复下线。',
    en: 'This environment has no active healthy release to decommission.',
  },
  NO_HEALTHY_TARGET: {
    zh: '当前环境没有可回滚的历史健康版本。',
    en: 'No verified healthy predecessor release is available for rollback.',
  },
  INCOMPATIBLE_ROLLBACK: {
    zh: '历史版本的部署模式与当前环境模式不兼容，无法直接回滚。',
    en: 'Rollback predecessor deployment mode does not match the current environment.',
  },
  IMAGE_UNVERIFIED: {
    zh: '目标容器镜像未找到对应的构建清单校验记录，已拒绝部署。',
    en: 'Container image could not be verified against a build manifest.',
  },
  UNTRUSTED_EXECUTION_AUTHORITY: {
    zh: '当前流水线来源不具备受控生产发布的信任权限，请使用平台受管蓝图或先完成来源校验。',
    en: 'This pipeline execution does not have trusted authority for protected delivery.',
  },
  INVALID_STATE: {
    zh: '当前状态不允许执行此操作，请刷新确认最新状态。',
    en: 'This action is not valid in the current state.',
  },
  EXECUTION_EXPIRED: {
    zh: '执行任务或执行令牌已过期。',
    en: 'The execution or execution token has expired.',
  },
  EXECUTION_NOT_ACTIVE: {
    zh: '关联的执行任务已结束，不再接受回调或更新。',
    en: 'The execution is no longer active.',
  },
  COMPANION_PENDING: {
    zh: '正在等待伴侣节点返回执行证据。',
    en: 'Awaiting companion evidence.',
  },
  VERIFICATION_ONLY: {
    zh: '验证专用运行或修复分支仅用于验证，不能作为正式基线或授权发布。',
    en: 'Verification runs cannot be used as baselines or authorize delivery.',
  },
  VERIFICATION_REQUIRED: {
    zh: '缺少必要的前置验证条件（如蓝图、测试或绑定评估）。',
    en: 'Required verification prerequisites are missing.',
  },
  SOURCE_CHANGED: {
    zh: '关联的源码、模型或候选集已发生变更，请刷新后重新操作。',
    en: 'Referenced source, candidate, or model configuration has changed.',
  },
  SOURCE_PATH_MISSING: {
    zh: '指定提交中不存在所请求的源码路径。',
    en: 'Requested source path does not exist at the pinned commit.',
  },
  PROMPT_BUDGET_EXCEEDED: {
    zh: '提示词或上下文超出允许的长度预算限制。',
    en: 'Prompt exceeded the configured size budget.',
  },
  CODING_AGENT_DISABLED: {
    zh: '外部编码代理功能默认处于关闭状态。',
    en: 'Outbound coding agent integration is disabled by default.',
  },
  CODING_AGENT_FAILED: {
    zh: '沙盒内的编码代理执行失败，请查看运行日志。',
    en: 'Sandboxed coding agent execution failed.',
  },
  CODING_AGENT_TIMEOUT: {
    zh: '沙盒内的编码代理执行超出时间限制。',
    en: 'Sandboxed coding agent exceeded the execution time budget.',
  },
  FROZEN_ASSET_MUTATION_BLOCKED: {
    zh: '编码代理尝试修改受保护的冻结测试/门禁资产或越界写入路径，已被安全拦截。',
    en: 'Blocked an attempt to modify protected evaluation/gate assets or write outside allowed paths.',
  },
  SANDBOX_ISOLATION_VIOLATION: {
    zh: '违反了沙盒安全隔离策略，操作已被阻止。',
    en: 'Operation blocked by sandbox isolation policy.',
  },
  PATCH_REJECTED: {
    zh: '生成的补丁未通过安全或格式校验，已被拒绝。',
    en: 'Generated patch failed validation and was rejected.',
  },
  SECRET_DETECTED: {
    zh: '补丁或内容中检测到疑似敏感密钥数据，已被安全拦截。',
    en: 'Sensitive secret data detected in patch; operation blocked.',
  },
  REMEDIATION_ATTEMPT_EXHAUSTED: {
    zh: '本次流水线运行已用完自动修复尝试次数。',
    en: 'Automated remediation attempt limit reached for this pipeline run.',
  },
  LANGFUSE_TRACE_IMPORT_DISABLED: {
    zh: '工作区尚未开启 Langfuse 链路导入功能，请先在「设置与安全」中启用。',
    en: 'Langfuse trace import is disabled in workspace observability settings.',
  },
  ORACLE_ANCHOR_REQUIRED: {
    zh: '导入的失败日志仅包含 T4/T5 线上观测证据，请先编辑候选补充期望断言或锚定权威真值（Oracle）后再审批通过。',
    en: 'Imported failure logs carry only T4/T5 runtime observations. Edit the candidate to add an expected assertion or anchor an authoritative Oracle before approving.',
  },

  // Knowledge sources, playbooks & verification contracts
  ACTIVE_HOST_COMMAND: {
    zh: '仍有正在进行的知识读取任务，请等待完成后重试。',
    en: 'Wait for active knowledge read commands to finish first.',
  },
  CONTROL_PLANE_ROOT_NOT_CONFIGURED: {
    zh: '服务端尚未配置本地知识库允许读取的根目录。',
    en: 'No control-plane local knowledge roots are configured.',
  },
  CREDENTIAL_REQUIRED: {
    zh: '该外部知识源类型需要绑定对应的认证凭据。',
    en: 'This knowledge source requires a matching credential.',
  },
  INVALID_CREDENTIAL: {
    zh: '凭据格式无效，请检查用户名、密码或 JSON 结构。',
    en: 'Invalid credential format.',
  },
  INVALID_CREDENTIAL_KIND: {
    zh: '所选凭据类型与该知识源不匹配，请更换正确类型的凭据。',
    en: 'Selected credential type is not compatible with this knowledge source.',
  },
  KNOWLEDGE_AUTH_FAILED: {
    zh: '外部知识源认证失败，请检查所绑定的凭据或令牌。',
    en: 'Knowledge source authentication failed. Check the bound credential.',
  },
  KNOWLEDGE_UNREACHABLE: {
    zh: '无法连接到外部知识源服务，请检查地址和网络连通性。',
    en: 'Unable to reach the external knowledge source.',
  },
  KNOWLEDGE_UPSTREAM_ERROR: {
    zh: '外部知识源上游返回错误，请检查查询配置或服务端日志。',
    en: 'External knowledge source returned an upstream error.',
  },
  KNOWLEDGE_RESPONSE_TOO_LARGE: {
    zh: '外部知识源返回的数据超出单次读取字节预算限制。',
    en: 'Knowledge source response exceeded the configured byte limit.',
  },
  KNOWLEDGE_SOURCE_DISABLED: {
    zh: '该知识源已被禁用，无法采集快照。',
    en: 'This knowledge source is disabled.',
  },
  KNOWLEDGE_SOURCE_HAS_SNAPSHOTS: {
    zh: '该知识源下存在不可变历史快照，无法直接删除，建议改为禁用。',
    en: 'Cannot delete a knowledge source that has immutable snapshots. Disable it instead.',
  },
  KNOWLEDGE_SCOPE_MISMATCH: {
    zh: '该知识源或知识快照属于其他项目，无法跨项目引用。',
    en: 'This knowledge source or snapshot belongs to another project.',
  },
  KNOWLEDGE_PROJECT_MISMATCH: {
    zh: '所引用的知识快照不属于当前项目。',
    en: 'Referenced knowledge snapshot belongs to another project.',
  },
  KNOWLEDGE_BINDING_REQUIRED: {
    zh: '该数据集版本要求先绑定对应的权威参考知识快照。',
    en: 'This dataset version requires binding an authoritative reference knowledge snapshot.',
  },
  KNOWLEDGE_SNAPSHOT_INTEGRITY_FAILED: {
    zh: '知识快照完整性校验失败，元数据或摘要与记录不一致。',
    en: 'Knowledge snapshot integrity check failed.',
  },
  KNOWLEDGE_ROOT_NOT_ALLOWED: {
    zh: '所请求的知识根目录不在允许白名单内。',
    en: 'The requested knowledge root is not allowlisted.',
  },
  KNOWLEDGE_ROOT_NOT_FOUND: {
    zh: '配置的本地知识根目录不存在。',
    en: 'Configured local knowledge root directory does not exist.',
  },
  KNOWLEDGE_PATH_NOT_FOUND: {
    zh: '指定的本地知识文件或目录不存在，请检查相对路径。',
    en: 'The specified local knowledge file or directory was not found. Check the relative path.',
  },
  CANDIDATE_ALREADY_PUBLISHED: {
    zh: '该候选用例已发布为不可变数据集版本，无法修改或驳回。',
    en: 'This candidate has already been published to an immutable dataset version and cannot be modified or rejected.',
  },
  CANDIDATE_SUPERSEDED: {
    zh: '该候选用例已被替代，无法修改或审核。',
    en: 'This candidate has been superseded and cannot be modified or reviewed.',
  },
  KNOWLEDGE_TARGET_NOT_VIEW: {
    zh: '所选数据库对象不是只读视图（SQL VIEW），出于安全要求仅允许读取只读视图。',
    en: 'Target is not a SQL VIEW. Only read-only views are allowed.',
  },
  KNOWLEDGE_VIEW_NOT_FOUND: {
    zh: '未找到指定的数据库视图或当前账号无权访问。',
    en: 'Specified SQL view was not found or is not accessible.',
  },
  INVALID_KNOWLEDGE_PAYLOAD: {
    zh: '外部知识源返回的数据格式不符合预期 JSON 结构。',
    en: 'Knowledge endpoint returned an unexpected JSON payload.',
  },
  INVALID_ITEM_ID: {
    zh: '知识条目 ID 格式无效。',
    en: 'Invalid knowledge item ID.',
  },
  INVALID_SQL_IDENTIFIER: {
    zh: 'SQL 标识符格式无效，仅允许安全的库名、视图名或列名。',
    en: 'Invalid SQL identifier.',
  },
  INVALID_VIEW_COLUMNS: {
    zh: '配置的字段列在目标视图中不存在，请检查列名拼写。',
    en: 'Configured columns were not found in the target view.',
  },
  DISALLOWED_FILTER_COLUMN: {
    zh: '筛选字段不在允许的列名白名单内。',
    en: 'Filter column is not in the configured allowlist.',
  },
  DISALLOWED_FILTER_FIELD: {
    zh: '筛选字段不在 Milvus 允许的字段白名单内。',
    en: 'Filter field is not in the allowed Milvus fields list.',
  },
  DISALLOWED_FILTER_PARAM: {
    zh: '筛选参数名与保留的 HTTP 传输参数冲突。',
    en: 'Filter key cannot overwrite a reserved HTTP transport parameter.',
  },
  DISALLOWED_KNOWLEDGE_ENDPOINT: {
    zh: '外部知识源地址未通过 SSRF 或主机白名单安全校验。',
    en: 'Knowledge endpoint URL was blocked by SSRF or host policy.',
  },
  DISALLOWED_KNOWLEDGE_OPERATION: {
    zh: '该知识源路由或操作不是允许的只读接口。',
    en: 'Operation is not an allowed read-only knowledge endpoint.',
  },
  DISALLOWED_KNOWLEDGE_PATH: {
    zh: '请求的路径不在该知识源允许的路径白名单内。',
    en: 'Requested path is not in the source allowed paths.',
  },
  DISALLOWED_KNOWLEDGE_REDIRECT: {
    zh: '为防止 SSRF 绕过，知识源接口禁止 HTTP 重定向。',
    en: 'HTTP redirects are blocked on knowledge endpoints to prevent SSRF.',
  },
  DISALLOWED_OBSERVABILITY_ENDPOINT: {
    zh: '可观测性平台地址未通过 SSRF 安全校验，请检查地址配置。',
    en: 'Observability endpoint was rejected by SSRF policy.',
  },
  UNSUPPORTED_KNOWLEDGE_CONNECTOR: {
    zh: '当前服务端未配置所选类型的知识连接器。',
    en: 'Selected knowledge connector is not configured.',
  },
  UNSUPPORTED_KNOWLEDGE_OPERATION: {
    zh: '该知识源未启用或不支持所请求的读取操作。',
    en: 'Requested operation is not enabled or supported for this knowledge source.',
  },
  UNSUPPORTED_RETRIEVAL_COMBINATION: {
    zh: '当前检索条件组合不被该知识源支持，请调整筛选方式。',
    en: 'This retrieval parameter combination is not supported.',
  },
  INVALID_AUTHORITY_TIER: {
    zh: '知识快照的权威等级不符合要求（权威参考真值仅支持 T1 或 T2 级别）。',
    en: 'Invalid knowledge snapshot authority tier (authoritative reference truth requires T1 or T2).',
  },
  MULTI_REFERENCE_SNAPSHOT_UNSUPPORTED: {
    zh: '该数据集版本引用了多个权威参考知识快照，当前暂不支持多参考源混合。',
    en: 'Multiple authoritative reference knowledge snapshots are not supported in one dataset version.',
  },
  PLAYBOOK_INVALID: {
    zh: '评估剧本（Playbook）格式或配置无效，请检查字段定义。',
    en: 'Evaluation playbook definition is invalid.',
  },
  PLAYBOOK_DIGEST_MISMATCH: {
    zh: '评估剧本文件校验和与清单不一致。',
    en: 'Playbook digest mismatch.',
  },
  IO_CONTRACT_REQUIRED: {
    zh: '使用离线模板生成候选集前，需先批准一条 IO_CONTRACT 项目上下文说明。',
    en: 'An approved IO_CONTRACT project note is required for template generation.',
  },
  INVALID_IO_CONTRACT: {
    zh: '已批准的 IO_CONTRACT 项目上下文格式无效。',
    en: 'Approved IO_CONTRACT note is invalid.',
  },
  INVALID_VERIFICATION_CONTRACT: {
    zh: '候选测试集的验证契约配置不完整或存在冲突，请检查评估模式与校验器设置。',
    en: 'Candidate verification contract is incomplete or inconsistent.',
  },
  INVALID_SEMANTIC_VERIFIER: {
    zh: '所选语义校验器与当前评估模式不匹配。',
    en: 'Selected semantic verifier does not match the evaluation mode.',
  },
  COVERAGE_SCOPE_DECISION_REQUIRED: {
    zh: '当前断言仅校验了控制信号而未校验回答正文，请明确选择 HYBRID 或 DETERMINISTIC_COMPONENT 评估模式。',
    en: 'Assertions only check control signals without verifying the answer body; explicitly choose HYBRID or DETERMINISTIC_COMPONENT.',
  },
  DETERMINISTIC_ASSERTION_REQUIRED: {
    zh: '当前评估模式要求至少配置一条确定性断言。',
    en: 'This evaluation mode requires at least one deterministic assertion.',
  },
  ORACLE_NOTE_INVALID_OR_MODIFIED: {
    zh: '引用的项目权威说明已变更或不再处于已批准状态，请重新核对。',
    en: 'Referenced authoritative project note has been modified or is no longer approved.',
  },
  ORACLE_SUPPORT_CONFIRMATION_REQUIRED: {
    zh: '批准该候选条目时需显式确认所引权威证据足以支撑预期结果。',
    en: 'Explicit confirmation that the cited oracle supports the expected outcome is required.',
  },
  DOCKER_NOT_INSTALLED: {
    zh: '本机未检测到 Docker CLI，请先安装 Docker Desktop 或直接在宿主机启动所需的数据库/中间件服务。',
    en: 'Docker CLI was not found on this host. Install Docker Desktop or start required dependency services natively.',
  },
  DOCKER_DAEMON_UNAVAILABLE: {
    zh: 'Docker 引擎未运行，请先打开 Docker Desktop（或直接启动本机原生数据库/Redis 服务）后重试。',
    en: 'Docker daemon is not running. Start Docker Desktop (or start native local dependency services) and retry.',
  },
  DEPENDENCY_PORT_CONFLICT: {
    zh: '所选依赖容器需要的宿主机端口已被其他无关进程或容器占用，请先释放冲突端口或在「自定义依赖」中取消勾选。',
    en: 'A host port required by a selected dependency container is occupied by an unrelated process or container.',
  },
  COMPOSE_UP_FAILED: {
    zh: '启动 Docker Compose 依赖容器失败，请检查项目 Compose 配置、镜像拉取网络或端口占用情况。',
    en: 'Failed to start Docker Compose dependency containers. Check your Compose manifest, image pull network, or port availability.',
  },
  COMPOSE_STOP_FAILED: {
    zh: '停止 Docker Compose 依赖容器失败，请确认 Docker Desktop 正常运行后重试。',
    en: 'Failed to stop Docker Compose dependency containers. Verify Docker Desktop status and retry.',
  },
  COMPOSE_FILE_NOT_FOUND: {
    zh: '在项目根目录中未找到指定的 Docker Compose 清单文件。',
    en: 'The specified Docker Compose manifest was not found in the project root directory.',
  },
  INVALID_COMPOSE_FILE: {
    zh: 'Docker Compose 文件名格式无效，仅允许项目根目录下的 .yml / .yaml 文件名。',
    en: 'Invalid Docker Compose filename. Only a safe .yml or .yaml filename in the project root is allowed.',
  },
  UNKNOWN_COMPOSE_SERVICE: {
    zh: '所选的某个依赖服务不在当前 Compose 清单中，请打开「自定义依赖」重新核对勾选。',
    en: 'One or more selected services do not exist in the current Compose manifest. Re-open Customize Dependencies to update your selection.',
  },
  DOCKER_COMMAND_TIMEOUT: {
    zh: '执行 Docker Compose 命令超时（可能正在首次拉取较大镜像），请确认镜像下载完成后重试。',
    en: 'Docker Compose command timed out (possibly pulling a large image). Wait for image pull to finish and retry.',
  },
}

const EXACT_MESSAGES: Record<string, BilingualText> = {
  'External virtualenv path is required': {
    zh: '请填写或点击「浏览目录」选择外部共享虚拟环境的绝对路径。',
    en: 'Enter or browse for the absolute path of the external shared virtualenv.',
  },
  'External virtualenv path must be an absolute local directory path without \'..\'': {
    zh: '外部共享虚拟环境路径必须是本地绝对目录路径（如 C:\\path\\to\\.venv 或 /path/to/.venv），且不能包含 .. 或网络共享路径。',
    en: 'External virtualenv path must be an absolute local directory path without ".." or network share prefixes.',
  },
  'Conda environment name is required': {
    zh: '请填写或选择 Conda 环境名称。',
    en: 'Enter or select a Conda environment name.',
  },
  'Conda environment name must start with a letter or digit and contain only letters, digits, dots, underscores, or hyphens': {
    zh: 'Conda 环境名称须以字母或数字开头，且仅允许字母、数字、点、下划线或连字符。',
    en: 'Conda environment name must start with a letter or digit and use only letters, digits, dots, underscores, or hyphens.',
  },
  'Project virtualenv directory must be a safe relative subdirectory (e.g. .venv)': {
    zh: '项目虚拟环境目录须为项目内的相对子目录（例如 .venv 或 venv）。',
    en: 'Project virtualenv directory must be a safe relative subdirectory (e.g. .venv).',
  },
  'Uvicorn entrypoint must be in \'module:app\' format (e.g. app.main:app)': {
    zh: 'Uvicorn 入口格式须为「模块路径:应用对象」，例如 app.main:app。',
    en: 'Uvicorn entrypoint must use "module:app" format (e.g. app.main:app).',
  },
  'Python module entrypoint must be a valid dotted module name (e.g. app.server)': {
    zh: 'Python 模块入口须为合法的模块路径（例如 app.server 或 my_pkg）。',
    en: 'Python module entrypoint must be a valid dotted module name (e.g. app.server).',
  },
  'Script entrypoint must be a relative file path matching the selected runtime': {
    zh: '启动入口须为匹配所选运行方式的相对脚本路径（Python 为 .py，Node 为 .js / .mjs / .cjs）。',
    en: 'Script entrypoint must be a relative file path matching the selected runtime (.py for Python, .js/.mjs/.cjs for Node).',
  },
  'Package script command is required': {
    zh: '请填写要确认执行的 package.json 启动脚本命令。',
    en: 'Enter the package.json script command to confirm.',
  },
  'Service name is required': {
    zh: '请填写服务名称。',
    en: 'Service name is required.',
  },
  'Package script port must match the fixed port declared in the script command': {
    zh: '服务端口必须与启动脚本中写死的 --port / -p 参数一致。',
    en: 'Service port must match the fixed --port / -p argument in the script command.',
  },
  'Current password is incorrect': {
    zh: '当前密码不正确，请重新输入。',
    en: 'Current password is incorrect.',
  },
  'Select an authorized root first': {
    zh: '请先选择或添加一个授权根目录。',
    en: 'Select an authorized root directory first.',
  },
  'Confirm the service before launch': {
    zh: '请先点击「检查并确认」确认服务配置后再启动。',
    en: 'Confirm the service launch profile before starting it.',
  },
  'Host port is already reserved': {
    zh: '该端口已被另一个受平台管理的本地服务占用。',
    en: 'This host port is already reserved by another managed service.',
  },
  'Too many login attempts': {
    zh: '登录尝试过于频繁，请稍候片刻后再试。',
    en: 'Too many login attempts. Please wait a moment and try again.',
  },
  'Type the exact project name to confirm permanent deletion': {
    zh: '请输入完全一致的项目名称以确认永久删除。',
    en: 'Type the exact project name to confirm permanent deletion.',
  },
  'Configured LLM profile is required for NATIVE_LLM candidate generation': {
    zh: '使用大模型生成测试候选集前，请先在「设置与安全 → 模型」中配置可用的 LLM 模型。',
    en: 'Configure an LLM model profile in Settings -> Models before using LLM-assisted generation.',
  },
  'Diagnostic model unavailable': {
    zh: '诊断模型当前不可用，请检查「设置与安全 → 模型」中的配置。',
    en: 'Diagnostic model is unavailable. Check Settings -> Models.',
  },
  'Environment has an active deployment': {
    zh: '该环境存在正在执行的部署任务，请稍候完成后重试。',
    en: 'This environment already has an active deployment in progress.',
  },
  'A full commit SHA is required': {
    zh: '请填写完整的 40 位 Git Commit SHA。',
    en: 'A full 40-character Git commit SHA is required.',
  },
  'Agent token name must not be blank': {
    zh: '请填写令牌名称。',
    en: 'Token name must not be blank.',
  },
  'Root key conflict': {
    zh: '该授权根目录标识已存在，请重试或更换标识。',
    en: 'Authorized root key already exists.',
  },
}

const GENERIC_BOILERPLATE = new Set([
  'Expected a direct, shell-free launch profile',
  'Invalid request',
  'Request rejected',
  'Resource not found',
  'Constraint conflict',
  'Invalid authentication',
  'Insufficient permission',
  'Resource changed concurrently',
  'Database unavailable',
  'Service unavailable',
  'Invalid or missing header',
  'Request failed',
  'Select an authorized directory',
  'Discovery did not succeed',
])

const MESSAGE_PATTERNS: Array<{
  regex: RegExp
  format: (m: RegExpMatchArray, lang: 'zh-CN' | 'en-US') => string
}> = [
  {
    regex: /^Directory '([^']+)' is already bound to (archived |active )?project '([^']+)'$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `目录「${m[1]}」已绑定至${m[2]?.toLowerCase().includes('archived') ? '已归档' : ''}项目「${m[3]}」。`
        : `Directory "${m[1]}" is already bound to ${m[2] ?? ''}project "${m[3]}".`,
  },
  {
    regex: /^Duplicate directory '([^']+)' in registration batch$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `批量接入列表中包含重复目录「${m[1]}」。`
        : `Duplicate directory "${m[1]}" in registration batch.`,
  },
  {
    regex: /^Overlapping directories '([^']+)' and '([^']+)' in registration batch$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `批量接入列表中存在父子重叠目录：「${m[1]}」与「${m[2]}」。`
        : `Overlapping directories "${m[1]}" and "${m[2]}" in registration batch.`,
  },
  {
    regex: /^Sandboxed coding agent exited with status (\d+)$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `沙盒内编码代理异常退出（退出码 ${m[1]}）。`
        : `Sandboxed coding agent exited with status ${m[1]}.`,
  },
  {
    regex: /^Knowledge HTTP endpoint returned (\d+)$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `外部知识源 HTTP 接口返回错误状态码 ${m[1]}。`
        : `Knowledge HTTP endpoint returned HTTP ${m[1]}.`,
  },
  {
    regex: /^Milvus REST HTTP (\d+)$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `Milvus REST 接口返回错误状态码 ${m[1]}。`
        : `Milvus REST endpoint returned HTTP ${m[1]}.`,
  },
  {
    regex: /^MySQL view '([^']+)' was not found or is not accessible$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `未找到 MySQL 视图「${m[1]}」或当前凭据无权访问。`
        : `MySQL view "${m[1]}" was not found or is not accessible.`,
  },
  {
    regex: /^Missing snapshot chunk '([^']+)'$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `缺少源码快照上传分片「${m[1]}」。`
        : `Missing snapshot upload chunk "${m[1]}".`,
  },
  {
    regex: /^Column '([^']+)' is not in filter_columns allowlist$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `筛选列「${m[1]}」不在允许的字段白名单中。`
        : `Column "${m[1]}" is not in the allowed filter columns.`,
  },
  {
    regex: /^Requested path '([^']+)' is not in source allowed_paths$/i,
    format: (m, lang) =>
      lang === 'zh-CN'
        ? `请求的路径「${m[1]}」不在知识源允许访问的路径白名单内。`
        : `Requested path "${m[1]}" is not in the source's allowed paths.`,
  },
]

const SPECIFIC_DETAIL_CODES = new Set([
  'INVALID_LAUNCH_PROFILE',
  'VALIDATION_ERROR',
  'CONFLICT',
  'DEPENDENCY_UNAVAILABLE',
  'UNAUTHENTICATED',
  'UNSAFE_PATH',
  'TOO_LARGE',
  'PAYLOAD_TOO_LARGE',
  'BIND_FAILED',
  'COMMAND_FAILED',
  'PERSISTENCE_FAILED',
  'PERSISTENCE_FAILED_CLEANUP_UNCERTAIN',
  'NOT_FOUND',
  'INVALID_STATE',
  'GATE_BLOCKED',
  'UNSUPPORTED_TEST_METRIC',
  'CLIENT_ERROR',
  'HTTP_ERROR',
  'INTERNAL',
  'INTERNAL_ERROR',
  'DISCOVERY_FAILED',
  'DESKTOP_HOST_ERROR',
  'DIRECTORY_ALREADY_BOUND',
  'DIRECTORY_OVERLAP_CONFLICT',
  'INCOMPLETE_UPLOAD',
  'DISALLOWED_FILTER_COLUMN',
  'DISALLOWED_KNOWLEDGE_PATH',
  'CODING_AGENT_FAILED',
  'KNOWLEDGE_VIEW_NOT_FOUND',
  'KNOWLEDGE_UPSTREAM_ERROR',
  'KNOWLEDGE_UNREACHABLE',
  'DISALLOWED_KNOWLEDGE_ENDPOINT',
  'DISALLOWED_OBSERVABILITY_ENDPOINT',
])

const SHORT_CATEGORY_TITLES: Record<string, BilingualText> = {
  INVALID_LAUNCH_PROFILE: { zh: '服务启动配置无效', en: 'Invalid launch profile' },
  VALIDATION_ERROR: { zh: '参数校验未通过', en: 'Validation failed' },
  CONFLICT: { zh: '操作冲突', en: 'Conflict' },
  DEPENDENCY_UNAVAILABLE: { zh: '依赖服务暂不可用', en: 'Service unavailable' },
  UNAUTHENTICATED: { zh: '身份认证失败', en: 'Authentication failed' },
  UNSAFE_PATH: { zh: '路径未通过安全校验', en: 'Unsafe path' },
  TOO_LARGE: { zh: '内容超出大小限制', en: 'Payload too large' },
  NOT_FOUND: { zh: '资源不存在', en: 'Not found' },
  INVALID_STATE: { zh: '当前状态不支持此操作', en: 'Invalid state' },
  GATE_BLOCKED: { zh: '质量门禁已拦截', en: 'Blocked by quality gate' },
  DISCOVERY_FAILED: { zh: '本地项目发现失败', en: 'Discovery failed' },
  DESKTOP_HOST_ERROR: { zh: '内置桌面宿主机异常', en: 'Desktop host error' },
  INTERNAL: { zh: '服务端内部错误', en: 'Internal server error' },
  INTERNAL_ERROR: { zh: '服务端内部错误', en: 'Internal server error' },
}

function pickLang(entry: BilingualText, lang: 'zh-CN' | 'en-US'): string {
  return lang === 'zh-CN' ? entry.zh : entry.en
}

function sanitizeRawMessage(raw?: string | null): string {
  if (!raw) return ''
  const trimmed = raw.trim()
  if (!trimmed) return ''
  if (/Traceback \(most recent call last\)/i.test(trimmed)) {
    const lines = trimmed.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    const last = lines[lines.length - 1] ?? ''
    const cleaned = last.replace(/^[A-Za-z_][A-Za-z0-9_.]*Error:\s*/, '').trim()
    if (!cleaned || /^[A-Z][A-Z0-9_]{2,}$/.test(cleaned)) return ''
    return cleaned
  }
  return trimmed
}

function lookupCodeText(code: string, lang: 'zh-CN' | 'en-US'): string | null {
  const entry = ERROR_CATALOG[code]
  if (entry) return pickLang(entry, lang)
  const translated = t(code)
  if (translated && translated !== code) return translated
  return null
}

function localizeRawMessage(raw: string, lang: 'zh-CN' | 'en-US'): { text: string; translated: boolean } | null {
  const cleaned = sanitizeRawMessage(raw)
  if (!cleaned) return null
  if (/^[A-Z][A-Z0-9_]{2,}$/.test(cleaned)) {
    const fromCode = lookupCodeText(cleaned, lang)
    return fromCode ? { text: fromCode, translated: true } : null
  }
  const exact = EXACT_MESSAGES[cleaned]
  if (exact) return { text: pickLang(exact, lang), translated: true }
  for (const pat of MESSAGE_PATTERNS) {
    const match = cleaned.match(pat.regex)
    if (match) return { text: pat.format(match, lang), translated: true }
  }
  const fromI18n = t(cleaned)
  if (fromI18n !== cleaned) return { text: fromI18n, translated: true }
  // Already contains CJK characters (e.g., localized frontend ApiError message)
  if (/[\u4e00-\u9fff]/.test(cleaned)) {
    return { text: cleaned, translated: true }
  }
  if (lang === 'en-US') {
    return { text: cleaned, translated: true }
  }
  return { text: cleaned, translated: false }
}

function formatConflictSummary(details?: Record<string, unknown>): string {
  if (!details || !Array.isArray(details.conflicts)) return ''
  const sep = locale.value === 'zh-CN' ? '、' : ', '
  const items = (details.conflicts as Array<{ project_name?: string; project_status?: string; relative_path?: string }>)
    .filter(c => c?.project_name)
    .map(c => {
      const archived = c.project_status === 'ARCHIVED' ? ` (${t('ARCHIVED')})` : ''
      const rel = c.relative_path ? ` [${c.relative_path}]` : ''
      return `${c.project_name}${archived}${rel}`
    })
  if (!items.length) return ''
  const label = locale.value === 'zh-CN' ? '关联冲突项目：' : 'Conflicting projects: '
  return `${label}${items.join(sep)}`
}

interface StructuredValidationItem {
  field?: string
  loc?: Array<string | number>
  message?: string
  msg?: string
  type?: string
}

function formatValidationField(item: StructuredValidationItem): string {
  if (typeof item.field === 'string' && item.field.trim()) {
    return item.field.trim()
  }
  if (!Array.isArray(item.loc) || !item.loc.length) return ''
  const parts = item.loc.map(seg => String(seg)).filter(Boolean)
  if (!parts.length) return ''
  if (parts.length > 1 && ['body', 'query', 'path', 'header', 'cookie'].includes(parts[0])) {
    return parts.slice(1).join('.')
  }
  return parts.join('.')
}

function formatValidationErrors(details?: Record<string, unknown>, lang: 'zh-CN' | 'en-US' = locale.value): string {
  if (!details || !Array.isArray(details.errors) || !details.errors.length) return ''
  const sep = lang === 'zh-CN' ? '；' : '; '
  const colon = lang === 'zh-CN' ? '：' : ': '
  const formatted: string[] = []
  for (const rawItem of details.errors as StructuredValidationItem[]) {
    if (!rawItem || typeof rawItem !== 'object') continue
    const field = formatValidationField(rawItem)
    const rawMsg = typeof rawItem.message === 'string'
      ? rawItem.message.trim()
      : typeof rawItem.msg === 'string'
        ? rawItem.msg.trim()
        : ''
    if (!field && !rawMsg) continue
    const localized = rawMsg ? localizeRawMessage(rawMsg, lang)?.text ?? rawMsg : ''
    if (field && field !== 'body' && localized) {
      formatted.push(`${field}${colon}${localized}`)
    } else if (localized) {
      formatted.push(localized)
    } else if (field) {
      formatted.push(field)
    }
  }
  return formatted.join(sep)
}

export function formatErrorCode(
  code?: string | null,
  rawMessage?: string | null,
  details?: Record<string, unknown>,
  status?: number,
): FormattedError | null {
  const cleanCode = code?.trim() || ''
  const cleanMsg = sanitizeRawMessage(rawMessage)
  if (!cleanCode && !cleanMsg) return null

  const lang = locale.value
  const directCodeText = cleanCode ? lookupCodeText(cleanCode, lang) : null
  const usedHttpFallback = !directCodeText && Boolean(status && status >= 400)
  const codeText =
    directCodeText
    ?? (status && status >= 400 ? lookupCodeText(`HTTP_${status}`, lang) : null)

  const msgResult = cleanMsg ? localizeRawMessage(cleanMsg, lang) : null
  const isBoilerplate = GENERIC_BOILERPLATE.has(cleanMsg)
  const conflicts = formatConflictSummary(details)
  const validationErrors = formatValidationErrors(details, lang)

  let title = ''
  let detail = ''

  if (validationErrors && (cleanCode === 'VALIDATION_ERROR' || status === 422 || !codeText)) {
    const shortTitle = SHORT_CATEGORY_TITLES[cleanCode] ?? SHORT_CATEGORY_TITLES.VALIDATION_ERROR
    title = pickLang(shortTitle, lang)
    detail = validationErrors
  } else if (codeText) {
    title = codeText
    const allowDetail = usedHttpFallback || SPECIFIC_DETAIL_CODES.has(cleanCode)
    if (msgResult && !isBoilerplate && msgResult.text !== codeText && allowDetail) {
      if (msgResult.translated) {
        detail = msgResult.text
      } else {
        // Uncataloged English server detail in zh-CN mode: keep Chinese title prominent and show concise detail line.
        detail = `${t('Details')}: ${msgResult.text}`
      }
      const shortTitle = SHORT_CATEGORY_TITLES[cleanCode]
      if (shortTitle) {
        title = pickLang(shortTitle, lang)
      }
    }
    if (validationErrors) {
      const joiner = lang === 'zh-CN' ? '；' : '; '
      detail = detail ? `${detail}${joiner}${validationErrors}` : validationErrors
    }
  } else if (msgResult) {
    title = msgResult.text
  } else {
    title = pickLang(ERROR_CATALOG.ERROR, lang)
  }

  if (conflicts) {
    const joiner = lang === 'zh-CN' ? '；' : '; '
    detail = detail ? `${detail}${joiner}${conflicts}` : conflicts
  }

  const guidance = resolveErrorGuidance(cleanCode, status, lang)

  return {
    title,
    ...(detail ? { detail } : {}),
    ...(cleanCode ? { code: cleanCode } : {}),
    cause: guidance.cause,
    steps: guidance.steps,
    ...(guidance.quickAction ? { quickAction: guidance.quickAction } : {}),
  }
}

export function formatApiError(error?: ApiError | null): FormattedError | null {
  if (!error) return null
  const formatted = formatErrorCode(error.code, error.message, error.details, error.status)
  if (!formatted) return null
  if (error.correlationId) {
    formatted.correlationId = error.correlationId
  }
  return formatted
}

export function formatFailureReason(reason?: string | null): FormattedError | null {
  if (!reason || !reason.trim()) return null
  const trimmed = reason.trim()
  if (/^[A-Z][A-Z0-9_]{2,}$/.test(trimmed)) {
    return formatErrorCode(trimmed)
  }
  const codePrefix = trimmed.match(/^([A-Z][A-Z0-9_]{2,})\s*[:·-]\s*(.+)$/)
  if (codePrefix) {
    return formatErrorCode(codePrefix[1], codePrefix[2])
  }
  return formatErrorCode(undefined, trimmed)
}
