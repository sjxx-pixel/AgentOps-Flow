use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Mutex,
};
use std::time::{Duration, Instant};

use base64::{engine::general_purpose::STANDARD as B64, Engine as _};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::ci_stack::{
    auto_bind_workspace_jenkins, ci_stack_running as docker_ci_stack_running,
    compute_cd_agent_status, preflight_ci_stack, probe_running_ci_services,
    resolve_worker_fetch_binding, start_ci_containers, stop_ci_containers, CiPreflightStatus,
    CiStackResult, DESKTOP_JENKINS_URL, DESKTOP_TRUSTED_CD_AGENT_NAME, DESKTOP_WORKER_FETCH_PORT,
};
use crate::ipc::pipe_request;

const BACKEND_HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(60);
const BACKEND_HANDSHAKE_MAX_LINES: usize = 200;
const CI_STACK_CACHE_TTL: Duration = Duration::from_secs(5);

#[derive(Debug, Clone, Serialize)]
pub struct DesktopStatus {
    pub pipe_path: String,
    pub data_dir: String,
    pub workspace_id: Option<String>,
    pub host_id: Option<String>,
    pub hostd_running: bool,
    pub sidecar_mode: String,
    pub http_url: Option<String>,
    pub ci_stack_running: bool,
    pub cd_agent_running: bool,
    pub desktop_exe: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DesktopBootstrapSession {
    pub workspace_id: String,
    pub access_token: String,
    pub expires_at: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct InstallMcpResult {
    pub client: String,
    pub config_path: String,
    pub pipe_path: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct RegisterHostRootResult {
    pub key: String,
    pub path: String,
    pub hostd_restarted: bool,
}

#[derive(Debug, Clone)]
pub enum SidecarRuntime {
    Bundled {
        sidecar_exe: PathBuf,
    },
    DevPython {
        python_exe: PathBuf,
        backend_dir: PathBuf,
        hostd_dir: PathBuf,
    },
}

impl SidecarRuntime {
    pub fn mode_label(&self) -> &'static str {
        match self {
            Self::Bundled { .. } => "bundled",
            Self::DevPython { .. } => "dev",
        }
    }

    fn build_command(&self, role: &str) -> Command {
        let mut cmd = match self {
            Self::Bundled { sidecar_exe } => {
                let mut cmd = Command::new(sidecar_exe);
                if let Some(dir) = sidecar_exe.parent() {
                    cmd.current_dir(dir);
                }
                cmd.arg(role);
                cmd
            }
            Self::DevPython {
                python_exe,
                backend_dir,
                hostd_dir,
            } => {
                let mut cmd = Command::new(python_exe);
                match role {
                    "hostd" => {
                        cmd.current_dir(hostd_dir)
                            .env("PYTHONPATH", hostd_dir)
                            .arg("-m")
                            .arg("aof_hostd");
                    }
                    "mcp" => {
                        cmd.current_dir(backend_dir)
                            .env("PYTHONPATH", backend_dir)
                            .arg("-m")
                            .arg("app.mcp");
                    }
                    _ => {
                        cmd.current_dir(backend_dir)
                            .env("PYTHONPATH", backend_dir)
                            .arg("-m")
                            .arg("app.desktop_ipc");
                    }
                }
                cmd
            }
        };
        cmd.env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8");
        cmd
    }
}

#[cfg(windows)]
struct Win32Job {
    handle: windows_sys::Win32::Foundation::HANDLE,
}

#[cfg(windows)]
unsafe impl Send for Win32Job {}
#[cfg(windows)]
unsafe impl Sync for Win32Job {}

#[cfg(windows)]
impl Win32Job {
    fn create_kill_on_close() -> Option<Self> {
        use std::mem::size_of;
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                windows_sys::Win32::Foundation::CloseHandle(handle);
                return None;
            }
            Some(Self { handle })
        }
    }

    fn assign(&self, child: &Child) {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;
        unsafe {
            let _ = AssignProcessToJobObject(self.handle, child.as_raw_handle() as _);
        }
    }
}

#[cfg(windows)]
impl Drop for Win32Job {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::Foundation::CloseHandle(self.handle);
        }
    }
}

pub struct BackendManager {
    pub pipe_path: String,
    pub data_dir: PathBuf,
    pub hostd_state_dir: PathBuf,
    pub repo_root: Option<PathBuf>,
    pub runtime: SidecarRuntime,
    pub desktop_exe: Option<PathBuf>,
    pub workspace_id: Mutex<Option<String>>,
    pub host_id: Mutex<Option<String>>,
    worker_fetch_control_token: Mutex<Option<String>>,
    child: Mutex<Option<Child>>,
    hostd_child: Mutex<Option<Child>>,
    hostd_op_lock: Mutex<()>,
    hostd_ready_lock: tokio::sync::Mutex<()>,
    ci_stack_lock: tokio::sync::Mutex<()>,
    ci_stack_running_cache: Mutex<Option<(bool, bool, Instant)>>,
    stopping: AtomicBool,
    #[cfg(windows)]
    job: Option<Win32Job>,
}

