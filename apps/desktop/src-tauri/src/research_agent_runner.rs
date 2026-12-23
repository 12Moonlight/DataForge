use super::{DesktopDiagnostic, WorkspacePreference};
use portable_pty::{Child, CommandBuilder, MasterPty, PtySize};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use tauri::{Emitter, State};

#[derive(Default)]
pub(super) struct Paper2ExecAgentController {
    active: Mutex<HashMap<String, ActiveRun>>,
}

struct ActiveRun {
    pid: u32,
    cancelled: Arc<AtomicBool>,
}

impl Paper2ExecAgentController {
    pub(super) fn new() -> Self {
        Self::default()
    }

    pub(super) fn shutdown(&self) {
        let entries: Vec<(u32, Arc<AtomicBool>)> = self
            .active
            .lock()
            .map(|mut map| {
                map.drain()
                    .map(|(_, run)| (run.pid, run.cancelled))
                    .collect()
            })
            .unwrap_or_default();
        for (pid, cancelled) in entries {
            cancelled.store(true, Ordering::SeqCst);
            kill_pid(pid);
        }
    }

    fn register(&self, run_id: &str, pid: u32, cancelled: Arc<AtomicBool>) {
        if let Ok(mut map) = self.active.lock() {
            map.insert(run_id.to_string(), ActiveRun { pid, cancelled });
        }
    }

    fn remove(&self, run_id: &str) {
        if let Ok(mut map) = self.active.lock() {
            map.remove(run_id);
        }
    }

    fn cancel(&self, run_id: &str) -> bool {
        let target = self
            .active
            .lock()
            .ok()
            .and_then(|map| map.get(run_id).map(|r| (r.pid, Arc::clone(&r.cancelled))));
        if let Some((pid, cancelled)) = target {
            cancelled.store(true, Ordering::SeqCst);
            kill_pid(pid);
            true
        } else {
            false
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct ChatTurn {
    role: String,
    content: String,
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct AgentRunRequest {
    run_id: String,
    #[serde(default)]
    project_id: Option<String>,
    engine: String,
    prompt: String,
    #[serde(default)]
    history: Vec<ChatTurn>,
}

#[derive(Debug, Clone, Serialize)]
pub(crate) struct EngineInfo {
    pub(crate) vendor: &'static str,
    pub(crate) install_supported: bool,
    pub(crate) install_hint: &'static str,
    pub(crate) docs_url: &'static str,
    pub(crate) id: String,
    pub(crate) label: String,
    pub(crate) available: bool,
    pub(crate) executable_path: Option<String>,
    pub(crate) kind: &'static str,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum ParsedEvent {
    Log { phase: String, text: String, refresh: bool },
    Delta { text: String },
    Message { text: String },
}

fn diag(code: &str, message: impl Into<String>) -> DesktopDiagnostic {
    DesktopDiagnostic {
        code: code.to_string(),
        severity: "error".into(),
        summary: message.into(),
        plugin_invocation: None,
    }
}

pub(crate) fn validate_project_id(project_id: &str) -> Result<&str, DesktopDiagnostic> {
    let trimmed = project_id.trim();
    if trimmed.is_empty()
        || !trimmed
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err(diag(
            "invalid_project_id",
            "Project ID must be non-empty ASCII alphanumeric, underscore, or hyphen.",
        ));
    }
    Ok(trimmed)
}

fn extra_bin_dirs() -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    #[cfg(unix)]
    {
        if let Some(home) = std::env::var_os("HOME").map(PathBuf::from) {
            dirs.push(home.join(".local").join("bin"));
            dirs.push(home.join(".npm-global").join("bin"));
            dirs.push(home.join(".bun").join("bin"));
            dirs.push(home.join(".cargo").join("bin"));
            dirs.push(home.join("bin"));
            #[cfg(target_os = "macos")]
            for path in [
                ".antigravity/bin", ".gemini/antigravity/bin",
                "Applications/Gemini.app/Contents/Helpers",
                "Applications/Antigravity.app/Contents/Helpers",
            ] {
                dirs.push(home.join(path));
            }
        }
        #[cfg(target_os = "macos")]
        {
            dirs.push(PathBuf::from("/Applications/Gemini.app/Contents/Helpers"));
            dirs.push(PathBuf::from("/Applications/Antigravity.app/Contents/Helpers"));
        }
        dirs.push(PathBuf::from("/opt/homebrew/bin"));
        dirs.push(PathBuf::from("/usr/local/bin"));
    }
    #[cfg(windows)]
    {
        if let Some(appdata) = std::env::var_os("APPDATA").map(PathBuf::from) {
            dirs.push(appdata.join("npm"));
        }
        if let Some(local) = std::env::var_os("LOCALAPPDATA") {
            dirs.push(PathBuf::from(local).join("Programs").join("Antigravity"));
        }
        if let Some(profile) = std::env::var_os("USERPROFILE").map(PathBuf::from) {
            dirs.push(profile.join(".local").join("bin"));
            dirs.push(profile.join(".cargo").join("bin"));
            dirs.push(profile.join(".bun").join("bin"));
        }
    }
    dirs
}

pub(crate) fn augmented_path(base: Option<&std::ffi::OsStr>, extras: &[PathBuf]) -> std::ffi::OsString {
    let mut paths: Vec<PathBuf> = base
        .map(|b| std::env::split_paths(b).collect())
        .unwrap_or_default();
    for dir in extras {
        if !paths.iter().any(|existing| existing == dir) {
            paths.push(dir.clone());
        }
    }
    std::env::join_paths(paths).unwrap_or_else(|_| base.unwrap_or_default().to_os_string())
}

fn find_executable(name: &str) -> Option<PathBuf> {
    let mut search_dirs: Vec<PathBuf> = std::env::var_os("PATH")
        .map(|p| std::env::split_paths(&p).collect())
        .unwrap_or_default();
    for extra in extra_bin_dirs() {
        if !search_dirs.iter().any(|d| d == &extra) {
            search_dirs.push(extra);
        }
    }
    #[cfg(windows)]
    let candidates = [
        format!("{name}.exe"),
        format!("{name}.cmd"),
        format!("{name}.bat"),
        name.to_string(),
    ];
    #[cfg(not(windows))]
    let candidates = [name.to_string()];

    for dir in search_dirs {
        for cand in &candidates {
            let full = dir.join(cand);
            if full.is_file() {
                return Some(full);
            }
        }
    }
    None
}

fn engine_display_label(id: &str) -> &'static str {
    match id {
        "agy" => "Antigravity CLI",
        "codex" => "Codex CLI",
        "claude" => "Claude Code CLI",
        "gemini" => "Gemini CLI",
        _ => "Agent CLI",
    }
}

fn resolve_cli_command(app: &tauri::AppHandle) -> String {
    if let Ok(sidecar) = super::resource_sidecar_path(app) {
        if sidecar.is_file() {
            return format!("\"{}\" --cli", sidecar.display());
        }
    }
    "dataforge".to_string()
}

fn resolve_workspace_path(
    preferences: &State<'_, Arc<Mutex<WorkspacePreference>>>,
) -> Result<String, DesktopDiagnostic> {
    let guard = preferences
        .lock()
        .map_err(|_| diag("workspace_lock_error", "Workspace preference lock poisoned"))?;
    let path = guard
        .workspace
        .as_deref()
        .and_then(Path::to_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| diag("workspace_not_set", "No active workspace selected."))?;
    Ok(path.to_string())
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let mut chars = text.chars();
    let collected: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{collected}…")
    } else {
        collected
    }
}

