use super::impact_commands::{workbench_cli_args, workbench_cli_request};
use super::{DesktopDiagnostic, WorkspacePreference};
use serde_json::Value;
use std::sync::{Arc, Mutex};
use tauri::State;

#[derive(serde::Deserialize)]
#[serde(tag = "action", rename_all = "lowercase")]
pub(super) enum Request {
    Inspect,
    Init {
        example: String,
    },
    Branch {
        parent: String,
        id: String,
        name: String,
        rule: String,
        revision: u64,
    },
    Run {
        branch: String,
        key: String,
        revision: u64,
    },
}

#[tauri::command]
pub(super) async fn research_map(
    app: tauri::AppHandle,
    preferences: State<'_, Arc<Mutex<WorkspacePreference>>>,
    project: String,
    request: Request,
) -> Result<Value, DesktopDiagnostic> {
    workbench_cli_request(app, preferences, move |ws| {
        let cmd = "research-map";
        match request {
            Request::Inspect => workbench_cli_args(
                cmd,
                "inspect",
                ws,
                [project],
                [],
                &[("--allow-missing", Some(true))],
            ),
            Request::Init { example } => workbench_cli_args(
                cmd,
                "init",
                ws,
                [example],
                [("--project-id", Some(project))],
                &[],
            ),
            Request::Branch {
                parent,
                id,
                name,
                rule,
                revision,
            } => workbench_cli_args(
                cmd,
                "branch",
                ws,
                [project],
                [
                    ("--parent", Some(parent)),
                    ("--branch-id", Some(id)),
                    ("--name", Some(name)),
                    (
                        "--params",
                        Some(serde_json::json!({"rule": rule}).to_string()),
                    ),
                    ("--expected-revision", Some(revision.to_string())),
                ],
                &[],
            ),
            Request::Run {
                branch,
                key,
                revision,
            } => workbench_cli_args(
                cmd,
                "run",
                ws,
                [project],
                [
                    ("--branch", Some(branch)),
                    ("--idempotency-key", Some(key)),
                    ("--expected-revision", Some(revision.to_string())),
                ],
                &[],
            ),
        }
    })
    .await
}
