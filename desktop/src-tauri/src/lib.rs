mod ci_stack;
mod ipc;
mod sidecar;

use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::Duration;

use tauri::{
    menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, Manager, State, WebviewWindow, WindowEvent, Wry,
};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt as AutostartExt};
use tauri_plugin_dialog::DialogExt;

use crate::ci_stack::{
    launch_docker_desktop, launch_docker_winget_install, open_docker_download_page,
    CiPreflightStatus, CiStackResult,
};
use crate::ipc::{pipe_request, spawn_pipe_sse, IpcResponse, SseStreamHandle, SseStreamMap};
use crate::sidecar::{
    BackendManager, DesktopBootstrapSession, DesktopStatus, InstallMcpResult,
    RegisterHostRootResult,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TrayLocale {
    ZhCn,
    EnUs,
}

impl TrayLocale {
    fn as_code(self) -> &'static str {
        match self {
            Self::ZhCn => "zh-CN",
            Self::EnUs => "en-US",
        }
    }
}

struct TrayStrings {
    tooltip: &'static str,
    open: &'static str,
    ci_start: &'static str,
    ci_stop: &'static str,
    autostart: &'static str,
    quit: &'static str,
}

impl TrayStrings {
    fn for_locale(locale: TrayLocale) -> Self {
        match locale {
            TrayLocale::ZhCn => Self {
                tooltip: "AgentOpsFlow（0 端口桌面端）",
                open: "打开 AgentOpsFlow",
                ci_start: "启动内置 CI 引擎（Docker）",
                ci_stop: "停止内置 CI 引擎（Docker）",
                autostart: "开机自启（后台托盘）",
                quit: "退出 AgentOpsFlow",
            },
            TrayLocale::EnUs => Self {
                tooltip: "AgentOpsFlow (0-Port Desktop)",
                open: "Open AgentOpsFlow",
                ci_start: "Start CI Engine (Docker)",
                ci_stop: "Stop CI Engine (Docker)",
                autostart: "Launch at Login (Tray)",
                quit: "Quit AgentOpsFlow",
            },
        }
    }
}

fn normalize_locale(raw: &str) -> TrayLocale {
    let lower = raw.trim().to_ascii_lowercase();
    if lower.starts_with("zh") {
        TrayLocale::ZhCn
    } else {
        TrayLocale::EnUs
    }
}

fn detect_system_locale() -> TrayLocale {
    #[cfg(windows)]
    {
        // Primary language ID 0x04 == LANG_CHINESE (covers zh-CN / zh-TW / zh-HK / zh-SG).
        let lang_id = unsafe { windows_sys::Win32::Globalization::GetUserDefaultUILanguage() };
        if (lang_id & 0x03FF) == 0x04 {
            return TrayLocale::ZhCn;
        }
        TrayLocale::EnUs
    }
    #[cfg(not(windows))]
    {
        for key in ["LC_ALL", "LC_MESSAGES", "LANG"] {
            if let Ok(val) = std::env::var(key) {
                let trimmed = val.trim();
                if !trimmed.is_empty() && !trimmed.eq_ignore_ascii_case("C") && !trimmed.eq_ignore_ascii_case("POSIX") {
                    return normalize_locale(trimmed);
                }
            }
        }
        TrayLocale::EnUs
    }
}

fn load_initial_tray_locale(data_dir: &Path) -> TrayLocale {
    let path = data_dir.join("ui_locale.txt");
    if let Ok(raw) = fs::read_to_string(&path) {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return normalize_locale(trimmed);
        }
    }
    detect_system_locale()
}

fn persist_tray_locale(data_dir: &Path, locale: TrayLocale) {
    let _ = fs::create_dir_all(data_dir);
    let path = data_dir.join("ui_locale.txt");
    let tmp = path.with_extension("txt.tmp");
    if fs::write(&tmp, locale.as_code()).is_ok() {
        let _ = fs::rename(&tmp, &path);
    }
}

struct TrayMenuHandles {
    open_item: MenuItem<Wry>,
    ci_start: MenuItem<Wry>,
    ci_stop: MenuItem<Wry>,
    autostart_item: CheckMenuItem<Wry>,
    quit_item: MenuItem<Wry>,
}

struct DesktopState {
    backend: Arc<BackendManager>,
    quitting: AtomicBool,
    sse_streams: SseStreamMap,
    tray_menu: Mutex<Option<TrayMenuHandles>>,
}