pub fn default_data_dir() -> PathBuf {
    if let Ok(override_dir) = std::env::var("AOF_DESKTOP_DATA_DIR") {
        let trimmed = override_dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    #[cfg(windows)]
    {
        dirs::data_local_dir()
            .unwrap_or_else(|| PathBuf::from("."))
            .join("AgentOpsFlow")
    }
    #[cfg(not(windows))]
    {
        dirs::data_local_dir()
            .unwrap_or_else(|| PathBuf::from("."))
            .join("agentopsflow")
    }
}

pub fn default_pipe_path(data_dir: &Path) -> String {
    if let Ok(override_pipe) = std::env::var("AOF_DESKTOP_PIPE") {
        let trimmed = override_pipe.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    let user = std::env::var("USERNAME")
        .or_else(|_| std::env::var("USER"))
        .unwrap_or_else(|_| "local".to_string());
    let mut hasher = Sha256::new();
    hasher.update(format!("agentopsflow:{}", user.to_lowercase()).as_bytes());
    let digest = hex::encode(hasher.finalize());
    let short = &digest[..12];
    #[cfg(windows)]
    {
        let _ = data_dir;
        format!(r"\\.\pipe\agentopsflow-{short}")
    }
    #[cfg(not(windows))]
    {
        let base = std::env::var("XDG_RUNTIME_DIR")
            .map(|d| PathBuf::from(d).join("agentopsflow"))
            .unwrap_or_else(|_| data_dir.join("run"));
        base.join(format!("aof-{short}.sock"))
            .to_string_lossy()
            .to_string()
    }
}

fn hostd_zero_port_endpoint(pipe_path: &str) -> String {
    #[cfg(windows)]
    {
        format!("pipe://{pipe_path}")
    }
    #[cfg(not(windows))]
    {
        format!("unix://{pipe_path}")
    }
}

fn find_repo_root() -> Option<PathBuf> {
    if let Ok(env_root) = std::env::var("AOF_REPO_ROOT") {
        let p = PathBuf::from(env_root);
        if p.join("backend").join("app").join("desktop_ipc.py").is_file() {
            return Some(p);
        }
    }
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.clone());
        for anc in cwd.ancestors().skip(1).take(5) {
            candidates.push(anc.to_path_buf());
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        for anc in exe.ancestors().skip(1).take(6) {
            candidates.push(anc.to_path_buf());
        }
    }
    for cand in candidates {
        if cand.join("backend").join("app").join("desktop_ipc.py").is_file() {
            return Some(cand);
        }
    }
    None
}

fn find_bundled_sidecar(desktop_exe: Option<&Path>) -> Option<PathBuf> {
    if let Ok(explicit) = std::env::var("AOF_SIDECAR_EXE") {
        let p = PathBuf::from(explicit.trim());
        if p.is_file() {
            return Some(p);
        }
    }
    let bin_name = if cfg!(windows) {
        "aof-sidecar.exe"
    } else {
        "aof-sidecar"
    };
    let mut dirs_to_check: Vec<PathBuf> = Vec::new();
    if let Some(exe_dir) = desktop_exe.and_then(|p| p.parent()) {
        dirs_to_check.push(exe_dir.join("resources").join("sidecar"));
        dirs_to_check.push(exe_dir.join("sidecar"));
    }
    if let Ok(cwd) = std::env::current_dir() {
        dirs_to_check.push(cwd.join("resources").join("sidecar"));
        dirs_to_check.push(cwd.join("sidecar"));
    }
    for dir in dirs_to_check {
        let candidate = dir.join(bin_name);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn resolve_sidecar_runtime(
    desktop_exe: Option<&Path>,
    repo_root: Option<&Path>,
) -> SidecarRuntime {
    if let Some(sidecar_exe) = find_bundled_sidecar(desktop_exe) {
        return SidecarRuntime::Bundled { sidecar_exe };
    }
    let backend_dir = repo_root
        .map(|r| r.join("backend"))
        .unwrap_or_else(|| PathBuf::from("backend"));
    let hostd_dir = repo_root
        .map(|r| r.join("hostd"))
        .unwrap_or_else(|| PathBuf::from("hostd"));
    if let Ok(explicit) = std::env::var("AOF_BACKEND_PYTHON") {
        let p = PathBuf::from(explicit);
        if p.is_file() {
            return SidecarRuntime::DevPython {
                python_exe: p,
                backend_dir,
                hostd_dir,
            };
        }
    }
    #[cfg(windows)]
    let venv_py = backend_dir.join(".venv").join("Scripts").join("python.exe");
    #[cfg(not(windows))]
    let venv_py = backend_dir.join(".venv").join("bin").join("python");
    let python_exe = if venv_py.is_file() {
        venv_py
    } else if cfg!(windows) {
        PathBuf::from("python.exe")
    } else {
        PathBuf::from("python3")
    };
    SidecarRuntime::DevPython {
        python_exe,
        backend_dir,
        hostd_dir,
    }
}

fn apply_no_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    {
        let _ = cmd;
    }
}

fn desktop_host_name() -> String {
    let raw = std::env::var("COMPUTERNAME")
        .or_else(|_| std::env::var("HOSTNAME"))
        .unwrap_or_else(|_| "local".to_string());
    let cleaned: String = raw
        .trim()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_' || *c == '.')
        .take(48)
        .collect();
    let base = if cleaned.is_empty() {
        "local".to_string()
    } else {
        cleaned
    };
    format!("{base}-desktop")
}

fn read_ready_handshake<R: Read + Send + 'static>(
    stdout: R,
    timeout: Duration,
    max_lines: usize,
) -> Result<serde_json::Value, String> {
    let (tx, rx) = mpsc::channel::<Result<serde_json::Value, String>>();
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut recent_lines: Vec<String> = Vec::new();
        for _ in 0..max_lines {
            let mut line = String::new();
            match reader.read_line(&mut line) {
                Ok(0) => {
                    let context = if recent_lines.is_empty() {
                        "<no stdout output>".to_string()
                    } else {
                        recent_lines.join(" | ")
                    };
                    let _ = tx.send(Err(format!(
                        "Backend exited before ready handshake: {context}"
                    )));
                    return;
                }
                Err(e) => {
                    let _ = tx.send(Err(format!(
                        "Failed reading backend startup handshake: {e}"
                    )));
                    return;
                }
                Ok(_) => {
                    let trimmed = line.trim().trim_start_matches('\u{feff}');
                    if trimmed.is_empty() {
                        continue;
                    }
                    if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(trimmed) {
                        match parsed.get("status").and_then(|v| v.as_str()) {
                            Some("ready") => {
                                let _ = tx.send(Ok(parsed));
                                // Keep draining stdout so child never blocks on a full pipe.
                                for _ in reader.lines() {}
                                return;
                            }
                            Some("error") => {
                                let _ = tx.send(Err(format!(
                                    "Unexpected backend handshake: {trimmed}"
                                )));
                                return;
                            }
                            _ => {}
                        }
                    }
                    eprintln!("[aof-backend:stdout] {trimmed}");
                    if recent_lines.len() >= 5 {
                        recent_lines.remove(0);
                    }
                    recent_lines.push(trimmed.to_string());
                }
            }
        }
        let context = if recent_lines.is_empty() {
            "<blank lines only>".to_string()
        } else {
            recent_lines.join(" | ")
        };
        let _ = tx.send(Err(format!(
            "Backend exceeded {max_lines} stdout lines without ready handshake: {context}"
        )));
    });

    match rx.recv_timeout(timeout) {
        Ok(result) => result,
        Err(mpsc::RecvTimeoutError::Timeout) => Err(format!(
            "Timed out after {}s waiting for backend ready handshake",
            timeout.as_secs()
        )),
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            Err("Backend stdout reader exited before ready handshake".to_string())
        }
    }
}

impl BackendManager {
    pub fn new() -> Self {
        let data_dir = default_data_dir();
        let hostd_state_dir = data_dir.join("hostd");
        let pipe_path = default_pipe_path(&data_dir);
        let repo_root = find_repo_root();
        let desktop_exe = std::env::current_exe().ok();
        let runtime = resolve_sidecar_runtime(desktop_exe.as_deref(), repo_root.as_deref());
        Self {
            pipe_path,
            data_dir,
            hostd_state_dir,
            repo_root,
            runtime,
            desktop_exe,
            workspace_id: Mutex::new(None),
            host_id: Mutex::new(None),
            worker_fetch_control_token: Mutex::new(None),
            child: Mutex::new(None),
            hostd_child: Mutex::new(None),
            hostd_op_lock: Mutex::new(()),
            hostd_ready_lock: tokio::sync::Mutex::new(()),
            ci_stack_lock: tokio::sync::Mutex::new(()),
            ci_stack_running_cache: Mutex::new(None),
            stopping: AtomicBool::new(false),
            #[cfg(windows)]
            job: Win32Job::create_kill_on_close(),
        }
    }

    pub fn start(&self) -> Result<(), String> {
        let _ = fs::create_dir_all(&self.data_dir);
        let mut cmd = self.runtime.build_command("backend");
        cmd.arg("--data-dir")
            .arg(&self.data_dir)
            .arg("--pipe")
            .arg(&self.pipe_path)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if let Some(exe) = &self.desktop_exe {
            cmd.arg("--desktop-exe").arg(exe);
        }
        apply_no_window(&mut cmd);
        let mut child = cmd.spawn().map_err(|e| {
            format!(
                "Failed to start zero-port backend ({}): {e}",
                self.runtime.mode_label()
            )
        })?;

        #[cfg(windows)]
        if let Some(job) = &self.job {
            job.assign(&child);
        }

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Backend stdout pipe unavailable".to_string())?;
        let stderr = child.stderr.take();
        if let Some(err_stream) = stderr {
            std::thread::spawn(move || {
                let reader = BufReader::new(err_stream);
                for line in reader.lines().map_while(Result::ok) {
                    eprintln!("[aof-backend] {line}");
                }
            });
        }

        // Scan stdout lines (tolerating stray non-JSON startup chatter) until ready handshake.
        let parsed = match read_ready_handshake(
            stdout,
            BACKEND_HANDSHAKE_TIMEOUT,
            BACKEND_HANDSHAKE_MAX_LINES,
        ) {
            Ok(v) => v,
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(err);
            }
        };
        if let Some(ws) = parsed.get("workspace_id").and_then(|v| v.as_str()) {
            *self.workspace_id.lock().unwrap() = Some(ws.to_string());
        }
        if let Some(tok) = parsed
            .get("worker_fetch_control_token")
            .and_then(|v| v.as_str())
        {
            *self.worker_fetch_control_token.lock().unwrap() = Some(tok.to_string());
        }

