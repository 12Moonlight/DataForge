use crate::{research_agent_runner, workspace_prefs, WorkspacePreference};
use serde::Serialize;
use std::sync::{Arc, Mutex};

#[derive(Serialize)]
pub struct PreflightEngineItem {
    pub id: String,
    pub label: String,
    pub available: bool,
    pub version_hint: Option<String>,
    pub install_hint: Option<String>,
}

#[derive(Serialize)]
pub struct PreflightReport {
    pub python_core_ok: bool,
    pub pty_available: bool,
    pub sandbox_offline: bool,
    pub mcp_tools_count: usize,
    pub mic_status: String,
    pub mic_input_available: bool,
    pub system_ram_gb: Option<u64>,
    pub engines: Vec<PreflightEngineItem>,
    pub workspace_configured: bool,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub redacted_report_json: String,
}

#[derive(Serialize)]
pub struct MicTestReport {
    pub status: String,
    pub input_available: bool,
    pub prompt_triggered: bool,
    pub message: String,
}

#[cfg(target_os = "macos")]
extern "C" {
    fn df_voice_mic_status() -> i32;
    fn df_voice_mic_has_input() -> i32;
    fn df_voice_mic_request_access();
}

fn microphone(request: bool) -> MicTestReport {
    #[cfg(target_os = "macos")]
    let (status, input_available, prompt_triggered) = unsafe {
        let status = match df_voice_mic_status() {
            0 => "not_determined",
            1 => "restricted",
            2 => "denied",
            3 => "authorized",
            _ => "unknown",
        };
        let prompt = request && status == "not_determined";
        if prompt {
            df_voice_mic_request_access();
        }
        (status, df_voice_mic_has_input() != 0, prompt)
    };
    #[cfg(not(target_os = "macos"))]
    let (status, input_available, prompt_triggered) = {
        let _ = request;
        ("unsupported", false, false)
    };
    let message = match status {
        "authorized" if input_available => "Microphone access granted. Input detected.",
        "authorized" => "No microphone input detected.",
        "denied" | "restricted" => "Check microphone permissions in System Settings.",
        "not_determined" if prompt_triggered => {
            "Respond to the permission request, then test again."
        }
        "unsupported" => "Microphone check unsupported on this platform.",
        _ => "Microphone permission unknown.",
    };
    MicTestReport {
        status: status.into(),
        input_available,
        prompt_triggered,
        message: message.into(),
    }
}

#[cfg(target_os = "macos")]
fn ram_gb() -> Option<u64> {
    let output = std::process::Command::new("sysctl")
        .args(["-n", "hw.memsize"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let bytes = std::str::from_utf8(&output.stdout)
        .ok()?
        .trim()
        .parse::<u64>()
        .ok()?;
    Some(bytes / (1024 * 1024 * 1024))
}

fn report(python_core_ok: bool, workspace_configured: bool) -> Result<PreflightReport, String> {
    let mic = microphone(false);
    let engines = research_agent_runner::engine_catalog()
        .into_iter()
        .map(|item| PreflightEngineItem {
            id: item.id,
            label: item.label,
            available: item.available,
            version_hint: None,
            install_hint: (!item.available).then_some("Cài nhanh".into()),
        })
        .collect();
    let mut result = PreflightReport {
        python_core_ok,
        workspace_configured,
        pty_available: true,
        sandbox_offline: true,
        mcp_tools_count: 15,
        mic_status: mic.status,
        mic_input_available: mic.input_available,
        #[cfg(target_os = "macos")]
        system_ram_gb: ram_gb(),
        #[cfg(not(target_os = "macos"))]
        system_ram_gb: None,
        engines,
        redacted_report_json: String::new(),
    };
    result.redacted_report_json =
        serde_json::to_string_pretty(&result).map_err(|_| "Preflight serialization failed")?;
    Ok(result)
}

#[tauri::command]
pub async fn diagnostics_preflight(
    app: tauri::AppHandle,
    state: tauri::State<'_, Arc<Mutex<crate::Bridge>>>,
    preferences: tauri::State<'_, Arc<Mutex<WorkspacePreference>>>,
) -> Result<PreflightReport, String> {
    let connected = crate::backend_status_snapshot(state.inner())
        .is_ok_and(|status| status.state == "connected");
    let preferences = Arc::clone(preferences.inner());
    tauri::async_runtime::spawn_blocking(move || {
        let configured = workspace_prefs::checked_workspace_path(&preferences).is_ok();
        let core = connected && crate::resource_sidecar_path(&app).is_ok_and(|path| path.is_file());
        report(core, configured)
    })
    .await
    .map_err(|_| "Preflight unavailable")?
}

#[tauri::command]
pub async fn diagnostics_mic_test() -> Result<MicTestReport, String> {
    Ok(microphone(true))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preflight_only_exports_public_capabilities() {
        let result = report(true, true).unwrap();
        let summary: serde_json::Value =
            serde_json::from_str(&result.redacted_report_json).unwrap();
        assert_eq!(summary["mcp_tools_count"], 15);
        assert_eq!(summary["pty_available"], true);
        assert_eq!(summary["sandbox_offline"], true);
        assert_eq!(summary["engines"].as_array().unwrap().len(), 4);
        for json in [
            result.redacted_report_json,
            serde_json::to_string(&result.engines).unwrap(),
            serde_json::to_string(&microphone(false)).unwrap(),
        ] {
            for forbidden in [
                "/Users/",
                "/home/",
                r"C:\Users\",
                r"C:\\Users\\",
                "executable_path",
                "workspace_path",
            ] {
                assert!(!json.contains(forbidden));
            }
        }
    }
}