#[tauri::command]
async fn desktop_api_request(
    state: State<'_, DesktopState>,
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body_b64: String,
) -> Result<IpcResponse, String> {
    pipe_request(&state.backend.pipe_path, method, path, headers, body_b64).await
}

#[tauri::command]
async fn desktop_sse_open(
    app: AppHandle,
    state: State<'_, DesktopState>,
    stream_id: String,
    method: String,
    path: String,
    headers: HashMap<String, String>,
) -> Result<(), String> {
    let previous = {
        let mut map = state.sse_streams.lock().unwrap();
        let handle = spawn_pipe_sse(
            app,
            state.backend.pipe_path.clone(),
            stream_id.clone(),
            method,
            path,
            headers,
            state.sse_streams.clone(),
        );
        map.insert(stream_id, handle)
    };
    if let Some(prev) = previous {
        prev.abort();
    }
    Ok(())
}

#[tauri::command]
async fn desktop_sse_close(
    state: State<'_, DesktopState>,
    stream_id: String,
) -> Result<(), String> {
    let handle = {
        let mut map = state.sse_streams.lock().unwrap();
        map.remove(&stream_id)
    };
    if let Some(handle) = handle {
        handle.abort();
    }
    Ok(())
}

#[tauri::command]
async fn desktop_ensure_hostd_ready(
    state: State<'_, DesktopState>,
    access_token: Option<String>,
    workspace_id: Option<String>,
) -> Result<String, String> {
    state
        .backend
        .ensure_hostd_ready_with_auth(access_token, workspace_id)
        .await
}

#[tauri::command]
async fn desktop_bootstrap_session(
    state: State<'_, DesktopState>,
) -> Result<DesktopBootstrapSession, String> {
    state.backend.bootstrap_session().await
}

#[tauri::command]
async fn desktop_get_status(state: State<'_, DesktopState>) -> Result<DesktopStatus, String> {
    let backend = state.backend.clone();
    tauri::async_runtime::spawn_blocking(move || backend.status())
        .await
        .map_err(|e| format!("Desktop status task failed: {e}"))
}

#[tauri::command]
async fn desktop_ci_preflight(state: State<'_, DesktopState>) -> Result<CiPreflightStatus, String> {
    state.backend.ci_preflight_and_reconcile().await
}

#[tauri::command]
async fn desktop_control_ci_stack(
    app: AppHandle,
    state: State<'_, DesktopState>,
    action: String,
    access_token: Option<String>,
    workspace_id: Option<String>,
    enable_cd: Option<bool>,
) -> Result<CiStackResult, String> {
    let res = state
        .backend
        .control_ci_stack(&action, access_token, workspace_id, enable_cd)
        .await?;
    if matches!(action.as_str(), "start" | "stop" | "restart") {
        if let Err(err) = app.emit(
            "aof-ci-stack-changed",
            serde_json::json!({
                "running": res.running,
                "cd_agent_running": res.cd_agent_running,
                "cd_profile_active": res.cd_profile_active,
            }),
        ) {
            eprintln!("[aof-ci] failed emitting aof-ci-stack-changed event: {err}");
        }
    }
    Ok(res)
}

#[tauri::command]
async fn desktop_launch_docker_desktop() -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(launch_docker_desktop)
        .await
        .map_err(|e| format!("Docker launch task failed: {e}"))?
}

#[tauri::command]
async fn desktop_install_docker_winget() -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(launch_docker_winget_install)
        .await
        .map_err(|e| format!("Docker install task failed: {e}"))?
}

#[tauri::command]
async fn desktop_open_docker_download() -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(open_docker_download_page)
        .await
        .map_err(|e| format!("Open browser task failed: {e}"))?
}

#[tauri::command]
async fn desktop_install_mcp_config(
    state: State<'_, DesktopState>,
    client: String,
    token: String,
) -> Result<InstallMcpResult, String> {
    state.backend.install_mcp_config(&client, &token)
}

#[tauri::command]
async fn desktop_pick_folder(app: AppHandle) -> Result<Option<String>, String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    let mut builder = app.dialog().file();
    if let Some(window) = app.get_webview_window("main") {
        builder = builder.set_parent(&window);
    }
    builder.pick_folder(move |folder| {
        let resolved = folder.map(|p| {
            let fallback = p.to_string();
            p.simplified()
                .into_path()
                .map(|pb| pb.to_string_lossy().to_string())
                .unwrap_or(fallback)
        });
        let _ = tx.send(resolved);
    });
    rx.await
        .map_err(|e| format!("Folder dialog cancelled: {e}"))
}