        *self.child.lock().unwrap() = Some(child);
        Ok(())
    }

    fn stop_hostd_process(&self) {
        let mut guard = self.hostd_child.lock().unwrap();
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    fn start_hostd_process(&self) -> Result<(), String> {
        let mut guard = self.hostd_child.lock().unwrap();
        if let Some(existing) = guard.as_mut() {
            if matches!(existing.try_wait(), Ok(None)) {
                return Ok(());
            }
        }
        let _ = fs::create_dir_all(&self.hostd_state_dir);
        let mut cmd = self.runtime.build_command("hostd");
        cmd.arg("--state-dir")
            .arg(&self.hostd_state_dir)
            .arg("run")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        apply_no_window(&mut cmd);
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed starting built-in aof-hostd: {e}"))?;
        #[cfg(windows)]
        if let Some(job) = &self.job {
            job.assign(&child);
        }
        if let Some(err_stream) = child.stderr.take() {
            std::thread::spawn(move || {
                let reader = BufReader::new(err_stream);
                for line in reader.lines().map_while(Result::ok) {
                    eprintln!("[aof-hostd] {line}");
                }
            });
        }
        *guard = Some(child);
        Ok(())
    }

    fn run_hostd_subcommand(&self, extra_args: &[&str]) -> Result<String, String> {
        let _ = fs::create_dir_all(&self.hostd_state_dir);
        let mut cmd = self.runtime.build_command("hostd");
        cmd.arg("--state-dir")
            .arg(&self.hostd_state_dir)
            .args(extra_args)
            .stdin(Stdio::null());
        apply_no_window(&mut cmd);
        let output = cmd
            .output()
            .map_err(|e| format!("Failed invoking aof-hostd: {e}"))?;
        if !output.status.success() {
            let err_txt = String::from_utf8_lossy(&output.stderr).trim().to_string();
            let out_txt = String::from_utf8_lossy(&output.stdout).trim().to_string();
            let msg = if !err_txt.is_empty() { err_txt } else { out_txt };
            return Err(format!("aof-hostd failed: {msg}"));
        }
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    }

    pub async fn ensure_hostd_ready(&self) -> Result<String, String> {
        self.ensure_hostd_ready_with_auth(None, None).await
    }

    pub async fn ensure_hostd_ready_with_auth(
        &self,
        access_token: Option<String>,
        workspace_id: Option<String>,
    ) -> Result<String, String> {
        if std::env::var("AOF_DESKTOP_DISABLE_HOSTD")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
            .unwrap_or(false)
        {
            return Err("Built-in hostd disabled via AOF_DESKTOP_DISABLE_HOSTD".to_string());
        }

        let _ready_guard = self.hostd_ready_lock.lock().await;

        let provided_auth = access_token
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty())
            .and_then(|tok| {
                let ws = workspace_id
                    .map(|w| w.trim().to_string())
                    .filter(|w| !w.is_empty())
                    .or_else(|| self.workspace_id.lock().unwrap().clone())?;
                Some((tok, ws))
            });
        let auth_pair = match provided_auth {
            Some(pair) => Some(pair),
            None => self
                .bootstrap_session()
                .await
                .ok()
                .map(|s| (s.access_token, s.workspace_id)),
        };

        if let Some((_, ref ws)) = auth_pair {
            let mut ws_guard = self.workspace_id.lock().unwrap();
            if ws_guard.is_none() {
                *ws_guard = Some(ws.clone());
            }
        }

        let endpoint = hostd_zero_port_endpoint(&self.pipe_path);
        let current_ws = auth_pair
            .as_ref()
            .map(|(_, ws)| ws.clone())
            .or_else(|| self.workspace_id.lock().unwrap().clone());
        let state_file = self.hostd_state_dir.join("state.json");
        let existing_host_id: Option<String> = fs::read_to_string(&state_file)
            .ok()
            .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())
            .and_then(|doc| {
                let ws_ok = match current_ws.as_deref() {
                    Some(ws) => doc.get("workspace_id").and_then(|v| v.as_str()) == Some(ws),
                    None => doc
                        .get("workspace_id")
                        .and_then(|v| v.as_str())
                        .map(|s| !s.is_empty())
                        .unwrap_or(false),
                };
                let url_ok = doc.get("control_plane_url").and_then(|v| v.as_str())
                    == Some(endpoint.as_str());
                let has_key = doc
                    .get("device_key_id")
                    .and_then(|v| v.as_str())
                    .map(|s| !s.is_empty())
                    .unwrap_or(false);
                if ws_ok && url_ok && has_key {
                    doc.get("host_id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                } else {
                    None
                }
            });

        let mut active_host_id: Option<String> = None;

        if let Some((token, ws)) = auth_pair {
            let mut auth_headers = HashMap::new();
            auth_headers.insert("Authorization".to_string(), format!("Bearer {token}"));
            auth_headers.insert("X-Workspace-Id".to_string(), ws);

            if let Some(candidate_id) = existing_host_id {
                if let Ok(resp) = pipe_request(
                    &self.pipe_path,
                    "GET".to_string(),
                    "/api/v1/local-workspace/hosts".to_string(),
                    auth_headers.clone(),
                    String::new(),
                )
                .await
                {
                    if resp.status == 200 {
                        if let Ok(raw) = B64.decode(&resp.body_b64) {
                            if let Ok(serde_json::Value::Array(items)) =
                                serde_json::from_slice(&raw)
                            {
                                let still_valid = items.iter().any(|h| {
                                    h.get("id").and_then(|v| v.as_str())
                                        == Some(candidate_id.as_str())
                                        && h.get("status").and_then(|v| v.as_str())
                                            != Some("REVOKED")
                                });
                                if still_valid {
                                    active_host_id = Some(candidate_id);
                                }
                            }
                        }
                    }
                }
            }

            if active_host_id.is_none() {
                let os_family = if cfg!(windows) { "WINDOWS" } else { "LINUX" };
                let body = serde_json::json!({
                    "name": desktop_host_name(),
                    "os_family": os_family,
                });
                let mut post_headers = auth_headers;
                post_headers.insert("Content-Type".to_string(), "application/json".to_string());
                let resp = pipe_request(
                    &self.pipe_path,
                    "POST".to_string(),
                    "/api/v1/local-workspace/hosts/pairing-token".to_string(),
                    post_headers,
                    B64.encode(body.to_string().as_bytes()),
                )
                .await?;
                if resp.status != 201 {
                    return Err(format!(
                        "Failed issuing built-in hostd pairing token (HTTP {})",
                        resp.status
                    ));
                }
                let raw = B64
                    .decode(&resp.body_b64)
                    .map_err(|e| format!("Invalid pairing-token base64: {e}"))?;
                let parsed: serde_json::Value = serde_json::from_slice(&raw)
                    .map_err(|e| format!("Invalid pairing-token JSON: {e}"))?;
                let pairing_token = parsed
                    .get("pairing_token")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| "Missing pairing_token in response".to_string())?
                    .to_string();

                let _guard = self.hostd_op_lock.lock().unwrap();
                self.stop_hostd_process();
                let paired_out = self.run_hostd_subcommand(&[
                    "pair",
                    "--url",
                    &endpoint,
                    "--token",
                    &pairing_token,
                ])?;
                let paired_id = paired_out
                    .lines()
                    .rev()
                    .map(str::trim)
                    .find(|line| !line.is_empty())
                    .ok_or_else(|| "aof-hostd pair returned empty host_id".to_string())?
                    .to_string();
                active_host_id = Some(paired_id);
            }
        } else if let Some(candidate_id) = existing_host_id {
            // User has set a custom password; reuse already-paired built-in hostd credentials directly.
            active_host_id = Some(candidate_id);
        } else {
            return Err("Custom password active and built-in hostd is not yet paired".to_string());
        }

        let host_id =
            active_host_id.ok_or_else(|| "Unable to resolve desktop host_id".to_string())?;
        *self.host_id.lock().unwrap() = Some(host_id.clone());

        let _guard = self.hostd_op_lock.lock().unwrap();
        self.start_hostd_process()?;
        Ok(host_id)
    }

    pub fn register_host_root(
        &self,
        key: &str,
        folder_path: &str,
    ) -> Result<RegisterHostRootResult, String> {
        let key_trimmed = key.trim();
        let path_trimmed = folder_path.trim();
        if key_trimmed.is_empty() || path_trimmed.is_empty() {
            return Err("Both root key and folder path are required".to_string());
        }
        let _guard = self.hostd_op_lock.lock().unwrap();
        self.run_hostd_subcommand(&["root", "add", key_trimmed, path_trimmed])?;
        let hostd_restarted = if !self.hostd_running() {
            self.start_hostd_process()?;
            true
        } else {
            false
        };
        Ok(RegisterHostRootResult {
            key: key_trimmed.to_string(),
            path: path_trimmed.to_string(),
            hostd_restarted,
        })
    }

    pub fn unregister_host_root(&self, key: &str) -> Result<RegisterHostRootResult, String> {
        let key_trimmed = key.trim();
        if key_trimmed.is_empty() {
            return Err("Root key is required".to_string());
        }
        let _guard = self.hostd_op_lock.lock().unwrap();
        self.run_hostd_subcommand(&["root", "remove", key_trimmed])?;
        let hostd_restarted = if !self.hostd_running() {
            self.start_hostd_process()?;
            true
        } else {
            false
        };
        Ok(RegisterHostRootResult {
            key: key_trimmed.to_string(),
            path: String::new(),
            hostd_restarted,
        })
    }

    fn resolved_host_id(&self) -> Option<String> {
        if let Some(id) = self.host_id.lock().unwrap().clone() {
            return Some(id);
        }
        let endpoint = hostd_zero_port_endpoint(&self.pipe_path);
        let current_ws = self.workspace_id.lock().unwrap().clone();
        let state_file = self.hostd_state_dir.join("state.json");
        let parsed = fs::read_to_string(&state_file)
            .ok()
            .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())?;
        let ws_ok = match current_ws.as_deref() {
            Some(ws) => parsed.get("workspace_id").and_then(|v| v.as_str()) == Some(ws),
            None => true,
        };
        if !ws_ok || parsed.get("control_plane_url").and_then(|v| v.as_str()) != Some(endpoint.as_str()) {
            return None;
        }
        let has_key = parsed
            .get("device_key_id")
            .and_then(|v| v.as_str())
            .map(|s| !s.is_empty())
            .unwrap_or(false);
        if !has_key {
            return None;
        }
        parsed
            .get("host_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
    }

    pub fn hostd_running(&self) -> bool {
        let mut guard = self.hostd_child.lock().unwrap();
        match guard.as_mut() {
            Some(child) => matches!(child.try_wait(), Ok(None)),
            None => false,
        }
    }

    pub fn stop(&self) {
        self.stopping.store(true, Ordering::SeqCst);
        self.stop_hostd_process();
        let mut guard = self.child.lock().unwrap();
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    pub async fn bootstrap_session(&self) -> Result<DesktopBootstrapSession, String> {
        let mut ws_id = self.workspace_id.lock().unwrap().clone();
        if ws_id.is_none() {
            let resp = pipe_request(
                &self.pipe_path,
                "GET".to_string(),
                "/api/v1/auth/bootstrap-context".to_string(),
                HashMap::new(),
                String::new(),
            )
            .await?;
            let raw = B64
                .decode(&resp.body_b64)
                .map_err(|e| format!("Invalid bootstrap base64: {e}"))?;
            let val: serde_json::Value =
                serde_json::from_slice(&raw).map_err(|e| format!("Invalid bootstrap JSON: {e}"))?;
            ws_id = val
                .get("single_workspace_id")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string());
            if ws_id.is_some() {
                *self.workspace_id.lock().unwrap() = ws_id.clone();
            }
        }
        let workspace_id = ws_id.ok_or_else(|| "No single workspace found".to_string())?;
        let primary_secret = self
            .data_dir
            .join("keys")
            .join("bootstrap_admin_secret.txt");
        let legacy_nested = self
            .data_dir
            .join("data")
            .join("keys")
            .join("bootstrap_admin_secret.txt");
        let secret_path = if primary_secret.is_file() {
            primary_secret
        } else if legacy_nested.is_file() {
            legacy_nested
        } else {
            self.data_dir.join("bootstrap_admin_secret.txt")
        };
        let password = fs::read_to_string(&secret_path)
            .map_err(|e| format!("Bootstrap secret unavailable ({:?}): {e}", secret_path))?
            .trim()
            .to_string();

        let body = serde_json::json!({
            "subject": "admin",
            "password": password,
        });
        let mut headers = HashMap::new();
        headers.insert("Content-Type".to_string(), "application/json".to_string());
        headers.insert("X-Workspace-Id".to_string(), workspace_id.clone());
        let resp = pipe_request(
            &self.pipe_path,
            "POST".to_string(),
            "/api/v1/auth/login".to_string(),
            headers,
            B64.encode(body.to_string().as_bytes()),
        )
        .await?;
        if resp.status != 200 {
            return Err(format!("Desktop auto-login failed with status {}", resp.status));
        }
        let raw = B64
            .decode(&resp.body_b64)
            .map_err(|e| format!("Invalid login base64: {e}"))?;
        let grant: serde_json::Value =
            serde_json::from_slice(&raw).map_err(|e| format!("Invalid login JSON: {e}"))?;
        Ok(DesktopBootstrapSession {
            workspace_id,
            access_token: grant
                .get("access_token")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "Missing access_token".to_string())?
                .to_string(),
            expires_at: grant
                .get("expires_at")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
        })
    }

    fn set_ci_stack_running_cache(&self, running: bool, cd_agent_running: bool) {
        *self.ci_stack_running_cache.lock().unwrap() =
            Some((running, cd_agent_running, Instant::now()));
    }

    pub fn ci_stack_running_pair(&self) -> (bool, bool) {
        {
            let guard = self.ci_stack_running_cache.lock().unwrap();
            if let Some((cached_running, cached_cd, recorded_at)) = *guard {
                if recorded_at.elapsed() < CI_STACK_CACHE_TTL {
                    return (cached_running, cached_cd);
                }
            }
        }
        let (running, cd_running) = probe_running_ci_services();
        self.set_ci_stack_running_cache(running, cd_running);
        (running, cd_running)
    }

    async fn reconcile_worker_fetch_for_state(&self, ci_running: bool) {
        if self.stopping.load(Ordering::SeqCst) {
            return;
        }
        if ci_running {
            let (bind_host, _) = resolve_worker_fetch_binding();
            if let Err(err) = self.toggle_worker_fetch(true, Some(&bind_host)).await {
                eprintln!("[aof-ci] failed reconciling worker_fetch start: {err}");
            }
        } else if let Err(err) = self.toggle_worker_fetch(false, None).await {
            eprintln!("[aof-ci] failed reconciling worker_fetch stop: {err}");
        }
    }

    pub async fn stop_worker_fetch_best_effort(&self) {
        let _ = self.toggle_worker_fetch(false, None).await;
    }

    pub async fn ci_preflight_and_reconcile(&self) -> Result<CiPreflightStatus, String> {
        let pre = tauri::async_runtime::spawn_blocking(preflight_ci_stack)
            .await
            .map_err(|e| format!("CI preflight task failed: {e}"))?;
        self.set_ci_stack_running_cache(pre.ci_stack_running, pre.cd_agent_running);
        if let Ok(_ci_guard) = self.ci_stack_lock.try_lock() {
            self.reconcile_worker_fetch_for_state(pre.ci_stack_running)
                .await;
        }
        Ok(pre)
    }

    pub async fn reconcile_ci_stack_on_startup(&self) -> Result<CiStackResult, String> {
        self.control_ci_stack("status", None, None, None).await
    }

    async fn toggle_worker_fetch(&self, enable: bool, bind_host: Option<&str>) -> Result<(), String> {
        let token = self
            .worker_fetch_control_token
            .lock()
            .unwrap()
            .clone()
            .ok_or_else(|| "Desktop worker-fetch control token unavailable".to_string())?;
        let mut headers = HashMap::new();
        headers.insert("X-AOF-Desktop-Control-Token".to_string(), token);
        headers.insert("Content-Type".to_string(), "application/json".to_string());
        let (path, body_b64) = if enable {
            let host = bind_host.unwrap_or("127.0.0.1");
            let body = serde_json::json!({
                "host": host,
                "port": DESKTOP_WORKER_FETCH_PORT,
            });
            (
                "/_desktop/worker-fetch/start".to_string(),
                B64.encode(body.to_string().as_bytes()),
            )
        } else {
            ("/_desktop/worker-fetch/stop".to_string(), String::new())
        };
        let resp = pipe_request(&self.pipe_path, "POST".to_string(), path, headers, body_b64).await?;
        if resp.status != 200 {
            return Err(format!(
                "Worker-fetch listener toggle failed (HTTP {})",
                resp.status
            ));
        }
        Ok(())
    }

    async fn start_and_bind_ci_stack(
        &self,
        access_token: Option<String>,
        workspace_id: Option<String>,
        enable_cd: bool,
        is_restart: bool,
    ) -> Result<CiStackResult, String> {
        let (bind_host, container_url) = resolve_worker_fetch_binding();
        self.toggle_worker_fetch(true, Some(&bind_host)).await?;

        let data_dir = self.data_dir.clone();
        let desktop_exe = self.desktop_exe.clone();
        let repo_root = self.repo_root.clone();
        let container_url_for_compose = container_url.clone();
        let start_res = tauri::async_runtime::spawn_blocking(move || {
            start_ci_containers(
                &data_dir,
                desktop_exe.as_deref(),
                repo_root.as_deref(),
                &container_url_for_compose,
                enable_cd,
            )
        })
        .await
        .map_err(|e| format!("CI start task failed: {e}"))?;

        let outcome = match start_res {
            Ok(v) => v,
            Err(err) => {
                let still_running = tauri::async_runtime::spawn_blocking(docker_ci_stack_running)
                    .await
                    .unwrap_or(false);
                if !still_running {
                    let _ = self.toggle_worker_fetch(false, None).await;
                }
                return Err(err);
            }
        };
        if !outcome.running {
            let _ = self.toggle_worker_fetch(false, None).await;
        }
        self.set_ci_stack_running_cache(outcome.running, outcome.cd_agent_running);

        let mut auto_configured = false;
        let mut bind_note = String::new();
        if outcome.healthy {
            let auth_pair = match (access_token, workspace_id) {
                (Some(tok), Some(ws)) if !tok.is_empty() && !ws.is_empty() => Some((tok, ws)),
                _ => self
                    .bootstrap_session()
                    .await
                    .ok()
                    .map(|s| (s.access_token, s.workspace_id)),
            };
            if let Some((tok, ws)) = auth_pair {
                match auto_bind_workspace_jenkins(
                    &self.pipe_path,
                    &tok,
                    &ws,
                    &outcome.jenkins_password,
                )
                .await
                {
                    Ok(()) => auto_configured = true,
                    Err(err) => {
                        bind_note = format!(" (auto-bind skipped: {err})");
                    }
                }
            }
        }

        let verb = if is_restart { "restarted" } else { "started" };
        let cd_note = if enable_cd && outcome.cd_agent_running {
            format!(" with Trusted CD Agent ({DESKTOP_TRUSTED_CD_AGENT_NAME})")
        } else if enable_cd && !outcome.cd_agent_running {
            format!(" (Trusted CD Agent {DESKTOP_TRUSTED_CD_AGENT_NAME} is still starting)")
        } else {
            String::new()
        };
        let message = if outcome.healthy && auto_configured {
            format!(
                "Jenkins CI execution plane {verb}{cd_note} and auto-configured at {DESKTOP_JENKINS_URL}"
            )
        } else if outcome.healthy {
            format!(
                "Jenkins CI execution plane {verb}{cd_note} at {DESKTOP_JENKINS_URL}{bind_note}"
            )
        } else {
            format!(
                "Jenkins CI containers {verb}{cd_note} (still initializing; auto-bind skipped until healthy)"
            )
        };

        let cd_status = compute_cd_agent_status(true, outcome.cd_agent_running, outcome.healthy);
        Ok(CiStackResult {
            running: outcome.running,
            healthy: outcome.healthy,
            auto_configured,
            jenkins_url: DESKTOP_JENKINS_URL.to_string(),
            message,
            cd_agent_running: outcome.cd_agent_running,
            cd_profile_active: outcome.cd_agent_running,
            cd_agent_name: DESKTOP_TRUSTED_CD_AGENT_NAME.to_string(),
            cd_agent_status: cd_status,
        })
    }

    pub async fn control_ci_stack(
        &self,
        action: &str,
        access_token: Option<String>,
        workspace_id: Option<String>,
        enable_cd: Option<bool>,
    ) -> Result<CiStackResult, String> {
        match action {
            "status" => {
                let _ci_guard = self.ci_stack_lock.lock().await;
                let pre = tauri::async_runtime::spawn_blocking(preflight_ci_stack)
                    .await
                    .map_err(|e| format!("CI status check failed: {e}"))?;
                self.set_ci_stack_running_cache(pre.ci_stack_running, pre.cd_agent_running);
                self.reconcile_worker_fetch_for_state(pre.ci_stack_running)
                    .await;
                Ok(CiStackResult {
                    running: pre.ci_stack_running,
                    healthy: pre.jenkins_healthy,
                    auto_configured: false,
                    jenkins_url: pre.jenkins_url,
                    message: pre.detail,
                    cd_agent_running: pre.cd_agent_running,
                    cd_profile_active: pre.cd_profile_active,
                    cd_agent_name: pre.cd_agent_name,
                    cd_agent_status: pre.cd_agent_status,
                })
            }
            "start" => {
                let _ci_guard = self.ci_stack_lock.lock().await;
                self.start_and_bind_ci_stack(
                    access_token,
                    workspace_id,
                    enable_cd.unwrap_or(false),
                    false,
                )
                .await
            }
            "restart" => {
                let _ci_guard = self.ci_stack_lock.lock().await;
                let data_dir = self.data_dir.clone();
                let (still_running, still_cd) =
                    tauri::async_runtime::spawn_blocking(move || stop_ci_containers(&data_dir))
                        .await
                        .map_err(|e| format!("CI restart stop task failed: {e}"))??;
                self.set_ci_stack_running_cache(still_running, still_cd);
                self.start_and_bind_ci_stack(
                    access_token,
                    workspace_id,
                    enable_cd.unwrap_or(false),
                    true,
                )
                .await
            }
            "stop" => {
                let _ci_guard = self.ci_stack_lock.lock().await;
                let data_dir = self.data_dir.clone();
                let (running, cd_agent_running) =
                    tauri::async_runtime::spawn_blocking(move || stop_ci_containers(&data_dir))
                        .await
                        .map_err(|e| format!("CI stop task failed: {e}"))??;
                if !running {
                    let _ = self.toggle_worker_fetch(false, None).await;
                }
                self.set_ci_stack_running_cache(running, cd_agent_running);
                let cd_status = compute_cd_agent_status(true, cd_agent_running, false);
                Ok(CiStackResult {
                    running,
                    healthy: false,
                    auto_configured: false,
                    jenkins_url: DESKTOP_JENKINS_URL.to_string(),
                    message: if running || cd_agent_running {
                        "CI containers are still stopping".to_string()
                    } else {
                        "Jenkins CI execution plane stopped".to_string()
                    },
                    cd_agent_running,
                    cd_profile_active: cd_agent_running,
                    cd_agent_name: DESKTOP_TRUSTED_CD_AGENT_NAME.to_string(),
                    cd_agent_status: cd_status,
                })
            }
            _ => Err(format!("Unsupported CI stack action '{action}'")),
        }
    }

    pub fn install_mcp_config(&self, client: &str, token: &str) -> Result<InstallMcpResult, String> {
        let home = dirs::home_dir().ok_or_else(|| "Cannot resolve user home directory".to_string())?;
        let config_path = match client {
            "antigravity" => home.join(".gemini").join("config").join("mcp_config.json"),
            "cursor" => home.join(".cursor").join("mcp.json"),
            "claude" => {
                #[cfg(windows)]
                {
                    dirs::config_dir()
                        .unwrap_or_else(|| home.join("AppData").join("Roaming"))
                        .join("Claude")
                        .join("claude_desktop_config.json")
                }
                #[cfg(not(windows))]
                {
                    home.join(".config").join("Claude").join("claude_desktop_config.json")
                }
            }
            _ => return Err(format!("Unsupported MCP client '{client}'")),
        };

        self.install_mcp_config_to_path(client, &config_path, token)
    }

    pub fn install_mcp_config_to_path(
        &self,
        client: &str,
        config_path: &Path,
        token: &str,
    ) -> Result<InstallMcpResult, String> {
        if let Some(parent) = config_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating config directory: {e}"))?;
        }
        let mut root_doc: serde_json::Value = if config_path.is_file() {
            let raw = fs::read_to_string(config_path)
                .map_err(|e| format!("Failed reading {:?}: {e}", config_path))?;
            let cleaned = raw.trim_start_matches('\u{feff}');
            if cleaned.trim().is_empty() {
                serde_json::json!({})
            } else {
                let parsed: serde_json::Value = serde_json::from_str(cleaned).map_err(|e| {
                    format!(
                        "Refusing to overwrite malformed JSON in {:?}: {e}",
                        config_path
                    )
                })?;
                if !parsed.is_object() {
                    return Err(format!(
                        "Refusing to overwrite non-object JSON in {:?}",
                        config_path
                    ));
                }
                parsed
            }
        } else {
            serde_json::json!({})
        };
        let servers = root_doc
            .as_object_mut()
            .unwrap()
            .entry("mcpServers")
            .or_insert_with(|| serde_json::json!({}));
        if !servers.is_object() {
            return Err(format!(
                "Existing 'mcpServers' in {:?} is not a JSON object",
                config_path
            ));
        }

        let (command_str, args_val, mut env_obj) = match &self.runtime {
            SidecarRuntime::Bundled { sidecar_exe } => (
                sidecar_exe.to_string_lossy().to_string(),
                serde_json::json!(["mcp", "--pipe", "auto"]),
                serde_json::json!({
                    "AOF_MCP_TOKEN": token,
                    "AOF_MCP_AUTO_START": "1",
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                }),
            ),
            SidecarRuntime::DevPython {
                python_exe,
                backend_dir,
                ..
            } => (
                python_exe.to_string_lossy().to_string(),
                serde_json::json!(["-m", "app.mcp", "--pipe", "auto"]),
                serde_json::json!({
                    "PYTHONPATH": backend_dir.to_string_lossy().to_string(),
                    "AOF_MCP_TOKEN": token,
                    "AOF_MCP_AUTO_START": "1",
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                }),
            ),
        };
        if let Some(exe) = &self.desktop_exe {
            env_obj["AOF_DESKTOP_EXE"] = serde_json::json!(exe.to_string_lossy().to_string());
        }
        servers.as_object_mut().unwrap().insert(
            "agentopsflow".to_string(),
            serde_json::json!({
                "command": command_str,
                "args": args_val,
                "env": env_obj,
            }),
        );
        let serialized = serde_json::to_string_pretty(&root_doc)
            .map_err(|e| format!("Failed serializing MCP config: {e}"))?;
        let tmp_path = config_path.with_extension("json.aof.tmp");
        fs::write(&tmp_path, serialized)
            .map_err(|e| format!("Failed writing temporary config {:?}: {e}", tmp_path))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600));
        }
        if let Err(e) = fs::rename(&tmp_path, config_path) {
            let _ = fs::remove_file(&tmp_path);
            return Err(format!("Failed replacing {:?}: {e}", config_path));
        }

        Ok(InstallMcpResult {
            client: client.to_string(),
            config_path: config_path.to_string_lossy().to_string(),
            pipe_path: self.pipe_path.clone(),
        })
    }

    pub fn status(&self) -> DesktopStatus {
        let (ci_stack_running, cd_agent_running) = self.ci_stack_running_pair();
        let workspace_id = self.workspace_id.lock().unwrap().clone();
        let host_id = self.resolved_host_id();
        let hostd_running = self.hostd_running();
        DesktopStatus {
            pipe_path: self.pipe_path.clone(),
            data_dir: self.data_dir.to_string_lossy().to_string(),
            workspace_id,
            host_id,
            hostd_running,
            sidecar_mode: self.runtime.mode_label().to_string(),
            http_url: None,
            ci_stack_running,
            cd_agent_running,
            desktop_exe: self
                .desktop_exe
                .as_ref()
                .map(|p| p.to_string_lossy().to_string()),
        }
    }
}

