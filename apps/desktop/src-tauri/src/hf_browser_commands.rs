use super::impact_commands::{validate_cli_value, workbench_cli_args, workbench_cli_request};
use super::{DesktopDiagnostic, WorkspacePreference};
use serde_json::Value;
use std::path::Path;
use std::sync::{Arc, Mutex};
use tauri::State;

type Preferences<'a> = State<'a, Arc<Mutex<WorkspacePreference>>>;

fn validate_repo_id(repo_id: &str) -> Result<(), DesktopDiagnostic> {
    validate_cli_value(repo_id)?;
    let mut segments = repo_id.split('/');
    let valid_segment = |segment: &str| {
        segment.starts_with(|c: char| c.is_ascii_alphanumeric())
            && !segment.contains("..")
            && segment
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
    };
    if repo_id.len() > 128
        || !segments.next().is_some_and(valid_segment)
        || segments
            .next()
            .is_some_and(|segment| !valid_segment(segment))
        || segments.next().is_some()
    {
        return Err(DesktopDiagnostic::new("DF618"));
    }
    Ok(())
}

fn validate_hex(value: &str, size: usize) -> Result<(), DesktopDiagnostic> {
    if value.len() == size
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    {
        Ok(())
    } else {
        Err(DesktopDiagnostic::new("DF618"))
    }
}

enum HfCommand {
    Tree {
        repo_id: String,
        revision: String,
        kind: Option<String>,
        vram_mb: Option<u32>,
        ram_mb: Option<u32>,
        unified: Option<bool>,
    },
    Downloads,
    Cancel {
        download_id: String,
        cleanup_partial: Option<bool>,
    },
}

