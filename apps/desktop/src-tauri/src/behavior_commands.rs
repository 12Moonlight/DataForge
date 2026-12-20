use super::impact_commands::{run_workbench_cli, validate_cli_value, workbench_cli_request};
use super::{workspace_prefs, DesktopDiagnostic, WorkspacePreference};
use serde_json::Value;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use tauri::State;
use uuid::Uuid;

const MAX_TEXT_BYTES: usize = 262_144;

struct TempJsonFile(PathBuf);

impl TempJsonFile {
    fn create(prefix: &str, value: &Value) -> Result<Self, DesktopDiagnostic> {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("df-{prefix}-{}.json", Uuid::new_v4().simple()));
        let bytes = serde_json::to_vec(value).map_err(|_| DesktopDiagnostic::new("DF618"))?;
        fs::write(&path, bytes).map_err(|_| DesktopDiagnostic::new("DF629"))?;
        Ok(Self(path))
    }

    fn as_str(&self) -> Result<&str, DesktopDiagnostic> {
        self.0.to_str().ok_or_else(|| DesktopDiagnostic::new("DF618"))
    }
}

impl Drop for TempJsonFile {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn validate_text_arg(value: &str, allow_empty: bool) -> Result<(), DesktopDiagnostic> {
    if (!allow_empty && value.trim().is_empty())
        || value.len() > MAX_TEXT_BYTES
        || value.contains('\0')
    {
        return Err(DesktopDiagnostic::new("DF618"));
    }
    Ok(())
}

fn checked_workspace_str(workspace: &Path) -> Result<&str, DesktopDiagnostic> {
    let s = workspace.to_str().ok_or_else(|| DesktopDiagnostic::new("DF618"))?;
    validate_cli_value(s)?;
    Ok(s)
}

#[tauri::command]
pub(super) async fn behavior_list(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    status: Option<String>,
    split: Option<String>,
) -> Result<Value, DesktopDiagnostic> {
    workbench_cli_request(app, preferences, move |workspace| {
        let ws = checked_workspace_str(workspace)?;
        let mut args = vec![
            "behavior".to_owned(),
            "list".to_owned(),
            "--workspace".to_owned(),
            ws.to_owned(),
            "--json".to_owned(),
        ];
        if let Some(status) = status {
            validate_cli_value(&status)?;
            args.extend(["--status".to_owned(), status]);
        }
        if let Some(split) = split {
            validate_cli_value(&split)?;
            args.extend(["--split".to_owned(), split]);
        }
        Ok(args)
    })
    .await
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
pub(super) async fn behavior_capture(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    prompt: String,
    bad_output: String,
    task: Option<String>,
    expected_output: Option<String>,
    source: Option<String>,
    split: Option<String>,
    model_id: Option<String>,
    model_sha256: Option<String>,
    runtime_attestation: Option<Value>,
    expected_rule: Option<Value>,
) -> Result<Value, DesktopDiagnostic> {
    validate_text_arg(&prompt, false)?;
    validate_text_arg(&bad_output, true)?;
    for value in [task.as_ref(), expected_output.as_ref()].into_iter().flatten() {
        validate_text_arg(value, true)?;
    }
    if let Some(ref s) = source {
        validate_cli_value(s)?;
    }
    if let Some(ref s) = split {
        validate_cli_value(s)?;
    }
    if let Some(ref m) = model_id {
        if !m.is_empty() {
            validate_text_arg(m, true)?;
        }
    }
    if let Some(ref sha) = model_sha256 {
        if !sha.is_empty() {
            validate_cli_value(sha)?;
        }
    }

    let snapshot = preferences
        .inner()
        .lock()
        .map_err(|_| DesktopDiagnostic::new("DF629"))?
        .clone();
    let sidecar_exe = super::resource_sidecar_path(&app).ok();
    super::spawn_ipc(move || {
        let workspace = workspace_prefs::workspace_identity(&snapshot)?.path;
        let ws = checked_workspace_str(&workspace)?;
        let attestation_file = runtime_attestation
            .as_ref()
            .map(|val| TempJsonFile::create("attestation", val))
            .transpose()?;
        let rubric_file = expected_rule
            .as_ref()
            .map(|val| TempJsonFile::create("rubric", val))
            .transpose()?;

        let mut args = vec![
            "behavior".to_owned(),
            "capture".to_owned(),
            "--workspace".to_owned(),
            ws.to_owned(),
            "--json".to_owned(),
            format!("--prompt={prompt}"),
            format!("--bad-output={bad_output}"),
        ];
        if let Some(t) = task.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            args.push(format!("--task={t}"));
        }
        if let Some(e) = expected_output.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            args.push(format!("--expected-output={e}"));
        }
        if let Some(source) = source {
            args.extend(["--source".to_owned(), source]);
        }
        if let Some(split) = split {
            args.extend(["--split".to_owned(), split]);
        }
        if let Some(model_id) = model_id.filter(|s| !s.is_empty()) {
            args.push(format!("--model-id={model_id}"));
        }
        if let Some(model_sha256) = model_sha256.filter(|s| !s.is_empty()) {
            args.extend(["--model-sha256".to_owned(), model_sha256]);
        }
        if let Some(ref file) = attestation_file {
            args.extend(["--runtime-attestation".to_owned(), file.as_str()?.to_owned()]);
        }
        if let Some(ref file) = rubric_file {
            args.extend(["--rubric".to_owned(), file.as_str()?.to_owned()]);
        }
        run_workbench_cli(args, sidecar_exe.as_deref())
    })
    .await
}