fn read_project_snapshot(workspace: &str, project_id: &str) -> String {
    let path = Path::new(workspace)
        .join("research_map")
        .join(format!("{project_id}.json"));
    let Ok(raw) = fs::read_to_string(&path) else {
        return "(Project file not found yet; inspect via CLI.)".to_string();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return truncate_chars(&raw, 4000);
    };
    let summary = json!({
        "id": val.get("id").cloned().unwrap_or(Value::Null),
        "title": val.get("title").cloned().unwrap_or(Value::Null),
        "schema_version": val.get("schema_version").cloned().unwrap_or(Value::Null),
        "revision": val.get("revision").cloned().unwrap_or(Value::Null),
        "sources": val.get("sources").cloned().unwrap_or(Value::Null),
        "claims_count": val.get("claims").and_then(Value::as_array).map(|a| a.len()).unwrap_or(0),
        "branches": val.get("branches").cloned().unwrap_or(Value::Null),
    });
    let pretty = serde_json::to_string_pretty(&summary).unwrap_or_default();
    truncate_chars(&pretty, 4000)
}

pub(crate) fn build_agent_prompt(
    workspace: &str,
    project_id: Option<&str>,
    cli_command: &str,
    engine_label: &str,
    snapshot: &str,
    history: &[ChatTurn],
    user_prompt: &str,
) -> String {
    let mut out = String::new();
    if let Some(project_id) = project_id {
        out.push_str(&format!(
            "You are operating inside DataForge Paper2Exec as {engine_label}.\n"
        ));
        out.push_str(&format!("Workspace path: {workspace}\n"));
        out.push_str(&format!("Project ID: {project_id}\n"));
        out.push_str(&format!("DataForge CLI: {cli_command}\n\n"));
        out.push_str("Rules:\n");
        out.push_str(&format!(
            "1. First register or heartbeat your session using:\n   {cli_command} research-map session-register --workspace \"{workspace}\" --agent-name \"{engine_label}-InApp\" --client-kind cli --project-id {project_id} --json\n"
        ));
        out.push_str(&format!(
            "2. Use `{cli_command} research-map <subcommand> --workspace \"{workspace}\" ... --json` (e.g. inspect, fidelity-put, compile-put, revision-propose, smoke-check, hypothesis-add, negative-result-add) to inspect and update this project.\n"
        ));
        out.push_str(
            "3. NEVER call `approve-bundle` or self-approve compiled bundles. Always leave compiled artifacts at `awaiting_human_approval` so the human approves and runs them in Phase 3 Sandbox.\n",
        );
        out.push_str("4. Reply concisely and clearly in the same language as the user's request.\n\n");
        out.push_str("Current project snapshot:\n");
        out.push_str(snapshot);
        out.push_str("\n\n");
    } else {
        out.push_str(&format!(
            "You are operating in general workspace mode inside DataForge Desktop as {engine_label}.\nWorkspace path: {workspace}\nDataForge CLI: {cli_command}\n"
        ));
        out.push_str("Reply concisely in the user's language. NEVER call `approve-bundle` or self-approve compiled bundles. Leave them at `awaiting_human_approval`.\n\n");
    }

    let recent_start = history.len().saturating_sub(6);
    if recent_start < history.len() {
        out.push_str("Recent conversation:\n");
        for turn in &history[recent_start..] {
            let role = if turn.role == "user" { "User" } else { "Agent" };
            out.push_str(&format!("{role}: {}\n", truncate_chars(&turn.content, 1200)));
        }
        out.push('\n');
    }

    out.push_str("User request:\n");
    out.push_str(user_prompt.trim());
    out.push('\n');
    out
}

fn summarize_shell_command(cmd: &str) -> String {
    let cmd = cmd.trim();
    let cmd = cmd.strip_prefix("/bin/zsh -lc ")
        .or_else(|| cmd.strip_prefix("/bin/sh -c "))
        .unwrap_or(cmd).trim();
    let cmd = ['\'', '"'].into_iter()
        .find_map(|q| cmd.strip_prefix(q)?.strip_suffix(q))
        .unwrap_or(cmd);
    let normalized = cmd.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut summary = normalized.as_str();
    let short;
    if let Some((path, args)) = normalized.split_once(" --cli ") {
        let path = path.trim_matches(['\'', '"']);
        if (path.starts_with('/') || path == "dataforge-sidecar")
            && path.ends_with("dataforge-sidecar") {
            short = format!("dataforge {args}");
            summary = &short;
        }
    }
    truncate_chars(summary, 139)
}