#[tauri::command]
async fn desktop_register_host_root(
    state: State<'_, DesktopState>,
    key: String,
    path: String,
) -> Result<RegisterHostRootResult, String> {
    let backend = state.backend.clone();
    tauri::async_runtime::spawn_blocking(move || backend.register_host_root(&key, &path))
        .await
        .map_err(|e| format!("Register host root task failed: {e}"))?
}

#[tauri::command]
async fn desktop_unregister_host_root(
    state: State<'_, DesktopState>,
    key: String,
) -> Result<RegisterHostRootResult, String> {
    let backend = state.backend.clone();
    tauri::async_runtime::spawn_blocking(move || backend.unregister_host_root(&key))
        .await
        .map_err(|e| format!("Unregister host root task failed: {e}"))?
}

#[tauri::command]
fn desktop_set_tray_locale(
    app: AppHandle,
    state: State<'_, DesktopState>,
    locale: String,
) -> Result<String, String> {
    let parsed = normalize_locale(&locale);
    persist_tray_locale(&state.backend.data_dir, parsed);
    let strings = TrayStrings::for_locale(parsed);
    if let Ok(guard) = state.tray_menu.lock() {
        if let Some(handles) = guard.as_ref() {
            let _ = handles.open_item.set_text(strings.open);
            let _ = handles.ci_start.set_text(strings.ci_start);
            let _ = handles.ci_stop.set_text(strings.ci_stop);
            let _ = handles.autostart_item.set_text(strings.autostart);
            let _ = handles.quit_item.set_text(strings.quit);
        }
    }
    if let Some(tray) = app.tray_by_id("agentopsflow-tray") {
        let _ = tray.set_tooltip(Some(strings.tooltip));
    }
    Ok(parsed.as_code().to_string())
}

#[cfg(windows)]
fn apply_windows_window_icons(window: &WebviewWindow) {
    use windows_sys::Win32::Foundation::HWND;
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetSystemMetrics, LoadImageW, SendMessageW, ICON_BIG, ICON_SMALL, IMAGE_ICON,
        LR_DEFAULTSIZE, LR_SHARED, SM_CXSMICON, SM_CYSMICON, WM_SETICON,
    };

    const APP_ICON_RES_ID: usize = 32512;
    let Ok(hwnd) = window.hwnd() else {
        return;
    };
    let raw_hwnd = hwnd.0 as HWND;
    unsafe {
        let hmodule = GetModuleHandleW(std::ptr::null());
        if hmodule.is_null() {
            return;
        }
        let hicon_big = LoadImageW(
            hmodule,
            APP_ICON_RES_ID as *const u16,
            IMAGE_ICON,
            0,
            0,
            LR_DEFAULTSIZE | LR_SHARED,
        );
        if !hicon_big.is_null() {
            SendMessageW(raw_hwnd, WM_SETICON, ICON_BIG as usize, hicon_big as isize);
        }
        let sm_w = GetSystemMetrics(SM_CXSMICON);
        let sm_h = GetSystemMetrics(SM_CYSMICON);
        let hicon_sm = LoadImageW(
            hmodule,
            APP_ICON_RES_ID as *const u16,
            IMAGE_ICON,
            sm_w,
            sm_h,
            LR_SHARED,
        );
        if !hicon_sm.is_null() {
            SendMessageW(raw_hwnd, WM_SETICON, ICON_SMALL as usize, hicon_sm as isize);
        }
    }
}