#[tauri::command]
pub(super) async fn behavior_approve(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    case_id: String,
    corrected_output: Option<String>,
) -> Result<Value, DesktopDiagnostic> {
    validate_cli_value(&case_id)?;
    if let Some(ref text) = corrected_output {
        validate_text_arg(text, false)?;
    }
    workbench_cli_request(app, preferences, move |workspace| {
        let ws = checked_workspace_str(workspace)?;
        let mut args = vec![
            "behavior".to_owned(),
            "approve".to_owned(),
            case_id,
            "--workspace".to_owned(),
            ws.to_owned(),
            "--json".to_owned(),
        ];
        if let Some(text) = corrected_output {
            args.push(format!("--corrected-output={text}"));
        }
        Ok(args)
    })
    .await
}

#[tauri::command]
pub(super) async fn behavior_replay(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    candidate_outputs: HashMap<String, String>,
    baseline_config: Option<serde_json::Map<String, Value>>,
    candidate_config: Option<serde_json::Map<String, Value>>,
    rubric: Option<Value>,
) -> Result<Value, DesktopDiagnostic> {
    if candidate_outputs.is_empty() {
        return Err(DesktopDiagnostic::new("DF618"));
    }
    for (k, v) in &candidate_outputs {
        validate_cli_value(k)?;
        validate_text_arg(v, true)?;
    }

    let snapshot = preferences
        .inner()
        .lock()
        .map_err(|_| DesktopDiagnostic::new("DF629"))?
        .clone();
    let sidecar_exe = super::resource_sidecar_path(&app).ok();
    super::spawn_ipc(move || {
        let workspace = workspace_prefs::workspace_identity(&snapshot)?.path;
        let ws = checked_workspace_str(&workspace)?;
        let outputs_val =
            serde_json::to_value(candidate_outputs).map_err(|_| DesktopDiagnostic::new("DF618"))?;
        let outputs_file = TempJsonFile::create("outputs", &outputs_val)?;
        let baseline_file = baseline_config
            .map(|config| TempJsonFile::create("baseline", &Value::Object(config)))
            .transpose()?;
        let candidate_file = candidate_config
            .map(|config| TempJsonFile::create("candidate", &Value::Object(config)))
            .transpose()?;
        let rubric_file = rubric
            .as_ref()
            .map(|val| TempJsonFile::create("rubric", val))
            .transpose()?;

        let mut args = vec![
            "behavior".to_owned(),
            "replay".to_owned(),
            outputs_file.as_str()?.to_owned(),
            "--workspace".to_owned(),
            ws.to_owned(),
            "--json".to_owned(),
        ];
        if let Some(ref file) = baseline_file {
            args.extend(["--baseline-config".to_owned(), file.as_str()?.to_owned()]);
        }
        if let Some(ref file) = candidate_file {
            args.extend(["--candidate-config".to_owned(), file.as_str()?.to_owned()]);
        }
        if let Some(ref file) = rubric_file {
            args.extend(["--rubric".to_owned(), file.as_str()?.to_owned()]);
        }
        run_workbench_cli(args, sidecar_exe.as_deref())
    })
    .await
}

#[tauri::command]
pub(super) async fn behavior_export(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    format: Option<String>,
    out_dir: Option<String>,
) -> Result<Value, DesktopDiagnostic> {
    let fmt = format.unwrap_or_else(|| "sft".to_owned());
    if !matches!(fmt.as_str(), "sft" | "preference") {
        return Err(DesktopDiagnostic::new("DF618"));
    }
    if let Some(ref dir) = out_dir {
        validate_cli_value(dir)?;
    }
    workbench_cli_request(app, preferences, move |workspace| {
        let ws = checked_workspace_str(workspace)?;
        let export_dir = match out_dir {
            Some(dir) => dir,
            None => workspace
                .join("behavior")
                .join("exports")
                .join(Uuid::new_v4().simple().to_string())
                .to_str()
                .ok_or_else(|| DesktopDiagnostic::new("DF618"))?
                .to_owned(),
        };
        Ok(vec![
            "behavior".to_owned(),
            "build-dataset".to_owned(),
            "--workspace".to_owned(),
            ws.to_owned(),
            "--out-dir".to_owned(),
            export_dir,
            "--format".to_owned(),
            fmt,
            "--json".to_owned(),
        ])
    })
    .await
}
