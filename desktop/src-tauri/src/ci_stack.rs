use std::collections::HashMap;
use std::fs;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use base64::{engine::general_purpose::STANDARD as B64, Engine as _};
use serde::Serialize;

use crate::ipc::pipe_request;

pub const DESKTOP_CI_PROJECT: &str = "agentopsflow-desktop-ci";
pub const DESKTOP_JENKINS_PORT: &str = "18080";
pub const DESKTOP_JENKINS_URL: &str = "http://127.0.0.1:18080";
pub const DESKTOP_JENKINS_USER: &str = "aof_jenkins_admin";
pub const DESKTOP_JENKINS_CRED_NAME: &str = "Desktop Built-in Jenkins";
pub const DESKTOP_WORKER_FETCH_PORT: u16 = 18099;
pub const DESKTOP_TRUSTED_CD_AGENT_NAME: &str = "trusted-cd-1";
pub const DESKTOP_TRUSTED_CD_SERVICE: &str = "jenkins-agent-trusted";

#[derive(Debug, Clone, Serialize)]
pub struct CiPreflightStatus {
    pub docker_installed: bool,
    pub docker_version: Option<String>,
    pub docker_running: bool,
    pub docker_desktop_exe: Option<String>,
    pub winget_available: bool,
    pub ci_stack_running: bool,
    pub jenkins_healthy: bool,
    pub jenkins_url: String,
    pub state: String,
    pub detail: String,
    pub cd_agent_running: bool,
    pub cd_profile_active: bool,
    pub cd_agent_name: String,
    pub cd_agent_status: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct CiStackResult {
    pub running: bool,
    pub healthy: bool,
    pub auto_configured: bool,
    pub jenkins_url: String,
    pub message: String,
    pub cd_agent_running: bool,
    pub cd_profile_active: bool,
    pub cd_agent_name: String,
    pub cd_agent_status: String,
}

#[derive(Debug, Clone)]
pub struct CiStartOutcome {
    pub running: bool,
    pub healthy: bool,
    pub cd_agent_running: bool,
    pub jenkins_password: String,
}

pub fn compute_cd_agent_status(
    docker_running: bool,
    cd_agent_running: bool,
    jenkins_healthy: bool,
) -> String {
    if !docker_running {
        "UNAVAILABLE".to_string()
    } else if cd_agent_running && jenkins_healthy {
        "RUNNING".to_string()
    } else if cd_agent_running {
        "STARTING".to_string()
    } else {
        "STOPPED".to_string()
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

pub fn find_docker_desktop_exe() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        let mut candidates = Vec::new();
        if let Ok(pf) = std::env::var("ProgramFiles") {
            candidates.push(PathBuf::from(pf).join("Docker").join("Docker").join("Docker Desktop.exe"));
        }
        candidates.push(PathBuf::from(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"));
        if let Ok(la) = std::env::var("LOCALAPPDATA") {
            candidates.push(PathBuf::from(la).join("Docker").join("Docker Desktop.exe"));
        }
        candidates.into_iter().find(|p| p.is_file())
    }
    #[cfg(not(windows))]
    {
        None
    }
}

fn probe_command_stdout(program: &str, args: &[&str]) -> Option<String> {
    let mut cmd = Command::new(program);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    apply_no_window(&mut cmd);
    let mut child = cmd.spawn().ok()?;
    let stdout = child.stdout.take();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut out) = stdout {
            let _ = out.read_to_end(&mut buf);
        }
        buf
    });
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let raw = reader.join().unwrap_or_default();
                if !status.success() {
                    return None;
                }
                return Some(String::from_utf8_lossy(&raw).trim().to_string());
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = reader.join();
                    return None;
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader.join();
                return None;
            }
        }
    }
}