pub(crate) fn parse_codex_jsonl_line(line: &str) -> Vec<ParsedEvent> {
    let Ok(val) = serde_json::from_str::<Value>(line) else {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            return Vec::new();
        }
        return vec![ParsedEvent::Log {
            phase: "stdout".to_string(),
            text: truncate_chars(trimmed, 800),
            refresh: false,
        }];
    };

    let event_type = val.get("type").and_then(Value::as_str).unwrap_or("");
    let item = val.get("item");
    match event_type {
        "item.started" | "item.completed" => {
            let Some(item) = item else {
                return Vec::new();
            };
            let item_type = item.get("type").and_then(Value::as_str).unwrap_or("");
            match item_type {
                "command_execution" => {
                    let cmd = item.get("command").and_then(Value::as_str).unwrap_or("");
                    if event_type == "item.started" {
                        vec![ParsedEvent::Log {
                            phase: "command".to_string(),
                            text: format!("$ {}", summarize_shell_command(cmd)),
                            refresh: false,
                        }]
                    } else {
                        let status = item.get("exit_code").and_then(Value::as_i64);
                        let exit_code = status
                            .map(|c| format!(" (exit {c})"))
                            .unwrap_or_default();
                        let agg = item
                            .get("aggregated_output")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        let mut text = format!("$ {}{exit_code}", summarize_shell_command(cmd));
                        if status != Some(0) && !agg.is_empty() {
                            text.push('\n');
                            text.push_str(&truncate_chars(agg, 199));
                        }
                        vec![ParsedEvent::Log {
                            phase: "command".to_string(),
                            text,
                            refresh: true,
                        }]
                    }
                }
                "reasoning" if event_type == "item.completed" => {
                    let text = item
                        .get("text")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    if text.is_empty() {
                        Vec::new()
                    } else {
                        vec![ParsedEvent::Log {
                            phase: "reasoning".to_string(),
                            text: truncate_chars(text, 600),
                            refresh: false,
                        }]
                    }
                }
                "agent_message" if event_type == "item.completed" => {
                    let text = item.get("text").and_then(Value::as_str).unwrap_or("").trim();
                    if text.is_empty() {
                        Vec::new()
                    } else {
                        vec![ParsedEvent::Message {
                            text: text.to_string(),
                        }]
                    }
                }
                _ => Vec::new(),
            }
        }
        "error" | "turn.failed" => {
            let msg = val
                .get("message")
                .and_then(Value::as_str)
                .or_else(|| val.get("error").and_then(|e| e.get("message")).and_then(Value::as_str))
                .unwrap_or(line);
            vec![ParsedEvent::Log {
                phase: "error".to_string(),
                text: truncate_chars(msg, 600),
                refresh: false,
            }]
        }
        _ => Vec::new(),
    }
}

pub(crate) fn parse_claude_stream_line(line: &str) -> Vec<ParsedEvent> {
    let Ok(val) = serde_json::from_str::<Value>(line) else {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            return Vec::new();
        }
        return vec![ParsedEvent::Log {
            phase: "stdout".to_string(),
            text: truncate_chars(trimmed, 800),
            refresh: false,
        }];
    };
    let mut events = Vec::new();
    let msg_type = val.get("type").and_then(Value::as_str).unwrap_or("");
    if msg_type == "assistant" {
        if let Some(content) = val
            .get("message")
            .and_then(|m| m.get("content"))
            .and_then(Value::as_array)
        {
            for block in content {
                match block.get("type").and_then(Value::as_str).unwrap_or("") {
                    "text" => {
                        if let Some(t) = block.get("text").and_then(Value::as_str) {
                            let trimmed = t.trim();
                            if !trimmed.is_empty() {
                                events.push(ParsedEvent::Message {
                                    text: trimmed.to_string(),
                                });
                            }
                        }
                    }
                    "tool_use" => {
                        let name = block.get("name").and_then(Value::as_str).unwrap_or("tool");
                        let input = block
                            .get("input")
                            .map(|v| truncate_chars(&v.to_string(), 300))
                            .unwrap_or_default();
                        events.push(ParsedEvent::Log {
                            phase: "command".to_string(),
                            text: format!("Tool {name}: {input}"),
                            refresh: false,
                        });
                    }
                    _ => {}
                }
            }
        }
    } else if msg_type == "user" {
        if let Some(content) = val
            .get("message")
            .and_then(|m| m.get("content"))
            .and_then(Value::as_array)
        {
            for block in content {
                if block.get("type").and_then(Value::as_str) == Some("tool_result") {
                    let body = block
                        .get("content")
                        .and_then(Value::as_str)
                        .unwrap_or("(tool result)");
                    events.push(ParsedEvent::Log {
                        phase: "command".to_string(),
                        text: truncate_chars(body, 500),
                        refresh: true,
                    });
                }
            }
        }
    } else if msg_type == "result" {
        if let Some(text) = val.get("result").and_then(Value::as_str) {
            let trimmed = text.trim();
            if !trimmed.is_empty() {
                events.push(ParsedEvent::Message {
                    text: trimmed.to_string(),
                });
            }
        }
    }
    events
}

fn parse_agy_stream_line(line: &str) -> Vec<ParsedEvent> {
    let Ok(value) = serde_json::from_str::<Value>(line) else { return vec![] };
    match value["event"].as_str() {
        Some("step_update") => {
            let step = &value["step_update"];
            match step["step_type"].as_str() {
                None | Some("user_input") => vec![],
                Some("agent_response") => step["text_delta"].as_str()
                    .filter(|text| !text.is_empty())
                    .map(|text| ParsedEvent::Delta { text: text.into() })
                    .into_iter().collect(),
                Some(tool) => {
                    let state = step["state"].as_str().unwrap_or_default();
                    vec![ParsedEvent::Log {
                        phase: "command".into(),
                        text: format!("{tool} {state}"),
                        refresh: state == "DONE",
                    }]
                }
            }
        }
        Some("error") => vec![ParsedEvent::Log {
            phase: "error".into(),
            text: value["error"]["message"].as_str()
                .or_else(|| value["error"].as_str())
                .or_else(|| value["message"].as_str())
                .unwrap_or("Antigravity CLI error").into(),
            refresh: false,
        }],
        _ => vec![],
    }
}

fn parse_engine_stdout_line(engine: &str, line: &str) -> Vec<ParsedEvent> {
    match engine {
        "agy" => parse_agy_stream_line(line),
        "codex" => parse_codex_jsonl_line(line),
        "claude" => parse_claude_stream_line(line),
        _ => {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                Vec::new()
            } else {
                vec![ParsedEvent::Message {
                    text: trimmed.to_string(),
                }]
            }
        }
    }
}

