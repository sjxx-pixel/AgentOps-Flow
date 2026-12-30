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
