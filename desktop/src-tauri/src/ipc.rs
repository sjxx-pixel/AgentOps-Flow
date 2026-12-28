use std::collections::HashMap;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const MAX_IPC_FRAME_BYTES: usize = 16 * 1024 * 1024;

pub struct SseStreamHandle {
    cancel: Arc<AtomicBool>,
    task: tauri::async_runtime::JoinHandle<()>,
}

impl SseStreamHandle {
    pub fn abort(&self) {
        self.cancel.store(true, Ordering::SeqCst);
        self.task.abort();
    }
}

pub type SseStreamMap = Arc<Mutex<HashMap<String, SseStreamHandle>>>;

struct SseMapCleanupGuard {
    sse_streams: SseStreamMap,
    stream_id: String,
    cancel: Arc<AtomicBool>,
}

impl Drop for SseMapCleanupGuard {
    fn drop(&mut self) {
        if let Ok(mut map) = self.sse_streams.lock() {
            let is_same = map
                .get(&self.stream_id)
                .map(|entry| Arc::ptr_eq(&entry.cancel, &self.cancel))
                .unwrap_or(false);
            if is_same {
                map.remove(&self.stream_id);
            }
        }
    }
}

#[derive(Debug, Serialize)]
struct IpcRequestFrame {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body_b64: String,
    stream: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IpcResponse {
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body_b64: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IpcStreamFrame {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(default)]
    pub status: Option<u16>,
    #[serde(default)]
    pub headers: Option<HashMap<String, String>>,
    #[serde(default)]
    pub data_b64: Option<String>,
    #[serde(default)]
    pub message: Option<String>,
}

async fn write_json_frame<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    value: &impl Serialize,
) -> Result<(), String> {
    let raw = serde_json::to_vec(value).map_err(|e| format!("IPC serialize error: {e}"))?;
    if raw.len() > MAX_IPC_FRAME_BYTES {
        return Err("Outgoing IPC frame exceeds maximum size".to_string());
    }
    let len_bytes = (raw.len() as u32).to_be_bytes();
    writer
        .write_all(&len_bytes)
        .await
        .map_err(|e| format!("IPC write length error: {e}"))?;
    writer
        .write_all(&raw)
        .await
        .map_err(|e| format!("IPC write payload error: {e}"))?;
    writer
        .flush()
        .await
        .map_err(|e| format!("IPC flush error: {e}"))?;
    Ok(())
}

async fn read_json_frame<R: AsyncReadExt + Unpin>(reader: &mut R) -> Result<Option<Vec<u8>>, String> {
    let mut len_buf = [0u8; 4];
    match reader.read_exact(&mut len_buf).await {
        Ok(_) => {}
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::UnexpectedEof | std::io::ErrorKind::BrokenPipe
            ) =>
        {
            return Ok(None)
        }
        Err(e) => return Err(format!("IPC read length error: {e}")),
    }
    let len = u32::from_be_bytes(len_buf) as usize;
    if len == 0 {
        return Ok(None);
    }
    if len > MAX_IPC_FRAME_BYTES {
        return Err(format!("Incoming IPC frame too large ({len} bytes)"));
    }
    let mut payload = vec![0u8; len];
    reader
        .read_exact(&mut payload)
        .await
        .map_err(|e| format!("IPC read payload error: {e}"))?;
    Ok(Some(payload))
}