impl Drop for BackendManager {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_manager(runtime: SidecarRuntime) -> BackendManager {
        BackendManager {
            pipe_path: r"\\.\pipe\agentopsflow-test".to_string(),
            data_dir: std::env::temp_dir().join("aof-test-data"),
            hostd_state_dir: std::env::temp_dir().join("aof-test-data").join("hostd"),
            repo_root: None,
            runtime,
            desktop_exe: Some(PathBuf::from(r"C:\workspace\agentopsflow\AgentOpsFlow.exe")),
            workspace_id: Mutex::new(None),
            host_id: Mutex::new(None),
            worker_fetch_control_token: Mutex::new(None),
            child: Mutex::new(None),
            hostd_child: Mutex::new(None),
            hostd_op_lock: Mutex::new(()),
            hostd_ready_lock: tokio::sync::Mutex::new(()),
            ci_stack_lock: tokio::sync::Mutex::new(()),
            ci_stack_running_cache: Mutex::new(None),
            stopping: AtomicBool::new(false),
            #[cfg(windows)]
            job: None,
        }
    }

    #[test]
    fn install_mcp_config_preserves_existing_servers_dev_mode() {
        let mgr = test_manager(SidecarRuntime::DevPython {
            python_exe: PathBuf::from(r"C:\workspace\agentopsflow\backend\.venv\Scripts\python.exe"),
            backend_dir: PathBuf::from(r"C:\workspace\agentopsflow\backend"),
            hostd_dir: PathBuf::from(r"C:\workspace\agentopsflow\hostd"),
        });
        let dir = std::env::temp_dir().join(format!("aof-mcp-merge-{}", std::process::id()));
        let cfg = dir.join("mcp_config.json");
        let _ = fs::create_dir_all(&dir);
        fs::write(
            &cfg,
            r#"{"mcpServers":{"existing":{"command":"npx","args":["demo"]}},"other":true}"#,
        )
        .unwrap();

        let res = mgr
            .install_mcp_config_to_path("antigravity", &cfg, "aof_tok_unit_test")
            .expect("merge should succeed");
        assert_eq!(res.client, "antigravity");

        let parsed: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&cfg).unwrap()).unwrap();
        assert_eq!(parsed["other"], serde_json::json!(true));
        assert_eq!(parsed["mcpServers"]["existing"]["command"], "npx");
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["args"],
            serde_json::json!(["-m", "app.mcp", "--pipe", "auto"])
        );
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["env"]["AOF_MCP_TOKEN"],
            "aof_tok_unit_test"
        );
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["env"]["AOF_MCP_AUTO_START"],
            "1"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn install_mcp_config_uses_bundled_sidecar_without_python() {
        let mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        let dir = std::env::temp_dir().join(format!("aof-mcp-bundled-{}", std::process::id()));
        let cfg = dir.join("mcp_config.json");
        let _ = fs::create_dir_all(&dir);

        mgr.install_mcp_config_to_path("claude", &cfg, "aof_tok_bundled")
            .expect("bundled install should succeed");
        let parsed: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&cfg).unwrap()).unwrap();
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["command"],
            r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"
        );
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["args"],
            serde_json::json!(["mcp", "--pipe", "auto"])
        );
        assert!(parsed["mcpServers"]["agentopsflow"]["env"]
            .get("PYTHONPATH")
            .is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn install_mcp_config_rejects_malformed_json_without_overwriting() {
        let mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        let dir = std::env::temp_dir().join(format!("aof-mcp-bad-{}", std::process::id()));
        let cfg = dir.join("mcp_config.json");
        let _ = fs::create_dir_all(&dir);
        let broken = "{ not valid json";
        fs::write(&cfg, broken).unwrap();

        let err = mgr
            .install_mcp_config_to_path("cursor", &cfg, "aof_tok_unit_test")
            .expect_err("malformed json must fail closed");
        assert!(err.contains("Refusing to overwrite malformed JSON"));
        assert_eq!(fs::read_to_string(&cfg).unwrap(), broken);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn host_root_commands_reject_blank_arguments() {
        let mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        assert!(mgr.register_host_root("  ", r"D:\Work").is_err());
        assert!(mgr.register_host_root("work", "  ").is_err());
        assert!(mgr.unregister_host_root("  ").is_err());
    }

    #[test]
    fn status_falls_back_to_matching_hostd_state_json_host_id() {
        let dir = std::env::temp_dir().join(format!("aof-hostid-fallback-{}", std::process::id()));
        let hostd_dir = dir.join("hostd");
        let _ = fs::create_dir_all(&hostd_dir);
        let pipe = r"\\.\pipe\agentopsflow-test";
        let endpoint = hostd_zero_port_endpoint(pipe);
        fs::write(
            hostd_dir.join("state.json"),
            serde_json::json!({
                "control_plane_url": endpoint,
                "device_key_id": "dk-1",
                "host_id": "host-from-state"
            })
            .to_string(),
        )
        .unwrap();

        let mut mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        mgr.hostd_state_dir = hostd_dir;
        assert_eq!(mgr.resolved_host_id().as_deref(), Some("host-from-state"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn build_command_injects_utf8_env_for_bundled_and_dev_python() {
        let runtimes = [
            SidecarRuntime::Bundled {
                sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
            },
            SidecarRuntime::DevPython {
                python_exe: PathBuf::from(r"C:\workspace\agentopsflow\backend\.venv\Scripts\python.exe"),
                backend_dir: PathBuf::from(r"C:\workspace\agentopsflow\backend"),
                hostd_dir: PathBuf::from(r"C:\workspace\agentopsflow\hostd"),
            },
        ];
        for rt in &runtimes {
            for role in ["backend", "hostd", "mcp"] {
                let cmd = rt.build_command(role);
                let envs: HashMap<String, String> = cmd
                    .get_envs()
                    .filter_map(|(k, v)| {
                        Some((
                            k.to_string_lossy().to_string(),
                            v?.to_string_lossy().to_string(),
                        ))
                    })
                    .collect();
                assert_eq!(envs.get("PYTHONUTF8").map(String::as_str), Some("1"));
                assert_eq!(
                    envs.get("PYTHONIOENCODING").map(String::as_str),
                    Some("utf-8")
                );
            }
        }
    }

    #[test]
    fn install_mcp_config_strips_utf8_bom_and_injects_utf8_env() {
        let mgr_bundled = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        let dir = std::env::temp_dir().join(format!("aof-mcp-bom-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);

        // Existing valid JSON prefixed by UTF-8 BOM (\u{feff}).
        let cfg = dir.join("mcp_bom.json");
        fs::write(
            &cfg,
            "\u{feff}{\"mcpServers\":{\"other\":{\"command\":\"node\"}},\"keep\":42}",
        )
        .unwrap();

        mgr_bundled
            .install_mcp_config_to_path("antigravity", &cfg, "aof_tok_bom")
            .expect("UTF-8 BOM config should parse and merge cleanly");

        let parsed: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&cfg).unwrap()).unwrap();
        assert_eq!(parsed["keep"], serde_json::json!(42));
        assert_eq!(parsed["mcpServers"]["other"]["command"], "node");
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["env"]["PYTHONUTF8"],
            "1"
        );
        assert_eq!(
            parsed["mcpServers"]["agentopsflow"]["env"]["PYTHONIOENCODING"],
            "utf-8"
        );

        // BOM-only empty file should also be accepted cleanly.
        let cfg_empty_bom = dir.join("mcp_empty_bom.json");
        fs::write(&cfg_empty_bom, "\u{feff}   \r\n").unwrap();
        let mgr_dev = test_manager(SidecarRuntime::DevPython {
            python_exe: PathBuf::from(r"C:\workspace\agentopsflow\backend\.venv\Scripts\python.exe"),
            backend_dir: PathBuf::from(r"C:\workspace\agentopsflow\backend"),
            hostd_dir: PathBuf::from(r"C:\workspace\agentopsflow\hostd"),
        });
        mgr_dev
            .install_mcp_config_to_path("cursor", &cfg_empty_bom, "aof_tok_dev")
            .expect("BOM-only file should initialize cleanly");
        let parsed_dev: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&cfg_empty_bom).unwrap()).unwrap();
        assert_eq!(
            parsed_dev["mcpServers"]["agentopsflow"]["env"]["PYTHONUTF8"],
            "1"
        );
        assert_eq!(
            parsed_dev["mcpServers"]["agentopsflow"]["env"]["PYTHONIOENCODING"],
            "utf-8"
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn read_ready_handshake_tolerates_stray_stdout_lines() {
        let stream = std::io::Cursor::new(
            b"UserWarning: initializing\n\n{\"info\":\"warming up\"}\n\xEF\xBB\xBF{\"status\":\"ready\",\"workspace_id\":\"ws-stray\"}\nextra trailing line\n"
                .to_vec(),
        );
        let parsed = read_ready_handshake(stream, Duration::from_secs(2), 20)
            .expect("stray stdout lines before ready should be tolerated");
        assert_eq!(parsed["status"], "ready");
        assert_eq!(parsed["workspace_id"], "ws-stray");
    }

    #[test]
    fn read_ready_handshake_fails_on_eof_error_or_line_limit() {
        let eof_stream = std::io::Cursor::new(b"booting...\ncrashed\n".to_vec());
        let err = read_ready_handshake(eof_stream, Duration::from_secs(2), 10)
            .expect_err("EOF without ready must fail");
        assert!(err.contains("exited before ready handshake"));
        assert!(err.contains("crashed"));

        let error_json =
            std::io::Cursor::new(b"{\"status\":\"error\",\"message\":\"db locked\"}\n".to_vec());
        let err = read_ready_handshake(error_json, Duration::from_secs(2), 10)
            .expect_err("status=error must fail fast");
        assert!(err.contains("Unexpected backend handshake"));

        let flood = std::io::Cursor::new("noise\n".repeat(15).into_bytes());
        let err = read_ready_handshake(flood, Duration::from_secs(2), 5)
            .expect_err("exceeding max_lines must fail");
        assert!(err.contains("exceeded 5 stdout lines"));
    }

    #[test]
    fn read_ready_handshake_times_out_when_stalled() {
        struct StalledReader {
            release: mpsc::Receiver<()>,
        }
        impl Read for StalledReader {
            fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
                let _ = self.release.recv_timeout(Duration::from_secs(2));
                Ok(0)
            }
        }
        let (tx, rx) = mpsc::channel();
        let err = read_ready_handshake(StalledReader { release: rx }, Duration::from_millis(80), 10)
            .expect_err("stalled stdout must time out");
        let _ = tx.send(());
        assert!(err.contains("Timed out"));
    }

    #[test]
    fn ci_stack_running_cache_returns_cached_value_within_ttl() {
        let mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        mgr.set_ci_stack_running_cache(true, true);
        assert_eq!(mgr.ci_stack_running_pair(), (true, true));
        let st = mgr.status();
        assert!(st.ci_stack_running);
        assert!(st.cd_agent_running);

        mgr.set_ci_stack_running_cache(true, false);
        assert_eq!(mgr.ci_stack_running_pair(), (true, false));

        mgr.set_ci_stack_running_cache(false, false);
        assert_eq!(mgr.ci_stack_running_pair(), (false, false));
    }

    #[test]
    fn control_ci_stack_rejects_unsupported_action() {
        let mgr = test_manager(SidecarRuntime::Bundled {
            sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
        });
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("build tokio runtime");
        let err = rt
            .block_on(mgr.control_ci_stack("invalid_op", None, None, None))
            .expect_err("unknown action must fail");
        assert!(err.contains("Unsupported CI stack action"));
    }

    #[cfg(windows)]
    #[test]
    fn reconcile_worker_fetch_sends_start_stop_and_respects_shutdown_flag() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::windows::named_pipe::ServerOptions;

        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("build tokio runtime");

        rt.block_on(async {
            let pipe_name = format!(
                r"\\.\pipe\agentopsflow-test-wf-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos()
            );

            async fn serve_one(pipe_name: &str) -> serde_json::Value {
                let mut server = ServerOptions::new()
                    .create(pipe_name)
                    .expect("create mock named pipe");
                server.connect().await.expect("connect mock named pipe");
                let mut len_buf = [0u8; 4];
                server.read_exact(&mut len_buf).await.expect("read req len");
                let len = u32::from_be_bytes(len_buf) as usize;
                let mut req_bytes = vec![0u8; len];
                server.read_exact(&mut req_bytes).await.expect("read req");
                let req: serde_json::Value =
                    serde_json::from_slice(&req_bytes).expect("parse req json");

                let resp = serde_json::json!({
                    "status": 200,
                    "headers": { "content-type": "application/json" },
                    "body_b64": B64.encode(b"{\"running\":true}"),
                });
                let raw = serde_json::to_vec(&resp).expect("serialize resp");
                server
                    .write_all(&(raw.len() as u32).to_be_bytes())
                    .await
                    .expect("write resp len");
                server.write_all(&raw).await.expect("write resp");
                server.flush().await.expect("flush resp");
                req
            }

            let mut mgr = test_manager(SidecarRuntime::Bundled {
                sidecar_exe: PathBuf::from(r"C:\Program Files\AgentOpsFlow\sidecar\aof-sidecar.exe"),
            });
            mgr.pipe_path = pipe_name.clone();
            *mgr.worker_fetch_control_token.lock().unwrap() = Some("ctrl-tok-test".to_string());

            // 1. Reconcile running=true -> starts worker_fetch on 127.0.0.1:18099
            let pipe_for_start = pipe_name.clone();
            let srv_start = tokio::spawn(async move { serve_one(&pipe_for_start).await });
            tokio::time::sleep(Duration::from_millis(25)).await;
            mgr.reconcile_worker_fetch_for_state(true).await;
            let req_start = srv_start.await.expect("join start server");
            assert_eq!(req_start["method"], "POST");
            assert_eq!(req_start["path"], "/_desktop/worker-fetch/start");
            assert_eq!(
                req_start["headers"]["X-AOF-Desktop-Control-Token"],
                "ctrl-tok-test"
            );
            let body_raw = B64
                .decode(req_start["body_b64"].as_str().unwrap())
                .expect("decode start body");
            let body_json: serde_json::Value =
                serde_json::from_slice(&body_raw).expect("parse start body");
            assert_eq!(body_json["host"], "127.0.0.1");
            assert_eq!(body_json["port"], DESKTOP_WORKER_FETCH_PORT);

            // 2. Reconcile running=false -> stops worker_fetch
            let pipe_for_stop = pipe_name.clone();
            let srv_stop = tokio::spawn(async move { serve_one(&pipe_for_stop).await });
            tokio::time::sleep(Duration::from_millis(25)).await;
            mgr.reconcile_worker_fetch_for_state(false).await;
            let req_stop = srv_stop.await.expect("join stop server");
            assert_eq!(req_stop["method"], "POST");
            assert_eq!(req_stop["path"], "/_desktop/worker-fetch/stop");

            // 3. Shutdown best-effort stop sends /_desktop/worker-fetch/stop
            let pipe_for_quit = pipe_name.clone();
            let srv_quit = tokio::spawn(async move { serve_one(&pipe_for_quit).await });
            tokio::time::sleep(Duration::from_millis(25)).await;
            mgr.stop_worker_fetch_best_effort().await;
            let req_quit = srv_quit.await.expect("join quit server");
            assert_eq!(req_quit["path"], "/_desktop/worker-fetch/stop");

            // 4. Once stopping=true, reconcile_worker_fetch_for_state is a no-op (no pipe dial)
            mgr.stopping.store(true, Ordering::SeqCst);
            mgr.pipe_path = r"\\.\pipe\aof-nonexistent-should-not-dial".to_string();
            mgr.reconcile_worker_fetch_for_state(true).await;
        });
    }
}