pub fn jenkins_http_ready(addr: &str) -> bool {
    let Ok(sock_addr) = addr.parse::<SocketAddr>() else {
        return false;
    };
    let Ok(mut stream) = TcpStream::connect_timeout(&sock_addr, Duration::from_secs(2)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    let req = format!("HEAD /login HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n");
    if stream.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = [0u8; 64];
    let Ok(n) = stream.read(&mut buf) else {
        return false;
    };
    if n == 0 {
        return false;
    }
    let head = String::from_utf8_lossy(&buf[..n]);
    head.split_whitespace()
        .nth(1)
        .and_then(|code| code.parse::<u16>().ok())
        .map(|code| code < 500)
        .unwrap_or(false)
}

fn parse_compose_services_from_labels(raw: &str) -> Vec<String> {
    let mut services = Vec::new();
    for line in raw.lines() {
        for part in line.split(',') {
            if let Some(svc) = part.trim().strip_prefix("com.docker.compose.service=") {
                let svc_trimmed = svc.trim();
                if !svc_trimmed.is_empty() {
                    services.push(svc_trimmed.to_string());
                }
            }
        }
    }
    services
}

pub fn probe_running_ci_services() -> (bool, bool) {
    let Some(raw) = probe_command_stdout(
        "docker",
        &[
            "ps",
            "--filter",
            &format!("label=com.docker.compose.project={DESKTOP_CI_PROJECT}"),
            "--filter",
            "status=running",
            "--format",
            "{{.Labels}}",
        ],
    ) else {
        return (false, false);
    };
    let services = parse_compose_services_from_labels(&raw);
    let controller_running = services.iter().any(|s| s == "jenkins-controller");
    let cd_running = services.iter().any(|s| s == DESKTOP_TRUSTED_CD_SERVICE);
    (controller_running, cd_running)
}

pub fn ci_stack_running() -> bool {
    probe_running_ci_services().0
}

fn controller_health_status() -> Option<String> {
    let names = probe_command_stdout(
        "docker",
        &[
            "ps",
            "--filter",
            &format!("label=com.docker.compose.project={DESKTOP_CI_PROJECT}"),
            "--filter",
            "label=com.docker.compose.service=jenkins-controller",
            "--filter",
            "status=running",
            "--format",
            "{{.Names}}",
        ],
    )?;
    let container = names.lines().next()?.trim();
    if container.is_empty() {
        return None;
    }
    probe_command_stdout(
        "docker",
        &["inspect", "--format", "{{.State.Health.Status}}", container],
    )
}

pub fn preflight_ci_stack() -> CiPreflightStatus {
    let docker_version = probe_command_stdout("docker", &["--version"]);
    let docker_installed = docker_version.is_some();
    let docker_desktop_exe = find_docker_desktop_exe().map(|p| p.to_string_lossy().to_string());

    if !docker_installed {
        let winget_available =
            cfg!(windows) && probe_command_stdout("winget", &["--version"]).is_some();
        return CiPreflightStatus {
            docker_installed: false,
            docker_version: None,
            docker_running: false,
            docker_desktop_exe,
            winget_available,
            ci_stack_running: false,
            jenkins_healthy: false,
            jenkins_url: DESKTOP_JENKINS_URL.to_string(),
            state: "NO_DOCKER".to_string(),
            detail: "Docker Desktop is not installed. Install Docker Desktop to run isolated Jenkins CI & container delivery.".to_string(),
            cd_agent_running: false,
            cd_profile_active: false,
            cd_agent_name: DESKTOP_TRUSTED_CD_AGENT_NAME.to_string(),
            cd_agent_status: compute_cd_agent_status(false, false, false),
        };
    }

    let docker_running = probe_command_stdout("docker", &["info", "--format", "{{.ServerVersion}}"]).is_some();
    if !docker_running {
        return CiPreflightStatus {
            docker_installed: true,
            docker_version,
            docker_running: false,
            docker_desktop_exe,
            winget_available: false,
            ci_stack_running: false,
            jenkins_healthy: false,
            jenkins_url: DESKTOP_JENKINS_URL.to_string(),
            state: "DOCKER_STOPPED".to_string(),
            detail: "Docker is installed, but the Docker engine is not running yet.".to_string(),
            cd_agent_running: false,
            cd_profile_active: false,
            cd_agent_name: DESKTOP_TRUSTED_CD_AGENT_NAME.to_string(),
            cd_agent_status: compute_cd_agent_status(false, false, false),
        };
    }

    let (running, cd_running) = probe_running_ci_services();
    let http_ok = running && jenkins_http_ready("127.0.0.1:18080");
    let healthy = running
        && http_ok
        && matches!(
            controller_health_status().as_deref(),
            Some("healthy") | None
        );
    let cd_status = compute_cd_agent_status(true, cd_running, healthy);

    let (state, detail) = if healthy {
        (
            "RUNNING_HEALTHY".to_string(),
            format!("Built-in Jenkins CI execution plane is healthy at {DESKTOP_JENKINS_URL}."),
        )
    } else if running {
        (
            "RUNNING_UNHEALTHY".to_string(),
            "Jenkins CI containers are starting up; waiting for health check...".to_string(),
        )
    } else {
        (
            "READY_TO_START".to_string(),
            "Docker engine is ready. Click Start to launch the built-in zero-executor Jenkins CI stack.".to_string(),
        )
    };

    CiPreflightStatus {
        docker_installed: true,
        docker_version,
        docker_running: true,
        docker_desktop_exe,
        winget_available: false,
        ci_stack_running: running,
        jenkins_healthy: healthy,
        jenkins_url: DESKTOP_JENKINS_URL.to_string(),
        state,
        detail,
        cd_agent_running: cd_running,
        cd_profile_active: cd_running,
        cd_agent_name: DESKTOP_TRUSTED_CD_AGENT_NAME.to_string(),
        cd_agent_status: cd_status,
    }
}

pub fn ensure_jenkins_password(data_dir: &Path) -> Result<String, String> {
    let keys_dir = data_dir.join("keys");
    fs::create_dir_all(&keys_dir)
        .map_err(|e| format!("Failed creating keys directory {:?}: {e}", keys_dir))?;
    let secret_path = keys_dir.join("jenkins_admin_secret.txt");
    if secret_path.is_file() {
        let existing = fs::read_to_string(&secret_path)
            .map_err(|e| format!("Failed reading {:?}: {e}", secret_path))?;
        let trimmed = existing.trim();
        if trimmed.len() >= 16 {
            return Ok(trimmed.to_string());
        }
    }
    let mut raw = [0u8; 24];
    getrandom::fill(&mut raw)
        .map_err(|e| format!("OS random generator failed for Jenkins secret: {e}"))?;
    let generated = hex::encode(raw);
    let tmp_path = secret_path.with_extension("txt.tmp");
    fs::write(&tmp_path, &generated)
        .map_err(|e| format!("Failed writing temporary Jenkins secret: {e}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600));
    }
    fs::rename(&tmp_path, &secret_path)
        .map_err(|e| format!("Failed finalizing {:?}: {e}", secret_path))?;
    Ok(generated)
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> Result<(), String> {
    fs::create_dir_all(dst).map_err(|e| format!("Failed creating {:?}: {e}", dst))?;
    for entry in fs::read_dir(src).map_err(|e| format!("Failed reading {:?}: {e}", src))? {
        let entry = entry.map_err(|e| format!("Failed reading dir entry: {e}"))?;
        let path = entry.path();
        let target = dst.join(entry.file_name());
        if path.is_dir() {
            copy_dir_recursive(&path, &target)?;
        } else {
            fs::copy(&path, &target)
                .map_err(|e| format!("Failed copying {:?} -> {:?}: {e}", path, target))?;
        }
    }
    Ok(())
}

fn find_ci_stack_sources(
    desktop_exe: Option<&Path>,
    repo_root: Option<&Path>,
) -> Option<(PathBuf, PathBuf)> {
    let mut bundled_dirs = Vec::new();
    if let Some(exe_dir) = desktop_exe.and_then(|p| p.parent()) {
        bundled_dirs.push(exe_dir.join("resources").join("ci-stack"));
        bundled_dirs.push(exe_dir.join("ci-stack"));
    }
    for dir in bundled_dirs {
        let compose = dir.join("ci-compose.yml");
        let jenkins = dir.join("jenkins");
        if compose.is_file() && jenkins.join("controller").join("Dockerfile").is_file() {
            return Some((compose, jenkins));
        }
    }
    if let Some(root) = repo_root {
        let compose = root
            .join("desktop")
            .join("src-tauri")
            .join("ci-stack")
            .join("ci-compose.yml");
        let jenkins = root.join("infrastructure").join("jenkins");
        if compose.is_file() && jenkins.join("controller").join("Dockerfile").is_file() {
            return Some((compose, jenkins));
        }
    }
    None
}

pub fn materialize_ci_stack(
    data_dir: &Path,
    desktop_exe: Option<&Path>,
    repo_root: Option<&Path>,
) -> Result<PathBuf, String> {
    let (src_compose, src_jenkins) = find_ci_stack_sources(desktop_exe, repo_root).ok_or_else(|| {
        "Built-in CI stack templates not found in application resources.".to_string()
    })?;
    let target_dir = data_dir.join("ci-stack");
    fs::create_dir_all(&target_dir)
        .map_err(|e| format!("Failed creating {:?}: {e}", target_dir))?;
    let dst_compose = target_dir.join("ci-compose.yml");
    fs::copy(&src_compose, &dst_compose)
        .map_err(|e| format!("Failed copying ci-compose.yml: {e}"))?;
    let dst_jenkins = target_dir.join("jenkins");
    copy_dir_recursive(&src_jenkins, &dst_jenkins)?;
    Ok(dst_compose)
}

#[cfg(any(all(unix, not(target_os = "macos")), test))]
pub fn parse_linux_bridge_gateway(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    let ip: std::net::Ipv4Addr = trimmed.parse().ok()?;
    if ip.is_private()
        && !ip.is_loopback()
        && !ip.is_link_local()
        && !ip.is_multicast()
        && !ip.is_unspecified()
        && !ip.is_broadcast()
    {
        Some(ip.to_string())
    } else {
        None
    }
}

pub fn resolve_worker_fetch_binding() -> (String, String) {
    #[cfg(any(windows, target_os = "macos"))]
    {
        (
            "127.0.0.1".to_string(),
            format!("http://host.docker.internal:{DESKTOP_WORKER_FETCH_PORT}"),
        )
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let gateway = probe_command_stdout(
            "docker",
            &[
                "network",
                "inspect",
                "bridge",
                "--format",
                "{{(index .IPAM.Config 0).Gateway}}",
            ],
        )
        .and_then(|raw| parse_linux_bridge_gateway(&raw))
        .unwrap_or_else(|| "172.17.0.1".to_string());
        let url = format!("http://{gateway}:{DESKTOP_WORKER_FETCH_PORT}");
        (gateway, url)
    }
}

fn build_ci_compose_up_command(
    compose_file: &Path,
    data_dir: &Path,
    password: &str,
    control_plane_url: &str,
    enable_cd: bool,
) -> Command {
    let mut cmd = Command::new("docker");
    let compose_str = compose_file.to_string_lossy().to_string();
    let mut args = vec![
        "compose".to_string(),
        "-p".to_string(),
        DESKTOP_CI_PROJECT.to_string(),
        "-f".to_string(),
        compose_str,
    ];
    if enable_cd {
        args.push("--profile".to_string());
        args.push("cd".to_string());
    }
    args.extend([
        "up".to_string(),
        "-d".to_string(),
        "--build".to_string(),
        "jenkins-controller".to_string(),
        "jenkins-agent-untrusted".to_string(),
    ]);
    if enable_cd {
        args.push(DESKTOP_TRUSTED_CD_SERVICE.to_string());
    }
    cmd.current_dir(compose_file.parent().unwrap_or(data_dir))
        .args(&args)
        .env("JENKINS_PORT", DESKTOP_JENKINS_PORT)
        .env("JENKINS_ADMIN_USER", DESKTOP_JENKINS_USER)
        .env("JENKINS_ADMIN_PASSWORD", password)
        .env("AOF_CONTROL_PLANE_URL", control_plane_url)
        .stdin(Stdio::null());
    apply_no_window(&mut cmd);
    cmd
}

fn build_ci_compose_stop_command(compose_file: &Path, data_dir: &Path) -> Command {
    let mut cmd = Command::new("docker");
    cmd.current_dir(compose_file.parent().unwrap_or(data_dir))
        .args([
            "compose",
            "-p",
            DESKTOP_CI_PROJECT,
            "-f",
            &compose_file.to_string_lossy(),
            "--profile",
            "cd",
            "stop",
        ])
        .env("JENKINS_PORT", DESKTOP_JENKINS_PORT)
        .env("JENKINS_ADMIN_PASSWORD", "stop-only-placeholder")
        .stdin(Stdio::null());
    apply_no_window(&mut cmd);
    cmd
}

pub fn start_ci_containers(
    data_dir: &Path,
    desktop_exe: Option<&Path>,
    repo_root: Option<&Path>,
    control_plane_url: &str,
    enable_cd: bool,
) -> Result<CiStartOutcome, String> {
    let pre = preflight_ci_stack();
    if !pre.docker_installed {
        return Err("Docker Desktop is not installed yet.".to_string());
    }
    if !pre.docker_running {
        return Err("Docker Desktop is not running. Start Docker Desktop first.".to_string());
    }
    let compose_file = materialize_ci_stack(data_dir, desktop_exe, repo_root)?;
    let password = ensure_jenkins_password(data_dir)?;

    let mut cmd = build_ci_compose_up_command(
        &compose_file,
        data_dir,
        &password,
        control_plane_url,
        enable_cd,
    );
    let output = cmd
        .output()
        .map_err(|e| format!("Failed invoking Docker Compose: {e}"))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
        let msg = if !stderr.is_empty() { stderr } else { stdout };
        return Err(format!("Docker Compose start failed: {msg}"));
    }

    // Wait up to 180s for Jenkins Controller healthcheck & HTTP readiness.
    let deadline = Instant::now() + Duration::from_secs(180);
    let mut healthy = false;
    while Instant::now() < deadline {
        if jenkins_http_ready("127.0.0.1:18080")
            && matches!(controller_health_status().as_deref(), Some("healthy"))
        {
            healthy = true;
            break;
        }
        std::thread::sleep(Duration::from_secs(2));
    }

    let (mut running, mut cd_agent_running) = probe_running_ci_services();
    if enable_cd && healthy && !cd_agent_running {
        let cd_deadline = Instant::now() + Duration::from_secs(10);
        while Instant::now() < cd_deadline {
            std::thread::sleep(Duration::from_millis(500));
            let (r, cd) = probe_running_ci_services();
            running = r;
            cd_agent_running = cd;
            if cd_agent_running {
                break;
            }
        }
    }

    Ok(CiStartOutcome {
        running,
        healthy,
        cd_agent_running,
        jenkins_password: password,
    })
}

pub fn stop_ci_containers(data_dir: &Path) -> Result<(bool, bool), String> {
    let compose_file = data_dir.join("ci-stack").join("ci-compose.yml");
    if compose_file.is_file() {
        let mut cmd = build_ci_compose_stop_command(&compose_file, data_dir);
        let output = cmd
            .output()
            .map_err(|e| format!("Failed stopping CI containers: {e}"))?;
        if !output.status.success() {
            return Err(format!(
                "Docker Compose stop failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            ));
        }
    } else if let Some(ids) = probe_command_stdout(
        "docker",
        &[
            "ps",
            "-q",
            "--filter",
            &format!("label=com.docker.compose.project={DESKTOP_CI_PROJECT}"),
        ],
    ) {
        let container_ids: Vec<&str> = ids.lines().map(str::trim).filter(|s| !s.is_empty()).collect();
        if !container_ids.is_empty() {
            let mut cmd = Command::new("docker");
            cmd.arg("stop").args(&container_ids).stdin(Stdio::null());
            apply_no_window(&mut cmd);
            let _ = cmd.output();
        }
    }
    Ok(probe_running_ci_services())
}

pub async fn auto_bind_workspace_jenkins(
    pipe_path: &str,
    access_token: &str,
    workspace_id: &str,
    jenkins_password: &str,
) -> Result<(), String> {
    let mut headers = HashMap::new();
    headers.insert("Authorization".to_string(), format!("Bearer {access_token}"));
    headers.insert("X-Workspace-Id".to_string(), workspace_id.to_string());
    headers.insert("Content-Type".to_string(), "application/json".to_string());

    let list_resp = pipe_request(
        pipe_path,
        "GET".to_string(),
        "/api/v1/credentials?page=1&page_size=200".to_string(),
        headers.clone(),
        String::new(),
    )
    .await?;
    if list_resp.status != 200 {
        return Err(format!(
            "Failed listing workspace credentials (HTTP {})",
            list_resp.status
        ));
    }
    let raw_list = B64
        .decode(&list_resp.body_b64)
        .map_err(|e| format!("Invalid credentials base64: {e}"))?;
    let parsed_list: serde_json::Value =
        serde_json::from_slice(&raw_list).map_err(|e| format!("Invalid credentials JSON: {e}"))?;

    let existing_id = parsed_list
        .get("items")
        .and_then(|v| v.as_array())
        .and_then(|items| {
            items.iter().find_map(|item| {
                let kind = item.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                let name = item.get("name").and_then(|v| v.as_str()).unwrap_or("");
                if kind.eq_ignore_ascii_case("jenkins") && name == DESKTOP_JENKINS_CRED_NAME {
                    item.get("id").and_then(|v| v.as_str()).map(|s| s.to_string())
                } else {
                    None
                }
            })
        });

    let combined_secret = format!("{DESKTOP_JENKINS_USER}:{jenkins_password}");
    let cred_id = if let Some(cid) = existing_id {
        let body = serde_json::json!({ "secret": combined_secret });
        let rot_resp = pipe_request(
            pipe_path,
            "PUT".to_string(),
            format!("/api/v1/credentials/{cid}"),
            headers.clone(),
            B64.encode(body.to_string().as_bytes()),
        )
        .await?;
        if rot_resp.status != 200 {
            return Err(format!(
                "Failed updating Jenkins credential (HTTP {})",
                rot_resp.status
            ));
        }
        cid
    } else {
        let body = serde_json::json!({
            "name": DESKTOP_JENKINS_CRED_NAME,
            "kind": "jenkins",
            "secret": combined_secret,
        });
        let create_resp = pipe_request(
            pipe_path,
            "POST".to_string(),
            "/api/v1/credentials".to_string(),
            headers.clone(),
            B64.encode(body.to_string().as_bytes()),
        )
        .await?;
        if create_resp.status != 201 {
            return Err(format!(
                "Failed creating Jenkins credential (HTTP {})",
                create_resp.status
            ));
        }
        let raw_cred = B64
            .decode(&create_resp.body_b64)
            .map_err(|e| format!("Invalid credential base64: {e}"))?;
        let parsed_cred: serde_json::Value = serde_json::from_slice(&raw_cred)
            .map_err(|e| format!("Invalid credential JSON: {e}"))?;
        parsed_cred
            .get("id")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "Created credential missing id".to_string())?
            .to_string()
    };

    let settings_body = serde_json::json!({
        "url": DESKTOP_JENKINS_URL,
        "credential_id": cred_id,
    });
    let set_resp = pipe_request(
        pipe_path,
        "PUT".to_string(),
        "/api/v1/settings/jenkins".to_string(),
        headers,
        B64.encode(settings_body.to_string().as_bytes()),
    )
    .await?;
    if set_resp.status != 200 {
        return Err(format!(
            "Failed saving Jenkins workspace settings (HTTP {})",
            set_resp.status
        ));
    }
    Ok(())
}

pub fn launch_docker_desktop() -> Result<String, String> {
    let exe = find_docker_desktop_exe()
        .ok_or_else(|| "Docker Desktop executable not found on this machine.".to_string())?;
    Command::new(&exe)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("Failed launching Docker Desktop ({:?}): {e}", exe))?;
    Ok(format!("Launching Docker Desktop ({})", exe.display()))
}

pub fn launch_docker_winget_install() -> Result<String, String> {
    #[cfg(windows)]
    {
        Command::new("cmd")
            .args([
                "/C",
                "start",
                "AgentOpsFlow - Install Docker Desktop",
                "powershell",
                "-NoExit",
                "-Command",
                "winget install -e --id Docker.DockerDesktop",
            ])
            .spawn()
            .map_err(|e| format!("Failed starting winget installer: {e}"))?;
        Ok("Opened Windows winget installer for Docker Desktop.".to_string())
    }
    #[cfg(not(windows))]
    {
        Err("winget is only available on Windows.".to_string())
    }
}

pub fn open_docker_download_page() -> Result<String, String> {
    const URL: &str = "https://www.docker.com/products/docker-desktop/";
    #[cfg(windows)]
    {
        Command::new("cmd")
            .args(["/C", "start", "", URL])
            .spawn()
            .map_err(|e| format!("Failed opening browser: {e}"))?;
    }
    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(URL)
            .spawn()
            .map_err(|e| format!("Failed opening browser: {e}"))?;
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(URL)
            .spawn()
            .map_err(|e| format!("Failed opening browser: {e}"))?;
    }
    Ok(URL.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ensure_jenkins_password_generates_and_persists_high_entropy_secret() {
        let dir = std::env::temp_dir().join(format!("aof-ci-pw-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let first = ensure_jenkins_password(&dir).expect("generate secret");
        assert_eq!(first.len(), 48);
        assert!(first.chars().all(|c| c.is_ascii_hexdigit()));
        let second = ensure_jenkins_password(&dir).expect("reload secret");
        assert_eq!(first, second);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn materialize_ci_stack_copies_bundled_templates_cleanly() {
        let base = std::env::temp_dir().join(format!("aof-ci-mat-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let fake_exe_dir = base.join("install");
        let src_stack = fake_exe_dir.join("resources").join("ci-stack");
        fs::create_dir_all(src_stack.join("jenkins").join("controller")).unwrap();
        fs::write(src_stack.join("ci-compose.yml"), "name: test\n").unwrap();
        fs::write(
            src_stack.join("jenkins").join("controller").join("Dockerfile"),
            "FROM scratch\n",
        )
        .unwrap();

        let fake_exe = fake_exe_dir.join("AgentOpsFlow.exe");
        fs::write(&fake_exe, b"stub").unwrap();
        let data_dir = base.join("appdata");

        let compose_path =
            materialize_ci_stack(&data_dir, Some(&fake_exe), None).expect("materialize");
        assert!(compose_path.is_file());
        assert!(data_dir
            .join("ci-stack")
            .join("jenkins")
            .join("controller")
            .join("Dockerfile")
            .is_file());
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn compose_up_command_pins_jenkins_port_and_admin_env() {
        let data_dir = Path::new("/tmp/aof-ci-env-test");
        let compose = data_dir.join("ci-stack").join("ci-compose.yml");
        let cmd = build_ci_compose_up_command(
            &compose,
            data_dir,
            "secret-token-value",
            "http://host.docker.internal:18099",
            false,
        );
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().to_string())
            .collect();
        assert!(!args.iter().any(|a| a == "--profile"));
        assert!(!args.iter().any(|a| a == DESKTOP_TRUSTED_CD_SERVICE));
        assert!(args.iter().any(|a| a == "jenkins-controller"));
        assert!(args.iter().any(|a| a == "jenkins-agent-untrusted"));

        let envs: HashMap<String, String> = cmd
            .get_envs()
            .filter_map(|(k, v)| {
                Some((
                    k.to_string_lossy().to_string(),
                    v?.to_string_lossy().to_string(),
                ))
            })
            .collect();
        assert_eq!(envs.get("JENKINS_PORT").map(String::as_str), Some("18080"));
        assert_eq!(
            envs.get("JENKINS_ADMIN_USER").map(String::as_str),
            Some(DESKTOP_JENKINS_USER)
        );
        assert_eq!(
            envs.get("JENKINS_ADMIN_PASSWORD").map(String::as_str),
            Some("secret-token-value")
        );
        assert_eq!(
            envs.get("AOF_CONTROL_PLANE_URL").map(String::as_str),
            Some("http://host.docker.internal:18099")
        );
    }

    #[test]
    fn compose_up_command_enables_cd_profile_and_trusted_agent_when_opted_in() {
        let data_dir = Path::new("/tmp/aof-ci-cd-test");
        let compose = data_dir.join("ci-stack").join("ci-compose.yml");
        let cmd = build_ci_compose_up_command(
            &compose,
            data_dir,
            "secret-token-value",
            "http://host.docker.internal:18099",
            true,
        );
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().to_string())
            .collect();
        let profile_pos = args.iter().position(|a| a == "--profile").expect("--profile");
        assert_eq!(args.get(profile_pos + 1).map(String::as_str), Some("cd"));
        let up_pos = args.iter().position(|a| a == "up").expect("up");
        assert!(profile_pos < up_pos, "--profile cd must precede 'up'");
        assert!(args.iter().any(|a| a == "jenkins-controller"));
        assert!(args.iter().any(|a| a == "jenkins-agent-untrusted"));
        assert!(args.iter().any(|a| a == DESKTOP_TRUSTED_CD_SERVICE));
    }

    #[test]
    fn compose_stop_command_always_includes_cd_profile_to_prevent_orphaned_trusted_agent() {
        let data_dir = Path::new("/tmp/aof-ci-stop-test");
        let compose = data_dir.join("ci-stack").join("ci-compose.yml");
        let cmd = build_ci_compose_stop_command(&compose, data_dir);
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().to_string())
            .collect();
        let profile_pos = args.iter().position(|a| a == "--profile").expect("--profile");
        assert_eq!(args.get(profile_pos + 1).map(String::as_str), Some("cd"));
        let stop_pos = args.iter().position(|a| a == "stop").expect("stop");
        assert!(profile_pos < stop_pos, "--profile cd must precede 'stop'");
    }

    #[test]
    fn parse_compose_services_and_cd_agent_status_handle_all_states() {
        let labels = concat!(
            "com.docker.compose.project=agentopsflow-desktop-ci,com.docker.compose.service=jenkins-controller\n",
            "com.docker.compose.service=jenkins-agent-untrusted,other=1\n",
            "com.docker.compose.project=agentopsflow-desktop-ci,com.docker.compose.service=jenkins-agent-trusted\n",
        );
        let svcs = parse_compose_services_from_labels(labels);
        assert_eq!(
            svcs,
            vec![
                "jenkins-controller",
                "jenkins-agent-untrusted",
                "jenkins-agent-trusted",
            ]
        );
        assert_eq!(compute_cd_agent_status(false, false, false), "UNAVAILABLE");
        assert_eq!(compute_cd_agent_status(true, false, true), "STOPPED");
        assert_eq!(compute_cd_agent_status(true, true, false), "STARTING");
        assert_eq!(compute_cd_agent_status(true, true, true), "RUNNING");
    }

    #[test]
    fn parse_linux_bridge_gateway_accepts_rfc1918_and_rejects_wildcard_or_public() {
        assert_eq!(
            parse_linux_bridge_gateway("172.17.0.1\n").as_deref(),
            Some("172.17.0.1")
        );
        assert_eq!(
            parse_linux_bridge_gateway("192.168.65.1").as_deref(),
            Some("192.168.65.1")
        );
        assert_eq!(parse_linux_bridge_gateway("0.0.0.0"), None);
        assert_eq!(parse_linux_bridge_gateway("127.0.0.1"), None);
        assert_eq!(parse_linux_bridge_gateway("169.254.169.254"), None);
        assert_eq!(parse_linux_bridge_gateway("8.8.8.8"), None);
        assert_eq!(parse_linux_bridge_gateway("not-an-ip"), None);
    }
}