#[cfg(not(windows))]
fn apply_windows_window_icons(_window: &WebviewWindow) {}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn setup_tray(app: &AppHandle, initial_locale: TrayLocale) -> Result<(), Box<dyn std::error::Error>> {
    let strings = TrayStrings::for_locale(initial_locale);
    let open_item = MenuItem::with_id(app, "open", strings.open, true, None::<&str>)?;
    let ci_start = MenuItem::with_id(app, "ci_start", strings.ci_start, true, None::<&str>)?;
    let ci_stop = MenuItem::with_id(app, "ci_stop", strings.ci_stop, true, None::<&str>)?;
    let autostart_enabled = app.autolaunch().is_enabled().unwrap_or(false);
    let autostart_item = CheckMenuItem::with_id(
        app,
        "autostart",
        strings.autostart,
        true,
        autostart_enabled,
        None::<&str>,
    )?;
    let autostart_item_for_cb = autostart_item.clone();
    let quit_item = MenuItem::with_id(app, "quit", strings.quit, true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[
            &open_item,
            &sep1,
            &ci_start,
            &ci_stop,
            &autostart_item,
            &sep2,
            &quit_item,
        ],
    )?;

    if let Ok(mut guard) = app.state::<DesktopState>().tray_menu.lock() {
        *guard = Some(TrayMenuHandles {
            open_item: open_item.clone(),
            ci_start: ci_start.clone(),
            ci_stop: ci_stop.clone(),
            autostart_item: autostart_item.clone(),
            quit_item: quit_item.clone(),
        });
    }

    let mut builder = TrayIconBuilder::with_id("agentopsflow-tray")
        .tooltip(strings.tooltip)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        })
        .on_menu_event(move |app, event| match event.id().as_ref() {
            "open" => show_main_window(app),
            "ci_start" => {
                let backend = app.state::<DesktopState>().backend.clone();
                let app_handle = app.clone();
                tauri::async_runtime::spawn(async move {
                    match backend.control_ci_stack("start", None, None, None).await {
                        Ok(res) => {
                            if let Err(err) = app_handle.emit(
                                "aof-ci-stack-changed",
                                serde_json::json!({
                                    "running": res.running,
                                    "cd_agent_running": res.cd_agent_running,
                                    "cd_profile_active": res.cd_profile_active,
                                }),
                            ) {
                                eprintln!(
                                    "[aof-tray] failed emitting aof-ci-stack-changed event: {err}"
                                );
                            }
                        }
                        Err(err) => {
                            eprintln!("[aof-tray] CI Engine start failed: {err}");
                        }
                    }
                });
            }
            "ci_stop" => {
                let backend = app.state::<DesktopState>().backend.clone();
                let app_handle = app.clone();
                tauri::async_runtime::spawn(async move {
                    match backend.control_ci_stack("stop", None, None, None).await {
                        Ok(res) => {
                            if let Err(err) = app_handle.emit(
                                "aof-ci-stack-changed",
                                serde_json::json!({
                                    "running": res.running,
                                    "cd_agent_running": res.cd_agent_running,
                                    "cd_profile_active": res.cd_profile_active,
                                }),
                            ) {
                                eprintln!(
                                    "[aof-tray] failed emitting aof-ci-stack-changed event: {err}"
                                );
                            }
                        }
                        Err(err) => {
                            eprintln!("[aof-tray] CI Engine stop failed: {err}");
                        }
                    }
                });
            }
            "autostart" => {
                let mgr = app.autolaunch();
                let currently_enabled = mgr.is_enabled().unwrap_or(false);
                let result = if currently_enabled {
                    mgr.disable()
                } else {
                    mgr.enable()
                };
                if let Err(err) = result {
                    eprintln!("[aof-tray] autostart toggle failed: {err}");
                }
                let actual = mgr.is_enabled().unwrap_or(currently_enabled);
                if let Err(err) = autostart_item_for_cb.set_checked(actual) {
                    eprintln!("[aof-tray] failed updating autostart check state: {err}");
                }
            }
            "quit" => {
                let st = app.state::<DesktopState>();
                st.quitting.store(true, Ordering::SeqCst);
                let handles: Vec<SseStreamHandle> = {
                    let mut map = st.sse_streams.lock().unwrap();
                    map.drain().map(|(_, h)| h).collect()
                };
                for handle in handles {
                    handle.abort();
                }
                let _ = tauri::async_runtime::block_on(tokio::time::timeout(
                    Duration::from_millis(500),
                    st.backend.stop_worker_fetch_best_effort(),
                ));
                st.backend.stop();
                app.exit(0);
            }
            _ => {}
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    let _ = builder.build(app)?;
    Ok(())
}

pub fn run() {
    let start_in_background = std::env::args().any(|arg| arg == "--background");
    let backend = Arc::new(BackendManager::new());

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec!["--background"]),
        ))
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            if !args.iter().any(|a| a == "--background") {
                show_main_window(app);
            }
        }))
        .manage(DesktopState {
            backend: backend.clone(),
            quitting: AtomicBool::new(false),
            sse_streams: Arc::new(Mutex::new(HashMap::new())),
            tray_menu: Mutex::new(None),
        })
        .setup(move |app| {
            backend
                .start()
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))?;
            let hostd_backend = backend.clone();
            tauri::async_runtime::spawn(async move {
                if let Err(err) = hostd_backend.ensure_hostd_ready().await {
                    eprintln!("[aof-hostd] auto-pair/start skipped or failed: {err}");
                }
            });
            let ci_backend = backend.clone();
            let ci_app_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                match ci_backend.reconcile_ci_stack_on_startup().await {
                    Ok(res) => {
                        if res.running || res.cd_agent_running {
                            if let Err(err) = ci_app_handle.emit(
                                "aof-ci-stack-changed",
                                serde_json::json!({
                                    "running": res.running,
                                    "cd_agent_running": res.cd_agent_running,
                                    "cd_profile_active": res.cd_profile_active,
                                }),
                            ) {
                                eprintln!(
                                    "[aof-ci] failed emitting startup aof-ci-stack-changed event: {err}"
                                );
                            }
                        }
                    }
                    Err(err) => {
                        eprintln!(
                            "[aof-ci] startup CI stack reconciliation skipped or failed: {err}"
                        );
                    }
                }
            });
            let initial_locale = load_initial_tray_locale(&backend.data_dir);
            setup_tray(app.handle(), initial_locale)?;
            if let Some(window) = app.get_webview_window("main") {
                apply_windows_window_icons(&window);
            }
            if !start_in_background {
                show_main_window(app.handle());
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let state = window.state::<DesktopState>();
                if !state.quitting.load(Ordering::SeqCst) {
                    // Close button hides cleanly into the system tray so MCP & local dev stay alive.
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            desktop_api_request,
            desktop_sse_open,
            desktop_sse_close,
            desktop_ensure_hostd_ready,
            desktop_bootstrap_session,
            desktop_get_status,
            desktop_ci_preflight,
            desktop_control_ci_stack,
            desktop_launch_docker_desktop,
            desktop_install_docker_winget,
            desktop_open_docker_download,
            desktop_install_mcp_config,
            desktop_pick_folder,
            desktop_register_host_root,
            desktop_unregister_host_root,
            desktop_set_tray_locale,
        ])
        .run(tauri::generate_context!())
        .expect("error while running AgentOpsFlow Desktop");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_locale_handles_chinese_and_english_variants() {
        assert_eq!(normalize_locale("zh-CN"), TrayLocale::ZhCn);
        assert_eq!(normalize_locale("zh_CN.UTF-8"), TrayLocale::ZhCn);
        assert_eq!(normalize_locale("ZH-tw"), TrayLocale::ZhCn);
        assert_eq!(normalize_locale("en-US"), TrayLocale::EnUs);
        assert_eq!(normalize_locale(""), TrayLocale::EnUs);
    }

    #[test]
    fn tray_strings_are_localized_for_zh_and_en() {
        let zh = TrayStrings::for_locale(TrayLocale::ZhCn);
        let en = TrayStrings::for_locale(TrayLocale::EnUs);
        assert!(zh.open.contains("打开"));
        assert!(zh.ci_start.contains("启动"));
        assert!(zh.ci_stop.contains("停止"));
        assert!(zh.autostart.contains("开机自启"));
        assert!(zh.quit.contains("退出"));
        assert!(zh.tooltip.contains("桌面端"));

        assert_eq!(en.open, "Open AgentOpsFlow");
        assert_eq!(en.quit, "Quit AgentOpsFlow");
    }

    #[test]
    fn persist_and_load_initial_tray_locale_round_trips() {
        let dir = std::env::temp_dir().join(format!("aof-tray-locale-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        persist_tray_locale(&dir, TrayLocale::EnUs);
        assert_eq!(load_initial_tray_locale(&dir), TrayLocale::EnUs);
        persist_tray_locale(&dir, TrayLocale::ZhCn);
        assert_eq!(load_initial_tray_locale(&dir), TrayLocale::ZhCn);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn nsis_template_uses_silent_in_place_upgrade_and_persisted_dir_fallback() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"));
        let conf = fs::read_to_string(root.join("tauri.conf.json")).expect("tauri.conf.json");
        let parsed: serde_json::Value = serde_json::from_str(&conf).expect("valid JSON");
        assert_eq!(
            parsed["bundle"]["windows"]["nsis"]["template"].as_str(),
            Some("nsis/installer.nsi")
        );

        let nsi = fs::read_to_string(root.join("nsis").join("installer.nsi"))
            .expect("nsis/installer.nsi");
        assert!(nsi.contains("Page custom AofPageReinstall PageLeaveReinstall"));
        assert!(nsi.contains("Call AofSilentUpgradeCleanup"));
        assert!(nsi.contains(r#"ExecWait '"$AofPrevUninstExe" /S /UPDATE _?=$AofPrevUninstDir'"#));
        assert!(nsi.contains(r#"ReadRegStr $PreviousInstallDir SHCTX "${MANUPRODUCTKEY}" """#));
    }
}
