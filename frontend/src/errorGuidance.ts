/** Structured bilingual root-cause & troubleshooting guidance for platform error codes. */

export interface ErrorQuickAction {
  label: string
  route?: string
  query?: Record<string, string>
  kind?: 'NAVIGATE' | 'REFRESH' | 'GUIDE'
  guideChapter?: 'quickstart' | 'local-dev' | 'eval-gate' | 'ci-mcp' | 'troubleshooting'
}

export interface ErrorGuidanceResolved {
  cause: string
  steps: string[]
  quickAction?: ErrorQuickAction
}

interface BilingualText {
  zh: string
  en: string
}

interface GuidanceEntry {
  cause: BilingualText
  steps: { zh: string[]; en: string[] }
  quickAction?: {
    label: BilingualText
    route?: string
    query?: Record<string, string>
    kind?: 'NAVIGATE' | 'REFRESH' | 'GUIDE'
    guideChapter?: 'quickstart' | 'local-dev' | 'eval-gate' | 'ci-mcp' | 'troubleshooting'
  }
}

const GUIDANCE_CATALOG: Record<string, GuidanceEntry> = {
  PROCESS_EXITED_NONZERO: {
    cause: {
      zh: '目标服务进程在启动或初始化阶段以非零退出码终止，常见原因包括缺少依赖包、Python/Node 运行环境不匹配、外部数据库/中间件未启动、缺少必填环境变量或启动入口错误。',
      en: 'The service process exited with a non-zero status during startup. Common causes include missing packages, wrong Python/Node environment, stopped external dependencies (DB/Redis), missing env vars, or an invalid entrypoint.',
    },
    steps: {
      zh: [
        '点击「查看日志」核对最后几行报错堆栈，确认具体是缺包、缺环境变量还是连接被拒。',
        '若提示缺少依赖，可在目标虚拟环境中安装依赖，或在「配置」中切换到正确的 Python 环境。',
        '若堆栈原因不明确，可直接点击下方「AI 根因诊断」读取脱敏日志分析根因与修复建议。',
      ],
      en: [
        'Open View Logs to inspect the final traceback lines for missing packages, env vars, or connection errors.',
        'Install missing packages in the active virtualenv or switch Python Environment under Configure.',
        'For complex tracebacks, click AI Root-Cause Diagnosis below to analyze redacted logs.',
      ],
    },
  },
  PORT_IN_USE_EXTERNAL: {
    cause: {
      zh: '该服务配置的端口当前正被本机其他进程占用。出于安全边界，平台不会擅自强杀外部进程。',
      en: 'The configured port is currently occupied by another process on this host. By design, the platform never kills external processes.',
    },
    steps: {
      zh: [
        '点击「解决端口冲突」，使用平台推荐的空闲临时端口启动（无需修改代码）。',
        '或者在「配置」中将该服务的默认端口改为其他空闲端口，或手动停止外部占用进程。',
      ],
      en: [
        'Click Resolve Port Conflict to launch on a recommended free temporary port without editing source code.',
        'Or change the permanent port under Configure, or stop the external process manually.',
      ],
    },
  },
  PORT_LEASE_CONFLICT: {
    cause: {
      zh: '工作区内另一个已启动的本地服务已经租用了相同地址和端口。',
      en: 'Another managed local service in this workspace already holds a lease on the same bind address and port.',
    },
    steps: {
      zh: [
        '点击「解决端口冲突」为当前服务分配临时空闲端口，或在「配置」中修改默认端口。',
        '如果冲突服务已不再需要，先将其停止即可自动释放端口租约。',
      ],
      en: [
        'Use Resolve Port Conflict to assign a temporary free port, or change the default port under Configure.',
        'Stop the conflicting service to release its port lease automatically.',
      ],
    },
  },
  LISTENING_PORT_MISMATCH: {
    cause: {
      zh: '服务进程已成功启动，但实际监听的端口与当前配置端口不一致（通常是代码或配置文件内部写死了端口）。',
      en: 'The process started successfully, but is listening on a different port than configured (usually hardcoded in app code or config).',
    },
    steps: {
      zh: [
        '点击卡片上的「改用实测端口并重启」一键将配置同步为进程实际监听的端口。',
        '若希望强制使用目标端口，请检查项目启动代码/配置文件是否忽略了 --port 参数。',
      ],
      en: [
        'Click Use observed port & Restart on the service card to align config with the real listening port.',
        'Or update your app code/config so it honors the --port CLI argument.',
      ],
    },
  },
  HOST_UNAVAILABLE: {
    cause: {
      zh: '本地伴随进程（aof-hostd）当前未在线或命名管道/连接中断，控制面无法下发本地目录或进程指令。',
      en: 'The local companion host (aof-hostd) is offline or disconnected, so local folder and process commands cannot be dispatched.',
    },
    steps: {
      zh: [
        '桌面端请点击顶部刷新或重启应用，内置 0 端口托管进程会自动恢复。',
        'Web 模式下请确认本机已运行 aof-hostd 并在「设置 → 本地主机」检查在线状态。',
      ],
      en: [
        'On Desktop, refresh or restart the app so the built-in 0-port companion recovers automatically.',
        'In Web mode, ensure aof-hostd is running and check status in Settings -> Local Hosts.',
      ],
    },
    quickAction: {
      label: { zh: '前往本地主机设置', en: 'Open Local Hosts Settings' },
      route: '/settings',
      query: { section: 'local-hosts' },
      kind: 'NAVIGATE',
    },
  },
  UNSAFE_ROOT: {
    cause: {
      zh: '出于安全边界，平台禁止授权整个磁盘根目录（如 C:\\、D:\\）或网络共享路径，防止误扫描系统目录。',
      en: 'Drive roots (C:\\, D:\\) and network shares are blocked to prevent scanning OS/system directories.',
    },
    steps: {
      zh: [
        '请选择具体的项目父目录或单个项目子目录（例如 D:\\Work 或 D:\\Projects\\my-app）。',
      ],
      en: [
        'Select a concrete project workspace subfolder (e.g. D:\\Work or D:\\Projects\\my-app) instead of a drive root.',
      ],
    },
  },
  UNSAFE_PATH: {
    cause: {
      zh: '所选路径包含符号链接、挂载点/OneDrive 虚拟重解析点或越界路径片段，已被静态路径沙箱拦截。',
      en: 'The path contains a symlink, reparse point (such as OneDrive virtual folders), or traversal segment blocked by the path jail.',
    },
    steps: {
      zh: [
        '请将项目放到普通本地实体目录（非符号链接/非云盘虚拟目录）后重新选择。',
      ],
      en: [
        'Move or select a regular local physical directory without symlinks or cloud virtual reparse points.',
      ],
    },
  },
  STALE_VERSION: {
    cause: {
      zh: '该资源在您打开页面后已被其他操作或后台状态同步更新，当前提交携带的乐观锁版本号（version_no）已过期。',
      en: 'This resource was modified concurrently after your view loaded, so the submitted optimistic-lock version_no is stale.',
    },
    steps: {
      zh: [
        '点击刷新获取最新状态后，再重新执行刚才的保存或操作。',
      ],
      en: [
        'Refresh to load the latest state, then re-apply your change.',
      ],
    },
    quickAction: {
      label: { zh: '立即刷新页面', en: 'Refresh Now' },
      kind: 'REFRESH',
    },
  },
  AI_MODEL_UNCONFIGURED: {
    cause: {
      zh: '当前工作区尚未配置任何可用的 AI 模型（本地模型或云端模型均为空），无法发起 AI 根因诊断或评估。',
      en: 'No AI model profile (local or cloud) is configured for this workspace yet.',
    },
    steps: {
      zh: [
        '推荐前往「设置 → AI 模型」优先配置本地模型（如 Ollama，地址 http://127.0.0.1:11434/v1，数据完全不出本机）。',
        '若没有本机算力，也可配置云端模型并绑定 API Key 凭据（发送前会自动脱敏并经您确认）。',
      ],
      en: [
        'Open Settings -> Models and configure a local model first (e.g. Ollama at http://127.0.0.1:11434/v1) so data never leaves your PC.',
        'Alternatively, configure a cloud model profile with an encrypted API key credential.',
      ],
    },
    quickAction: {
      label: { zh: '前往配置 AI 模型', en: 'Configure AI Models' },
      route: '/settings',
      query: { section: 'models' },
      kind: 'NAVIGATE',
    },
  },
  CLOUD_CONFIRMATION_REQUIRED: {
    cause: {
      zh: '当前默认模型为外部云端模型。为防止代码或日志在未经同意的情况下外发，需要您先查看脱敏预览并显式确认发送。',
      en: 'The active model is an external cloud endpoint. Explicit user confirmation after reviewing the redacted payload is required before sending.',
    },
    steps: {
      zh: [
        '查看弹窗中的脱敏预览确认不含敏感信息后，点击「确认发送到云端模型」。',
        '若希望完全不出本机，请在「设置 → AI 模型」配置本地 Ollama 模型。',
      ],
      en: [
        'Review the redacted payload preview and click Confirm & Send to Cloud Model.',
        'To keep all data offline, configure a local Ollama profile in Settings -> Models.',
      ],
    },
  },
  EGRESS_DENIED: {
    cause: {
      zh: '当前项目或数据集启用了禁止外发限制（RESTRICTED 或已关闭「允许外部 LLM」），平台已自动阻断向外部云端模型发送数据。',
      en: 'This project or dataset restricts external LLM egress (RESTRICTED or Allow External LLM disabled), so outbound cloud calls are blocked.',
    },
    steps: {
      zh: [
        '推荐在「设置 → AI 模型」配置本地模型（Ollama / vLLM，勾选「本地模型」），本地回环推理不受外发禁令限制。',
        '如确认数据已脱敏且允许外发，请在对应数据集或上下文笔记中调整外发策略。',
      ],
      en: [
        'Configure a local model (Ollama / vLLM with Local Model enabled) in Settings -> Models to run diagnostics offline.',
        'Or update the dataset/context-note external LLM policy if outbound calls are intentionally allowed.',
      ],
    },
    quickAction: {
      label: { zh: '前往配置本地模型', en: 'Configure Local Model' },
      route: '/settings',
      query: { section: 'models' },
      kind: 'NAVIGATE',
    },
  },
  SECRET_FILE_DETECTED: {
    cause: {
      zh: '源码归档中包含真实密钥文件（如 .env、.env.prod、*.pem、*.key 等），平台按安全红线硬拒绝入库。',
      en: 'The source archive contains a secret file (e.g. .env, *.pem, *.key), which is strictly rejected to prevent secret leakage.',
    },
    steps: {
      zh: [
        '从归档中移除真实 .env 及私钥文件（保留 .env.example / .env.sample / .env.template 即可）。',
        '将真实运行密钥通过部署环境的加密「环境变量包（env_bundle）」注入。',
      ],
      en: [
        'Remove real .env and private key files from the archive (template files like .env.example are allowed).',
        'Store real runtime secrets inside the encrypted Deployment Environment env_bundle instead.',
      ],
    },
  },
  HOST_NOT_ALLOWED: {
    cause: {
      zh: '目标私有/内网 Git 主机尚未加入允许列表，被 SSRF 出站安全守卫拦截。',
      en: 'The target private/internal Git host is not on the workspace allowlist and was blocked by SSRF outbound guards.',
    },
    steps: {
      zh: [
        '前往「设置 → Git 与网络」，将该内网域名或主机加入「允许的内网 Git 主机」并保存。',
      ],
      en: [
        'Open Settings -> Git & Network and add the internal Git hostname to Allowed Internal Git Hosts.',
      ],
    },
    quickAction: {
      label: { zh: '前往 Git 与网络设置', en: 'Open Git & Network Settings' },
      route: '/settings',
      query: { section: 'git' },
      kind: 'NAVIGATE',
    },
  },
  VALIDATION_ERROR: {
    cause: {
      zh: '提交的表单字段格式、必填项或枚举值未满足后端契约要求（具体出错字段见上方错误详情）。',
      en: 'One or more submitted fields failed schema validation (see the specific field detail above).',
    },
    steps: {
      zh: [
        '按上方错误详情逐项修正对应字段格式或补齐必填项后重新提交。',
      ],
      en: [
        'Fix the highlighted field format or missing required values noted in the error details above, then submit again.',
      ],
    },
  },
  UNAUTHENTICATED: {
    cause: {
      zh: '当前登录会话已过期、凭证无效或桌面端连接尚未完成鉴权。',
      en: 'Your session expired, credentials are invalid, or authentication is required.',
    },
    steps: {
      zh: [
        '重新登录账号，或在桌面端刷新页面自动续期本地会话。',
      ],
      en: [
        'Sign in again, or refresh the Desktop app to renew your local session.',
      ],
    },
  },
  FORBIDDEN: {
    cause: {
      zh: '当前账号角色（如只读 viewer）或机器令牌权限不足，无法执行该写操作或审批动作。',
      en: 'Your current account role (e.g. viewer) or scoped agent token does not have permission for this action.',
    },
    steps: {
      zh: [
        '请使用具有管理员（admin）或操作员（operator）权限的人类账号登录后重试。',
      ],
      en: [
        'Sign in with a human admin or operator account and retry.',
      ],
    },
  },
  DEPENDENCY_UNAVAILABLE: {
    cause: {
      zh: '所需上游依赖（例如本地模型服务、Jenkins 执行面、数据库或外部知识源）当前未启动、超时或返回不可用。',
      en: 'A required upstream dependency (local LLM, Jenkins CI engine, database, or external knowledge source) is offline or unreachable.',
    },
    steps: {
      zh: [
        '检查对应服务是否已启动（如顶部「CI 执行面」或本地 Ollama 服务），并在设置中测试连接。',
        '确认网络与端口正常后重试当前操作。',
      ],
      en: [
        'Verify that the target service (e.g. CI Engine or local Ollama) is running and test its connection in Settings.',
        'Retry once the dependency is reachable.',
      ],
    },
    quickAction: {
      label: { zh: '前往系统设置检查', en: 'Check System Settings' },
      route: '/settings',
      kind: 'NAVIGATE',
    },
  },
  NETWORK_ERROR: {
    cause: {
      zh: '前端无法与本地控制面通信（进程可能正在重启或网络中断）。',
      en: 'The console could not reach the local control plane (the backend may be restarting or unreachable).',
    },
    steps: {
      zh: [
        '稍等 2–3 秒后点击刷新；若在桌面端持续出现，请重启 AgentOpsFlow 应用。',
      ],
      en: [
        'Wait 2–3 seconds and refresh; on Desktop, restart AgentOpsFlow if the issue persists.',
      ],
    },
    quickAction: {
      label: { zh: '立即刷新', en: 'Refresh' },
      kind: 'REFRESH',
    },
  },
}