#[cfg(windows)]
async fn connect_pipe(
    pipe_path: &str,
) -> Result<tokio::net::windows::named_pipe::NamedPipeClient, String> {
    use tokio::net::windows::named_pipe::ClientOptions;
    const ERROR_PIPE_BUSY: i32 = 231;

    for attempt in 0..40 {
        match ClientOptions::new().open(pipe_path) {
            Ok(client) => return Ok(client),
            Err(e) if e.raw_os_error() == Some(ERROR_PIPE_BUSY) && attempt < 39 => {
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            Err(e) => {
                return Err(format!(
                    "Failed to connect to desktop pipe '{pipe_path}': {e}"
                ))
            }
        }
    }
    Err(format!("Timed out connecting to desktop pipe '{pipe_path}'"))
}

#[cfg(unix)]
async fn connect_pipe(pipe_path: &str) -> Result<tokio::net::UnixStream, String> {
    tokio::net::UnixStream::connect(pipe_path)
        .await
        .map_err(|e| format!("Failed to connect to desktop socket '{pipe_path}': {e}"))
}

pub async fn pipe_request(
    pipe_path: &str,
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body_b64: String,
) -> Result<IpcResponse, String> {
    let mut stream = connect_pipe(pipe_path).await?;
    let frame = IpcRequestFrame {
        method,
        path,
        headers,
        body_b64,
        stream: false,
    };
    write_json_frame(&mut stream, &frame).await?;
    let Some(raw) = read_json_frame(&mut stream).await? else {
        return Err("Desktop backend closed IPC pipe without response".to_string());
    };
    serde_json::from_slice::<IpcResponse>(&raw)
        .map_err(|e| format!("Invalid IPC response JSON: {e}"))
}

async fn run_sse_stream<S, F>(
    mut stream: S,
    frame: &IpcRequestFrame,
    cancel: &AtomicBool,
    mut emit: F,
) -> Result<(), String>
where
    S: AsyncReadExt + AsyncWriteExt + Unpin,
    F: FnMut(IpcStreamFrame),
{
    write_json_frame(&mut stream, frame).await?;
    let mut headers_received = false;
    let mut terminal_emitted = false;
    while !cancel.load(Ordering::SeqCst) {
        let Some(raw) = read_json_frame(&mut stream).await? else {
            break;
        };
        let parsed: IpcStreamFrame = serde_json::from_slice(&raw)
            .map_err(|e| format!("Invalid IPC stream frame: {e}"))?;
        if parsed.kind == "headers" {
            headers_received = true;
        }
        let is_terminal = parsed.kind == "end" || parsed.kind == "error";
        emit(parsed);
        if is_terminal {
            terminal_emitted = true;
            break;
        }
    }
    if !terminal_emitted && !cancel.load(Ordering::SeqCst) {
        if headers_received {
            emit(IpcStreamFrame {
                kind: "end".to_string(),
                status: None,
                headers: None,
                data_b64: None,
                message: None,
            });
        } else {
            return Err("Desktop backend closed SSE pipe before response headers".to_string());
        }
    }
    Ok(())
}

pub fn spawn_pipe_sse(
    app: AppHandle,
    pipe_path: String,
    stream_id: String,
    method: String,
    path: String,
    headers: HashMap<String, String>,
    sse_streams: SseStreamMap,
) -> SseStreamHandle {
    let cancel = Arc::new(AtomicBool::new(false));
    let task_cancel = cancel.clone();
    let event_name = format!("aof-sse-{stream_id}");
    let task = tauri::async_runtime::spawn(async move {
        let _cleanup = SseMapCleanupGuard {
            sse_streams,
            stream_id,
            cancel: task_cancel.clone(),
        };
        let result: Result<(), String> = async {
            let stream = connect_pipe(&pipe_path).await?;
            let frame = IpcRequestFrame {
                method,
                path,
                headers,
                body_b64: String::new(),
                stream: true,
            };
            run_sse_stream(stream, &frame, &task_cancel, |parsed| {
                let _ = app.emit(&event_name, parsed);
            })
            .await
        }
        .await;

        if let Err(err) = result {
            if !task_cancel.load(Ordering::SeqCst) {
                let _ = app.emit(
                    &event_name,
                    IpcStreamFrame {
                        kind: "error".to_string(),
                        status: None,
                        headers: None,
                        data_b64: None,
                        message: Some(err),
                    },
                );
            }
        }
    });
    SseStreamHandle { cancel, task }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("build tokio runtime")
    }

    fn sample_request() -> IpcRequestFrame {
        IpcRequestFrame {
            method: "GET".to_string(),
            path: "/api/v1/runs/r-1/stream".to_string(),
            headers: HashMap::new(),
            body_b64: String::new(),
            stream: true,
        }
    }

    #[test]
    fn sse_stream_emits_end_on_clean_eof_after_headers() {
        let rt = test_runtime();
        rt.block_on(async {
            let (client, mut server) = tokio::io::duplex(4096);
            let server_task = tokio::spawn(async move {
                let _req = read_json_frame(&mut server).await.unwrap().unwrap();
                write_json_frame(
                    &mut server,
                    &serde_json::json!({
                        "type": "headers",
                        "status": 200,
                        "headers": { "content-type": "text/event-stream" }
                    }),
                )
                .await
                .unwrap();
                write_json_frame(
                    &mut server,
                    &serde_json::json!({
                        "type": "chunk",
                        "data_b64": "ZGF0YTogb2sK"
                    }),
                )
                .await
                .unwrap();
                // Close server side cleanly without explicit "end" frame.
                drop(server);
            });

            let cancel = AtomicBool::new(false);
            let mut emitted = Vec::new();
            run_sse_stream(client, &sample_request(), &cancel, |f| emitted.push(f))
                .await
                .expect("clean EOF after headers should succeed");
            server_task.await.unwrap();

            let kinds: Vec<&str> = emitted.iter().map(|f| f.kind.as_str()).collect();
            assert_eq!(kinds, vec!["headers", "chunk", "end"]);
        });
    }

    #[test]
    fn sse_stream_does_not_duplicate_terminal_end_or_error() {
        let rt = test_runtime();
        rt.block_on(async {
            for terminal_frame in [
                serde_json::json!({ "type": "end" }),
                serde_json::json!({ "type": "error", "message": "boom" }),
            ] {
                let expected_last = terminal_frame["type"].as_str().unwrap().to_string();
                let (client, mut server) = tokio::io::duplex(4096);
                let server_task = tokio::spawn(async move {
                    let _req = read_json_frame(&mut server).await.unwrap().unwrap();
                    write_json_frame(
                        &mut server,
                        &serde_json::json!({ "type": "headers", "status": 200 }),
                    )
                    .await
                    .unwrap();
                    write_json_frame(&mut server, &terminal_frame)
                        .await
                        .unwrap();
                    drop(server);
                });

                let cancel = AtomicBool::new(false);
                let mut emitted = Vec::new();
                run_sse_stream(client, &sample_request(), &cancel, |f| emitted.push(f))
                    .await
                    .expect("explicit terminal frame should succeed");
                server_task.await.unwrap();

                let kinds: Vec<&str> = emitted.iter().map(|f| f.kind.as_str()).collect();
                assert_eq!(kinds, vec!["headers", expected_last.as_str()]);
            }
        });
    }

    #[test]
    fn sse_stream_errors_on_eof_before_headers() {
        let rt = test_runtime();
        rt.block_on(async {
            let (client, mut server) = tokio::io::duplex(4096);
            let server_task = tokio::spawn(async move {
                let _req = read_json_frame(&mut server).await.unwrap().unwrap();
                drop(server);
            });

            let cancel = AtomicBool::new(false);
            let mut emitted = Vec::new();
            let err = run_sse_stream(client, &sample_request(), &cancel, |f| emitted.push(f))
                .await
                .expect_err("EOF before headers must surface error");
            server_task.await.unwrap();

            assert!(err.contains("before response headers"));
            assert!(emitted.is_empty());
        });
    }

    #[test]
    fn sse_stream_abort_drops_pipe_and_cleans_map() {
        let rt = test_runtime();
        rt.block_on(async {
            let (client, mut server) = tokio::io::duplex(4096);
            let sse_streams: SseStreamMap = Arc::new(Mutex::new(HashMap::new()));
            let stream_id = "s-abort-test".to_string();
            let cancel = Arc::new(AtomicBool::new(false));
            let task_cancel = cancel.clone();
            let task_map = sse_streams.clone();
            let task_id = stream_id.clone();

            let task = tokio::spawn(async move {
                let _cleanup = SseMapCleanupGuard {
                    sse_streams: task_map,
                    stream_id: task_id,
                    cancel: task_cancel.clone(),
                };
                let _ = run_sse_stream(client, &sample_request(), &task_cancel, |_| {}).await;
            });

            let handle = SseStreamHandle {
                cancel: cancel.clone(),
                task: tauri::async_runtime::JoinHandle::Tokio(task),
            };
            sse_streams.lock().unwrap().insert(stream_id.clone(), handle);

            // Wait until the client wrote its request frame and is now blocked reading.
            let _req = read_json_frame(&mut server).await.unwrap().unwrap();
            write_json_frame(
                &mut server,
                &serde_json::json!({ "type": "headers", "status": 200 }),
            )
            .await
            .unwrap();

            // Abort like desktop_sse_close does.
            let removed = sse_streams.lock().unwrap().remove(&stream_id).unwrap();
            removed.abort();

            // Server writing/reading should observe closed peer promptly (client pipe dropped).
            let closed = tokio::time::timeout(Duration::from_secs(2), async {
                let mut buf = [0u8; 1];
                server.read(&mut buf).await
            })
            .await
            .expect("peer drop must not hang")
            .expect("read after peer drop");
            assert_eq!(closed, 0);
            assert!(sse_streams.lock().unwrap().is_empty());
        });
    }
}