fn emit_agent_event(app: &tauri::AppHandle, payload: Value) {
    let _ = app.emit("dataforge:research-agent-event", payload);
}

fn kill_pid(pid: u32) {
    #[cfg(unix)]
    {
        let _ = Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

const AGY_DOWNLOAD: &str = "https://antigravity.google/download";

pub(crate) fn engine_catalog() -> Vec<EngineInfo> {
    [
        ("agy", "Google Antigravity", "agy install / https://antigravity.google/download", AGY_DOWNLOAD),
        ("codex", "OpenAI", "npm install -g @openai/codex", "https://developers.openai.com/codex/cli/"),
        ("claude", "Anthropic", "npm install -g @anthropic-ai/claude-code", "https://code.claude.com/docs/en/overview"),
        ("gemini", "Google", "npm install -g @google/gemini-cli", "https://github.com/google-gemini/gemini-cli"),
    ].into_iter().map(|(id, vendor, install_hint, docs_url)| {
        let found = find_executable(id);
        EngineInfo {
            id: id.into(), label: engine_display_label(id).into(),
            available: found.is_some(), executable_path: found.map(|p| p.display().to_string()),
            kind: "cli", vendor, install_supported: true, install_hint, docs_url,
        }
    }).collect()
}

#[tauri::command]
pub(super) async fn research_agent_install(
    app: tauri::AppHandle,
    controller: State<'_, Arc<Paper2ExecAgentController>>,
    run_id: String,
    engine: String,
) -> Result<Value, DesktopDiagnostic> {
    if run_id.trim().is_empty() {
        return Err(diag("invalid_run_id", "Run ID cannot be empty."));
    }
    let package = match engine.as_str() {
        "agy" => None,
        "codex" => Some("@openai/codex"),
        "claude" => Some("@anthropic-ai/claude-code"),
        "gemini" => Some("@google/gemini-cli"),
        _ => return Err(diag("invalid_engine", "Unsupported CLI engine.")),
    };
    let mut command = if let Some(package) = package {
        let npm = find_executable("npm").ok_or_else(|| diag("npm_missing", "Install Node.js and npm first."))?;
        let mut cmd = Command::new(npm);
        cmd.args(["install", "-g", package]);
        cmd
    } else if let Some(agy) = find_executable("agy") {
        let mut cmd = Command::new(agy);
        cmd.arg("install");
        cmd
    } else {
        return Ok(json!({
            "run_id": run_id, "started": false, "open_url": AGY_DOWNLOAD,
            "message": "Download Antigravity from https://antigravity.google/download to install Antigravity CLI (agy)."
        }));
    };
    let child = command
        .env("PATH", augmented_path(std::env::var_os("PATH").as_deref(), &extra_bin_dirs()))
        .stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().map_err(|err| diag("install_spawn_failed", err.to_string()))?;
    monitor_process(app, controller, run_id, None, engine, child, true)
}

#[tauri::command]
pub(super) async fn research_agent_engines(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
) -> Result<Value, DesktopDiagnostic> {
    let workspace_path = resolve_workspace_path(&preferences).unwrap_or_default();
    let cli_command = resolve_cli_command(&app);
    let engines = engine_catalog();
    Ok(json!({
        "engines": engines,
        "workspace_path": workspace_path,
        "cli_command": cli_command,
    }))
}

#[tauri::command]
pub(super) async fn research_agent_run(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    controller: State<'_, Arc<Paper2ExecAgentController>>,
    request: AgentRunRequest,
) -> Result<Value, DesktopDiagnostic> {
    let project_id = request.project_id.as_deref()
        .filter(|id| !id.trim().is_empty())
        .map(validate_project_id)
        .transpose()?
        .map(str::to_owned);
    let run_id = request.run_id.trim().to_string();
    if run_id.is_empty() {
        return Err(diag("invalid_run_id", "Run ID cannot be empty."));
    }
    let prompt = request.prompt.trim().to_string();
    if prompt.is_empty() {
        return Err(diag("invalid_prompt", "Prompt cannot be empty."));
    }
    let engine = request.engine.trim().to_lowercase();
    if !matches!(engine.as_str(), "agy" | "codex" | "claude" | "gemini") {
        return Err(diag("invalid_engine", format!("Unsupported CLI engine: {engine}")));
    }
    let executable = find_executable(&engine).ok_or_else(|| {
        diag(
            "engine_not_found",
            format!("{} is not installed or not found on PATH.", engine_display_label(&engine)),
        )
    })?;
    let workspace = resolve_workspace_path(&preferences)?;
    let cli_command = resolve_cli_command(&app);
    let snapshot = project_id.as_deref()
        .map(|id| read_project_snapshot(&workspace, id))
        .unwrap_or_default();
    let composed_prompt = build_agent_prompt(
        &workspace,
        project_id.as_deref(),
        &cli_command,
        engine_display_label(&engine),
        &snapshot,
        &request.history,
        &prompt,
    );

    let mut command = Command::new(&executable);
    command
        .current_dir(&workspace)
        .env("PATH", augmented_path(std::env::var_os("PATH").as_deref(), &extra_bin_dirs()))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let write_prompt_to_stdin = match engine.as_str() {
        "agy" => {
            command.args(["--output-format", "stream-json", "--disable-slash-commands",
                "--mode", "auto", "-p", &composed_prompt]);
            false
        }
        "codex" => {
            command.args([
                "exec",
                "--json",
                "--skip-git-repo-check",
                "-C",
                &workspace,
                "-s",
                "workspace-write",
                "-c",
                "approval_policy=\"never\"",
                "-",
            ]);
            true
        }
        "claude" => {
            command.args(["-p", "--output-format", "stream-json", "--verbose"]);
            true
        }
        "gemini" => {
            if composed_prompt.len() < 32_000 {
                command.args(["-p", &composed_prompt]);
                false
            } else {
                command.args(["-p", "-"]);
                true
            }
        }
        _ => true,
    };

    let mut child = command
        .spawn()
        .map_err(|err| diag("agent_spawn_failed", format!("Failed to start {engine}: {err}")))?;
    if write_prompt_to_stdin {
        if let Some(mut stdin) = child.stdin.take() {
            let prompt_bytes = composed_prompt.into_bytes();
            let _ = thread::spawn(move || {
                let _ = stdin.write_all(&prompt_bytes);
                let _ = stdin.flush();
            });
        }
    } else {
        drop(child.stdin.take());
    }

    monitor_process(app, controller, run_id, project_id, engine, child, false)
}

fn monitor_process(
    app: tauri::AppHandle,
    controller: State<'_, Arc<Paper2ExecAgentController>>,
    run_id: String,
    project_id: Option<String>,
    engine: String,
    mut child: std::process::Child,
    installing: bool,
) -> Result<Value, DesktopDiagnostic> {
    let cancelled = Arc::new(AtomicBool::new(false));
    controller.register(&run_id, child.id(), Arc::clone(&cancelled));
    emit_agent_event(
        &app,
        json!({
            "run_id": run_id,
            "project_id": project_id.as_deref(),
            "kind": "started",
            "engine": engine,
        }),
    );

    let controller_ref = Arc::clone(controller.inner());
    let app_for_thread = app.clone();
    let run_id_ret = run_id.clone();

    thread::spawn(move || {
        let stdout = child.stdout.take();
        let stderr = child.stderr.take();

        let err_app = app_for_thread.clone();
        let err_run = run_id.clone();
        let err_proj = project_id.clone();
        let stderr_handle = thread::spawn(move || {
            let mut last_err = String::new();
            if let Some(pipe) = stderr {
                for line in BufReader::new(pipe).lines().map_while(Result::ok) {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    last_err = truncate_chars(trimmed, 400);
                    emit_agent_event(
                        &err_app,
                        json!({
                            "run_id": err_run,
                            "project_id": err_proj.as_deref(),
                            "kind": "log",
                            "phase": "stderr",
                            "text": last_err,
                        }),
                    );
                }
            }
            last_err
        });

        let mut structured_messages: Vec<String> = Vec::new();
        let mut fallback_lines: Vec<String> = Vec::new();

        if let Some(pipe) = stdout {
            for line in BufReader::new(pipe).lines().map_while(Result::ok) {
                if installing {
                    emit_agent_event(&app_for_thread, json!({
                        "run_id": run_id, "kind": "log", "phase": "install", "text": line,
                    }));
                    continue;
                }
                for ev in parse_engine_stdout_line(&engine, &line) {
                    match ev {
                        ParsedEvent::Log {
                            phase,
                            text,
                            refresh,
                        } => {
                            if phase == "stdout" {
                                fallback_lines.push(text.clone());
                            }
                            emit_agent_event(
                                &app_for_thread,
                                json!({
                                    "run_id": run_id,
                                    "project_id": project_id.as_deref(),
                                    "kind": "log",
                                    "phase": phase,
                                    "text": text,
                                }),
                            );
                            if refresh && project_id.is_some() {
                                let _ = app_for_thread.emit(
                                    "dataforge:research-changed",
                                    json!({ "project_id": project_id.as_deref() }),
                                );
                            }
                        }
                        ParsedEvent::Delta { text } => {
                            if structured_messages.is_empty() {
                                structured_messages.push(String::new());
                            }
                            structured_messages[0].push_str(&text);
                            emit_agent_event(&app_for_thread, json!({
                                "run_id": run_id, "project_id": project_id,
                                "kind": "delta", "text": text,
                            }));
                        }
                        ParsedEvent::Message { text } => {
                            structured_messages.push(text.clone());
                            emit_agent_event(
                                &app_for_thread,
                                json!({
                                    "run_id": run_id,
                                    "project_id": project_id.as_deref(),
                                    "kind": "message",
                                    "text": text,
                                }),
                            );
                        }
                    }
                }
            }
        }

        let status = child.wait();
        let last_stderr = stderr_handle.join().unwrap_or_default();
        controller_ref.remove(&run_id);

        if project_id.is_some() {
            let _ = app_for_thread.emit(
                "dataforge:research-changed",
                json!({ "project_id": project_id.as_deref() }),
            );
        }

        let exit_code = status.ok().and_then(|s| s.code());
        let was_cancelled = cancelled.load(Ordering::SeqCst);
        let final_text = if !structured_messages.is_empty() {
            structured_messages.join("\n\n")
        } else {
            fallback_lines.join("\n")
        };

        if was_cancelled {
            emit_agent_event(
                &app_for_thread,
                json!({
                    "run_id": run_id,
                    "project_id": project_id.as_deref(),
                    "kind": "cancelled",
                    "exit_code": exit_code,
                    "final_text": final_text,
                }),
            );
        } else {
            let ok = exit_code == Some(0);
            let error = if ok {
                None
            } else if !last_stderr.is_empty() {
                Some(last_stderr)
            } else {
                Some(format!("Process exited with code {}", exit_code.unwrap_or(-1)))
            };
            emit_agent_event(
                &app_for_thread,
                json!({
                    "run_id": run_id,
                    "project_id": project_id.as_deref(),
                    "kind": "done",
                    "ok": ok,
                    "exit_code": exit_code,
                    "final_text": final_text,
                    "error": error,
                }),
            );
        }
    });

    Ok(json!({ "run_id": run_id_ret, "started": true }))
}

#[tauri::command]
pub(super) async fn research_agent_cancel(
    controller: State<'_, Arc<Paper2ExecAgentController>>,
    run_id: String,
) -> Result<Value, DesktopDiagnostic> {
    let killed = controller.cancel(run_id.trim());
    Ok(json!({ "run_id": run_id.trim(), "cancelled": killed }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_project_ids() {
        assert_eq!(validate_project_id("rag_module-pdf-0y2w").unwrap(), "rag_module-pdf-0y2w");
        assert!(validate_project_id("").is_err());
        assert!(validate_project_id("../escape").is_err());
        assert!(validate_project_id("foo/bar").is_err());
        assert!(validate_project_id("has space").is_err());
    }

    #[test]
    fn engine_catalog_includes_agy_codex_claude_gemini() {
        let catalog = engine_catalog();
        assert_eq!(catalog.iter().map(|e| e.id.as_str()).collect::<Vec<_>>(),
            ["agy", "codex", "claude", "gemini"]);
    }

    #[test]
    fn parses_agy_stream_json_events() {
        let step = |kind: &str| parse_agy_stream_line(&json!({
            "event":"step_update","step_update":{"step_type":kind,"state":"DONE","text_delta":"OK\n"}
        }).to_string());
        assert_eq!(step("agent_response"), vec![ParsedEvent::Delta { text: "OK\n".into() }]);
        assert!(step("user_input").is_empty());
        assert!(matches!(&step("tool")[..], [ParsedEvent::Log { phase, refresh:true, .. }] if phase == "command"));
        assert!(matches!(&parse_agy_stream_line(r#"{"event":"error","error":"oops"}"#)[..],
            [ParsedEvent::Log { phase, text, refresh:false }] if phase == "error" && text == "oops"));
        assert!(parse_agy_stream_line(r#"{"event":"result","result":{"response":"OK"}}"#).is_empty());
    }

    #[test]
    fn concise_command_activity() {
        assert_eq!(summarize_shell_command(
            r#"/bin/zsh -lc '"/opt/Data Forge/dataforge-sidecar" --cli   inspect'"#
        ), "dataforge inspect");
        assert_eq!(summarize_shell_command("/bin/sh -c \"echo\n hi\""), "echo hi");
        assert_eq!(summarize_shell_command(&"đ".repeat(180)).chars().count(), 140);
        let mut event = serde_json::json!({
            "type": "item.started",
            "item": {"type":"command_execution", "command":"/bin/sh -c 'echo hi'"}
        });
        assert_eq!(parse_codex_jsonl_line(&event.to_string()), vec![ParsedEvent::Log {
            phase: "command".into(), text: "$ echo hi".into(), refresh: false,
        }]);
        event["type"] = "item.completed".into();
        event["item"]["exit_code"] = 1.into();
        event["item"]["aggregated_output"] = format!("  {}", "đ".repeat(300)).into();
        assert_eq!(parse_codex_jsonl_line(&event.to_string()), vec![ParsedEvent::Log {
            phase: "command".into(), text: format!("$ echo hi (exit 1)\n{}…", "đ".repeat(199)), refresh: true,
        }]);
    }

    #[test]
    fn parses_codex_jsonl_events() {
        let msg = r#"{"type":"item.completed","item":{"type":"agent_message","text":"Done analyzing."}}"#;
        assert_eq!(
            parse_codex_jsonl_line(msg),
            vec![ParsedEvent::Message {
                text: "Done analyzing.".to_string()
            }]
        );

        let cmd = r#"{"type":"item.completed","item":{"type":"command_execution","command":"dataforge research-map inspect","exit_code":0,"aggregated_output":"ok"}}"#;
        let parsed = parse_codex_jsonl_line(cmd);
        assert_eq!(parsed.len(), 1);
        match &parsed[0] {
            ParsedEvent::Log {
                phase,
                text,
                refresh,
            } => {
                assert_eq!(phase, "command");
                assert_eq!(text, "$ dataforge research-map inspect (exit 0)");
                assert!(*refresh);
            }
            _ => panic!("expected log event"),
        }

        let reasoning = r#"{"type":"item.completed","item":{"type":"reasoning","text":"Checking equations"}}"#;
        assert_eq!(
            parse_codex_jsonl_line(reasoning),
            vec![ParsedEvent::Log {
                phase: "reasoning".to_string(),
                text: "Checking equations".to_string(),
                refresh: false,
            }]
        );

        let err = r#"{"type":"error","message":"boom"}"#;
        assert_eq!(
            parse_codex_jsonl_line(err),
            vec![ParsedEvent::Log {
                phase: "error".to_string(),
                text: "boom".to_string(),
                refresh: false,
            }]
        );

        let plain = "plain stdout line";
        assert_eq!(
            parse_codex_jsonl_line(plain),
            vec![ParsedEvent::Log {
                phase: "stdout".to_string(),
                text: "plain stdout line".to_string(),
                refresh: false,
            }]
        );
    }

    #[test]
    fn build_prompt_includes_workspace_and_no_auto_approve_rule() {
        let p = build_agent_prompt(
            "/tmp/ws",
            Some("demo-proj"),
            "dataforge",
            "Codex CLI",
            "{\"id\":\"demo-proj\"}",
            &[],
            "Extract claims",
        );
        assert!(p.contains("/tmp/ws"));
        assert!(p.contains("demo-proj"));
        assert!(p.contains("NEVER call `approve-bundle`"));
        assert!(p.contains("awaiting_human_approval"));
        assert!(p.contains("Extract claims"));
    }

    #[test]
    fn workspace_prompt_omits_project_context() {
        let p = build_agent_prompt("/tmp/ws", None, "dforge", "Codex CLI", "hidden", &[], "Hello");
        assert!(p.contains("general workspace mode"));
        assert!(p.contains("/tmp/ws"));
        assert!(p.contains("DataForge CLI: dforge"));
        assert!(p.contains("Hello"));
        assert!(!p.contains("session-register"));
        assert!(!p.contains("hidden"));
    }

    #[test]
    fn augmented_path_deduplicates() {
        let a = PathBuf::from("/usr/bin");
        let b = PathBuf::from("/opt/homebrew/bin");
        let base = std::env::join_paths([&a, &b]).unwrap();
        let joined = augmented_path(Some(base.as_os_str()), &[b.clone(), PathBuf::from("/custom/bin")]);
        let parts: Vec<PathBuf> = std::env::split_paths(&joined).collect();
        assert_eq!(parts.iter().filter(|p| **p == b).count(), 1);
        assert!(parts.contains(&PathBuf::from("/custom/bin")));
    }
}


struct PtySession {
    master: Box<dyn MasterPty + Send>,
    writer: Box<dyn Write + Send>,
    child: Box<dyn Child + Send + Sync>,
    identity: Arc<()>,
}

#[derive(Default)]
pub(super) struct AgentPtyController {
    sessions: Mutex<HashMap<String, PtySession>>,
    closing: AtomicBool,
}

fn pty_size(cols: u16, rows: u16) -> PtySize {
    PtySize {
        cols: cols.max(10),
        rows: rows.max(2),
        pixel_width: 0,
        pixel_height: 0,
    }
}

fn pty_program(engine: &str) -> Result<&str, DesktopDiagnostic> {
    match engine {
        "agy" | "claude" | "codex" | "gemini" => Ok(engine),
        "shell" => Ok(if cfg!(windows) {
            "powershell.exe"
        } else {
            "/bin/zsh"
        }),
        _ => Err(diag("invalid_engine", "Unknown terminal engine")),
    }
}

fn encode_pty(bytes: &[u8]) -> String {
    const TABLE: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let bits = u32::from_be_bytes([
            0,
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ]);
        for i in 0..4 {
            out.push(if i > chunk.len() {
                '='
            } else {
                TABLE[((bits >> (18 - 6 * i)) & 63) as usize] as char
            });
        }
    }
    out
}

fn pty_error(e: impl std::fmt::Display) -> DesktopDiagnostic {
    diag("agent_pty_error", e.to_string())
}

impl AgentPtyController {
    fn sessions(&self) -> std::sync::MutexGuard<'_, HashMap<String, PtySession>> {
        self.sessions.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn resize(&self, id: &str, cols: u16, rows: u16) -> Result<(), DesktopDiagnostic> {
        if let Some(session) = self.sessions().get(id) {
            session
                .master
                .resize(pty_size(cols, rows))
                .map_err(pty_error)?;
        }
        Ok(())
    }

    fn kill(&self, id: &str) -> Result<(), DesktopDiagnostic> {
        let mut sessions = self.sessions();
        if let Some(session) = sessions.get_mut(id) {
            if session.child.try_wait().map_err(pty_error)?.is_none() {
                session.child.kill().map_err(pty_error)?;
            }
            let mut session = sessions.remove(id).unwrap();
            drop(sessions);
            session.child.wait().map_err(pty_error)?;
        }
        Ok(())
    }

    pub(super) fn shutdown_all(&self) {
        self.closing.store(true, Ordering::Release);
        let ids: Vec<_> = self.sessions().keys().cloned().collect();
        for id in ids {
            let _ = self.kill(&id);
        }
    }
}

fn pty_launch_args(
    engine: &str,
    model: Option<&str>,
    effort: Option<&str>,
    mode: Option<&str>,
) -> Result<Vec<String>, DesktopDiagnostic> {
    fn clean(value: Option<&str>) -> Result<Option<&str>, DesktopDiagnostic> {
        let Some(raw) = value else { return Ok(None) };
        let value = raw.trim();
        if value.is_empty() {
            return Ok(None);
        }
        if value.starts_with('-') || raw.chars().any(char::is_control) {
            return Err(pty_error("Invalid terminal launch option"));
        }
        Ok(Some(value))
    }
    let (model, effort, mode) = (clean(model)?, clean(effort)?, clean(mode)?);
    let mut args = Vec::new();
    if let Some(m) = model {
        match engine {
            "agy" | "claude" => args.extend(["--model".to_owned(), m.to_owned()]),
            "codex" | "gemini" => args.extend(["-m".to_owned(), m.to_owned()]),
            _ => {}
        }
    }
    if let Some(e) = effort {
        match engine {
            "agy" => args.extend(["--effort".to_owned(), e.to_owned()]),
            "codex" => args.extend(["-c".to_owned(), format!("model_reasoning_effort={e}")]),
            _ => {}
        }
    }
    if let Some(m) = mode {
        match engine {
            "agy" => args.extend(["--mode".to_owned(), m.to_owned()]),
            "codex" => args.extend(["-s".to_owned(), m.to_owned()]),
            _ => {}
        }
    }
    Ok(args)
}

fn parse_agy_models_output(output: &str) -> Vec<Value> {
    output
        .lines()
        .filter_map(|line| {
            let (id, label) = line.split_once('\t')?;
            let (id, label) = (id.trim(), label.trim());
            if id.is_empty()
                || label.is_empty()
                || id.starts_with('-')
                || id.chars().any(char::is_control)
            {
                return None;
            }
            Some(json!({ "id": id, "label": label }))
        })
        .collect()
}

fn agy_models() -> Option<Vec<Value>> {
    use std::time::{Duration, Instant};
    let mut child = Command::new(find_executable("agy")?)
        .arg("models")
        .env(
            "PATH",
            augmented_path(std::env::var_os("PATH").as_deref(), &extra_bin_dirs()),
        )
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .spawn()
        .ok()?;
    let mut stdout = child.stdout.take()?;
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut text = String::new();
        if stdout.read_to_string(&mut text).is_ok() {
            let _ = tx.send(text);
        }
    });
    let deadline = Instant::now() + Duration::from_secs(4);
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => {
                let text = rx
                    .recv_timeout(deadline.saturating_duration_since(Instant::now()))
                    .ok()?;
                return Some(parse_agy_models_output(&text));
            }
            Ok(Some(_)) => return None,
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(25)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}

#[tauri::command]
pub(super) async fn research_agent_models(engine: String) -> Vec<Value> {
    let ids: &[&str] = match engine.as_str() {
        "agy" => {
            return tauri::async_runtime::spawn_blocking(agy_models)
                .await
                .ok()
                .flatten()
                .unwrap_or_default()
        }
        "codex" => &["gpt-6.3-astra", "gpt-5-codex", "gpt-5", "o3"],
        "claude" => &["sonnet", "opus", "haiku"],
        "gemini" => &["gemini-2.5-pro", "gemini-2.5-flash"],
        _ => &[],
    };
    ids.iter()
        .map(|id| json!({"id": id, "label": id}))
        .collect()
}

#[tauri::command]
pub(super) async fn research_agent_pty_start(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    controller: State<'_, Arc<AgentPtyController>>,
    session_id: String,
    engine: String,
    cols: u16,
    rows: u16,
    project_id: Option<String>,
    model: Option<String>,
    effort: Option<String>,
    mode: Option<String>,
) -> Result<(), DesktopDiagnostic> {
    if session_id.trim().is_empty() {
        return Err(pty_error("Missing session ID"));
    }
    let workspace = resolve_workspace_path(&preferences)?;
    let project_id = project_id.as_deref().map(validate_project_id).transpose()?.map(str::to_owned);
    let program = pty_program(&engine)?;
    let path = if engine == "shell" {
        PathBuf::from(program)
    } else {
        find_executable(program).ok_or_else(|| pty_error(format!("{program} is not installed")))?
    };
    let mut cmd = CommandBuilder::new(path);
    cmd.args(pty_launch_args(&engine, model.as_deref(), effort.as_deref(), mode.as_deref())?);
    cmd.cwd(&workspace);
    cmd.env("TERM", "xterm-256color");
    cmd.env("COLORTERM", "truecolor");
    cmd.env(
        "PATH",
        augmented_path(std::env::var_os("PATH").as_deref(), &extra_bin_dirs()),
    );
    cmd.env("DATAFORGE_WORKSPACE", &workspace);
    cmd.env("DATAFORGE_CLI", resolve_cli_command(&app));
    cmd.env_remove("DATAFORGE_PROJECT_ID");
    if let Some(id) = project_id.as_deref() {
        cmd.env("DATAFORGE_PROJECT_ID", id);
    }
    let controller = Arc::clone(controller.inner());
    let identity = Arc::new(());
    let pair = portable_pty::native_pty_system()
        .openpty(pty_size(cols, rows))
        .map_err(pty_error)?;
    let mut reader = pair.master.try_clone_reader().map_err(pty_error)?;
    let writer = pair.master.take_writer().map_err(pty_error)?;
    {
        let mut sessions = controller.sessions();
        if controller.closing.load(Ordering::Acquire) || sessions.contains_key(&session_id) {
            return Err(pty_error("Terminal unavailable or session already active"));
        }
        let child = pair.slave.spawn_command(cmd).map_err(pty_error)?;
        drop(pair.slave);
        sessions.insert(
            session_id.clone(),
            PtySession {
                master: pair.master,
                writer,
                child,
                identity: identity.clone(),
            },
        );
    }
    thread::spawn(move || {
        let mut buf = [0; 32768];
        loop {
            match reader.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    let _ = app.emit("dataforge:agent-pty-event", json!({
                        "session_id": session_id, "kind": "data", "data_b64": encode_pty(&buf[..n])
                    }));
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        let mut sessions = controller.sessions();
        let code = if sessions
            .get(&session_id)
            .is_some_and(|s| Arc::ptr_eq(&s.identity, &identity))
        {
            let mut session = sessions.remove(&session_id).unwrap();
            drop(sessions);
            session.child.wait().ok().map(|status| status.exit_code())
        } else {
            drop(sessions);
            None
        };
        let _ = app.emit(
            "dataforge:agent-pty-event",
            json!({
                "session_id": session_id, "kind": "exit", "exit_code": code
            }),
        );
        if project_id.is_some() {
            let _ = app.emit(
                "dataforge:research-changed",
                json!({"project_id": project_id}),
            );
        }
    });
    Ok(())
}

#[tauri::command]
pub(super) async fn research_agent_pty_write(
    controller: State<'_, Arc<AgentPtyController>>,
    session_id: String,
    data: String,
) -> Result<(), DesktopDiagnostic> {
    let mut sessions = controller.sessions();
    let writer = &mut sessions
        .get_mut(&session_id)
        .ok_or_else(|| pty_error("Terminal closed"))?
        .writer;
    writer
        .write_all(data.as_bytes())
        .and_then(|_| writer.flush())
        .map_err(pty_error)
}

#[tauri::command]
pub(super) async fn research_agent_pty_resize(
    controller: State<'_, Arc<AgentPtyController>>,
    session_id: String,
    cols: u16,
    rows: u16,
) -> Result<(), DesktopDiagnostic> {
    controller.resize(&session_id, cols, rows)
}

#[tauri::command]
pub(super) async fn research_agent_pty_kill(
    controller: State<'_, Arc<AgentPtyController>>,
    session_id: String,
) -> Result<(), DesktopDiagnostic> {
    controller.kill(&session_id)
}

#[cfg(test)]
mod pty_tests {
    use super::*;
    #[test]
    fn parses_agy_models() {
        assert_eq!(
            parse_agy_models_output("ignored\na\tAlpha\r\n\tbad\nb\t \nc\t Gamma "),
            vec![
                json!({"id":"a","label":"Alpha"}),
                json!({"id":"c","label":"Gamma"})
            ]
        );
    }

    #[test]
    fn maps_and_validates_launch_args() {
        let args = |engine| pty_launch_args(engine, Some(" m "), Some("high"), Some("plan")).unwrap();
        assert_eq!(
            args("agy"),
            ["--model", "m", "--effort", "high", "--mode", "plan"]
        );
        assert_eq!(
            args("codex"),
            ["-m", "m", "-c", "model_reasoning_effort=high", "-s", "plan"]
        );
        assert_eq!(args("claude"), ["--model", "m"]);
        assert_eq!(args("gemini"), ["-m", "m"]);
        assert!(args("shell").is_empty());
        assert!(pty_launch_args("agy", None, Some("  "), Some(""))
            .unwrap()
            .is_empty());
        assert!(pty_launch_args("agy", Some(" -x"), None, None).is_err());
        assert!(pty_launch_args("codex", None, Some("a\0b"), None).is_err());
        assert!(pty_launch_args("agy", None, None, Some("plan\n")).is_err());
    }

    #[test]
    fn base64_chunks() {
        for (raw, expected) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("ệ", "4buH"),
        ] {
            assert_eq!(encode_pty(raw.as_bytes()), expected);
        }
        assert_eq!(encode_pty(&[255, 255, 254]), "///+");
    }
    #[test]
    fn native_programs() {
        for id in ["agy", "codex", "claude", "gemini"] {
            assert_eq!(pty_program(id).ok(), Some(id));
        }
        assert_eq!(
            pty_program("shell").ok(),
            Some(if cfg!(windows) {
                "powershell.exe"
            } else {
                "/bin/zsh"
            })
        );
        assert!(pty_program("other").is_err());
    }
    #[test]
    fn missing_session_is_safe() {
        let controller = AgentPtyController::default();
        assert!(controller.resize("gone", 0, 0).is_ok());
        assert!(controller.kill("gone").is_ok());
        assert_eq!((pty_size(0, 0).cols, pty_size(0, 0).rows), (10, 2));
    }
}