impl HfCommand {
    fn args(self, workspace: &Path) -> Result<Vec<String>, DesktopDiagnostic> {
        match self {
            Self::Tree {
                repo_id,
                revision,
                kind,
                vram_mb,
                ram_mb,
                unified,
            } => {
                validate_repo_id(&repo_id)?;
                validate_hex(&revision, 40)?;
                if !matches!(kind.as_deref(), None | Some("model" | "dataset")) {
                    return Err(DesktopDiagnostic::new("DF618"));
                }
                workbench_cli_args(
                    "hf",
                    "tree",
                    workspace,
                    [repo_id],
                    [
                        ("--revision", Some(revision)),
                        ("--kind", kind),
                        ("--vram-mb", vram_mb.map(|value| value.to_string())),
                        ("--ram-mb", ram_mb.map(|value| value.to_string())),
                    ],
                    &[("--unified", unified)],
                )
            }
            Self::Downloads => workbench_cli_args("hf", "downloads", workspace, [], [], &[]),
            Self::Cancel {
                download_id,
                cleanup_partial,
            } => {
                validate_hex(&download_id, 64)?;
                workbench_cli_args(
                    "hf",
                    "cancel",
                    workspace,
                    [download_id],
                    [],
                    &[("--cleanup-partial", cleanup_partial)],
                )
            }
        }
    }
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
pub(super) async fn hf_model_tree(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
    repo_id: String,
    revision: String,
    kind: Option<String>,
    vram_mb: Option<u32>,
    ram_mb: Option<u32>,
    unified: Option<bool>,
) -> Result<Value, DesktopDiagnostic> {
    let command = HfCommand::Tree {
        repo_id,
        revision,
        kind,
        vram_mb,
        ram_mb,
        unified,
    };
    workbench_cli_request(app, preferences, move |workspace| command.args(workspace)).await
}

async fn store_command(
    app: tauri::AppHandle,
    action: &'static str,
    args: Vec<String>,
) -> Result<Value, DesktopDiagnostic> {
    let sidecar = super::resource_sidecar_path(&app).ok();
    super::spawn_ipc(move || {
        let mut command = vec!["hf".into(), action.into(), "--json".into()];
        command.extend(args);
        super::impact_commands::run_workbench_cli(command, sidecar.as_deref())
    })
    .await
}

fn store_path(path: String) -> Result<String, DesktopDiagnostic> {
    validate_cli_value(&path)?;
    if !Path::new(&path).is_absolute() {
        return Err(DesktopDiagnostic::new("DF618"));
    }
    Ok(path)
}

#[tauri::command]
pub(super) async fn model_store_get_config(app: tauri::AppHandle) -> Result<Value, DesktopDiagnostic> {
    store_command(app, "model-store-get-config", vec![]).await
}

#[tauri::command]
pub(super) async fn model_store_set_dir(
    app: tauri::AppHandle,
    directory: Option<String>,
) -> Result<Value, DesktopDiagnostic> {
    let args = match directory {
        Some(path) => vec!["--directory".into(), store_path(path)?],
        None => vec!["--reset".into()],
    };
    store_command(app, "model-store-set-dir", args).await
}

#[tauri::command]
pub(super) async fn list_local_models(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
) -> Result<Value, DesktopDiagnostic> {
    workbench_cli_request(app, preferences, |workspace| {
        workbench_cli_args("hf", "list-local-models", workspace, [], [], &[])
    })
    .await
}

#[tauri::command]
pub(super) async fn scan_external_models(
    app: tauri::AppHandle,
    folders: Option<Vec<String>>,
) -> Result<Value, DesktopDiagnostic> {
    let mut args = Vec::new();
    for folder in folders.unwrap_or_default() {
        args.extend(["--folder".into(), store_path(folder)?]);
    }
    store_command(app, "scan-external-models", args).await
}

#[tauri::command]
pub(super) async fn register_external_model_path(
    app: tauri::AppHandle,
    path: String,
) -> Result<Value, DesktopDiagnostic> {
    store_command(app, "register-external-model-path", vec![store_path(path)?]).await
}

#[tauri::command]
pub(super) async fn unregister_external_model_path(
    app: tauri::AppHandle,
    path: String,
) -> Result<Value, DesktopDiagnostic> {
    store_command(app, "unregister-external-model-path", vec![store_path(path)?]).await
}

enum LibraryTask {
    Import(std::path::PathBuf),
    Verify(String),
}

impl LibraryTask {
    fn args(self, workspace: &Path) -> Result<[String; 4], DesktopDiagnostic> {
        let (mode, value) = match self {
            Self::Import(path) if path.is_absolute() => (
                "import",
                path.into_os_string()
                    .into_string()
                    .map_err(|_| DesktopDiagnostic::new("DF618"))?,
            ),
            Self::Verify(id) => {
                validate_hex(&id, 64)?;
                ("verify", id)
            }
            _ => return Err(DesktopDiagnostic::new("DF618")),
        };
        let root = workspace
            .to_str()
            .ok_or_else(|| DesktopDiagnostic::new("DF618"))?;
        validate_cli_value(root)?;
        validate_cli_value(&value)?;
        Ok(["--gguf-library".into(), mode.into(), root.into(), value])
    }
}

// No public CLI change or PATH fallback. Only the app's own sidecar may handle the picker.
async fn library_request(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
    task: LibraryTask,
) -> Result<Value, DesktopDiagnostic> {
    let snapshot = preferences
        .inner()
        .lock()
        .map_err(|_| DesktopDiagnostic::new("DF629"))?
        .clone();
    let sidecar = super::resource_sidecar_path(&app)?;
    super::spawn_ipc(move || {
        let workspace = super::workspace_prefs::workspace_identity(&snapshot)?.path;
        let mut command = std::process::Command::new(sidecar);
        command.env_clear().args(task.args(&workspace)?);
        for name in [
            "SYSTEMROOT",
            "WINDIR",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "DATAFORGE_MODEL_STORE_DIR",
            "TMPDIR",
            "TEMP",
            "TMP",
            "LANG",
        ] {
            if let Some(value) = std::env::var_os(name) {
                command.env(name, value);
            }
        }
        super::impact_commands::run_workbench_cli_with_timeout(
            command,
            "",
            std::time::Duration::from_secs(120),
        )
    })
    .await
}

#[tauri::command]
pub(super) async fn hf_downloads_list(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
    verify_gguf: Option<String>,
) -> Result<Value, DesktopDiagnostic> {
    if let Some(id) = verify_gguf {
        return library_request(app, preferences, LibraryTask::Verify(id)).await;
    }
    workbench_cli_request(app, preferences, move |workspace| {
        HfCommand::Downloads.args(workspace)
    })
    .await
}

#[tauri::command]
pub(super) async fn hf_download_cancel(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
    download_id: String,
    cleanup_partial: Option<bool>,
) -> Result<Value, DesktopDiagnostic> {
    let command = HfCommand::Cancel {
        download_id,
        cleanup_partial,
    };
    workbench_cli_request(app, preferences, move |workspace| command.args(workspace)).await
}

/// Paths originate in the native picker, never from arbitrary WebView parameters.
#[tauri::command]
pub(super) async fn hf_import_gguf(
    app: tauri::AppHandle,
    preferences: Preferences<'_>,
) -> Result<Option<Value>, DesktopDiagnostic> {
    use tauri_plugin_dialog::DialogExt;

    let (sender, mut receiver) = tauri::async_runtime::channel(1);
    app.dialog()
        .file()
        .set_title("Import a local GGUF")
        .add_filter("GGUF", &["gguf"])
        .pick_file(move |selection| {
            let _ = sender.blocking_send(selection);
        });
    let choice = receiver
        .recv()
        .await
        .ok_or_else(|| DesktopDiagnostic::new("DF103"))?;
    let Some(file) = choice else { return Ok(None) };
    let path = file
        .into_path()
        .map_err(|_| DesktopDiagnostic::new("DF618"))?;
    library_request(app, preferences, LibraryTask::Import(path))
        .await
        .map(Some)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tree(repo: &str, revision: &str, kind: &str) -> HfCommand {
        HfCommand::Tree {
            repo_id: repo.into(),
            revision: revision.into(),
            kind: Some(kind.into()),
            vram_mb: Some(8192),
            ram_mb: None,
            unified: Some(true),
        }
    }

    #[test]
    fn validates_repo_id_revision_kind_and_download_id() {
        let workspace = std::env::temp_dir();
        let sha = "a".repeat(40);
        for (repo, revision, kind) in [
            ("../owner", sha.as_str(), "model"),
            ("a/b/c", sha.as_str(), "model"),
            ("owner/--x", sha.as_str(), "model"),
            ("owner/model", "main", "model"),
            ("owner/model", &"A".repeat(40), "model"),
            ("owner/model", sha.as_str(), "spaces"),
        ] {
            assert_eq!(
                tree(repo, revision, kind)
                    .args(&workspace)
                    .unwrap_err()
                    .code,
                "DF618"
            );
        }
        for download_id in ["../other", "--workspace", &"A".repeat(64), &sha] {
            let command = HfCommand::Cancel {
                download_id: download_id.into(),
                cleanup_partial: None,
            };
            assert_eq!(command.args(&workspace).unwrap_err().code, "DF618");
        }
    }

    #[test]
    fn library_worker_rejects_path_instead_of_id_and_relative_import() {
        let root = std::env::temp_dir();
        let id = "b".repeat(64);
        assert!(LibraryTask::Import("model.gguf".into())
            .args(&root)
            .is_err());
        assert!(LibraryTask::Verify("../model.gguf".into())
            .args(&root)
            .is_err());
        assert_eq!(
            LibraryTask::Verify(id.clone()).args(&root).unwrap(),
            ["--gguf-library", "verify", root.to_str().unwrap(), &id]
        );
    }

    #[test]
    fn uses_only_fixed_hf_commands_with_workspace_and_json() {
        let workspace = std::env::temp_dir();
        let path = workspace.to_str().unwrap();
        let sha = "a".repeat(40);
        let id = "b".repeat(64);
        assert_eq!(
            tree("owner/model-GGUF", &sha, "model")
                .args(&workspace)
                .unwrap(),
            [
                "hf",
                "tree",
                "owner/model-GGUF",
                "--workspace",
                path,
                "--json",
                "--revision",
                &sha,
                "--kind",
                "model",
                "--vram-mb",
                "8192",
                "--unified"
            ]
        );
        assert_eq!(
            HfCommand::Downloads.args(&workspace).unwrap(),
            ["hf", "downloads", "--workspace", path, "--json"]
        );
        assert_eq!(
            HfCommand::Cancel {
                download_id: id.clone(),
                cleanup_partial: Some(true)
            }
            .args(&workspace)
            .unwrap(),
            [
                "hf",
                "cancel",
                &id,
                "--workspace",
                path,
                "--json",
                "--cleanup-partial"
            ]
        );
    }
}