function fallbackGuidance(status?: number): GuidanceEntry {
  if (status === 401) return GUIDANCE_CATALOG.UNAUTHENTICATED
  if (status === 403) return GUIDANCE_CATALOG.FORBIDDEN
  if (status === 409) {
    return {
      cause: {
        zh: '当前资源状态与请求操作冲突（例如已存在同名对象、锁被占用、或前置状态尚未满足）。',
        en: 'The request conflicts with the current resource state (duplicate name, active lock, or unmet precondition).',
      },
      steps: {
        zh: [
          '刷新页面核对资源的最新状态，处理占用或前置条件后再重试。',
          '若不确定冲突来源，可点击下方「AI 根因诊断」辅助分析。',
        ],
        en: [
          'Refresh to inspect the latest resource state and resolve any lock or duplicate before retrying.',
          'If unclear, click AI Root-Cause Diagnosis below.',
        ],
      },
    }
  }
  if (status === 422) return GUIDANCE_CATALOG.VALIDATION_ERROR
  if (status === 404) {
    return {
      cause: {
        zh: '目标对象、路径或关联资源在当前工作区中不存在，可能已被删除、归档或路径填写有误。',
        en: 'The requested resource or path does not exist in this workspace (it may have been deleted, archived, or mistyped).',
      },
      steps: {
        zh: [
          '刷新页面核对目标是否仍存在，并检查相关目录/文件相对路径是否拼写正确。',
        ],
        en: [
          'Refresh to verify the resource still exists and check that any relative paths are spelled accurately.',
        ],
      },
    }
  }
  if (status && status >= 500) {
    return {
      cause: {
        zh: '后端控制面或上游依赖在处理该请求时发生内部异常或服务暂不可用。',
        en: 'The control plane or an upstream dependency encountered an internal error while handling this request.',
      },
      steps: {
        zh: [
          '确认相关服务（CI 执行面 / 本地主机 / 模型服务）处于在线状态后重试。',
          '可复制下方关联 ID 与错误信息，或点击「AI 根因诊断」进一步排查。',
        ],
        en: [
          'Verify dependent services (CI Engine / Local Host / Model endpoint) are online and retry.',
          'Copy the Correlation ID and details or use AI Root-Cause Diagnosis below.',
        ],
      },
    }
  }
  return {
    cause: {
      zh: '操作未能按预期完成，通常与当前配置、环境依赖或前置条件未满足有关。',
      en: 'The operation did not complete as expected, usually due to configuration, environment dependencies, or an unmet precondition.',
    },
    steps: {
      zh: [
        '先对照上方错误详情核查相关配置或前置状态。',
        '若仍无法定位，点击下方「AI 根因诊断」或打开「使用指南 → 常见问题排查」。',
      ],
      en: [
        'Review the error details above and verify related configuration or prerequisites.',
        'If still unclear, run AI Root-Cause Diagnosis below or check User Guide -> Troubleshooting FAQ.',
      ],
    },
    quickAction: {
      label: { zh: '打开排查指南', en: 'Open Troubleshooting Guide' },
      kind: 'GUIDE',
      guideChapter: 'troubleshooting',
    },
  }
}

export function resolveErrorGuidance(
  code?: string | null,
  status?: number,
  lang: 'zh-CN' | 'en-US' = 'zh-CN',
): ErrorGuidanceResolved {
  const clean = (code || '').trim().toUpperCase()
  const entry = (clean && GUIDANCE_CATALOG[clean]) || fallbackGuidance(status)
  const key = lang === 'zh-CN' ? 'zh' : 'en'
  return {
    cause: entry.cause[key],
    steps: [...entry.steps[key]],
    ...(entry.quickAction
      ? {
          quickAction: {
            label: entry.quickAction.label[key],
            route: entry.quickAction.route,
            query: entry.quickAction.query,
            kind: entry.quickAction.kind,
            guideChapter: entry.quickAction.guideChapter,
          },
        }
      : {}),
  }
}
