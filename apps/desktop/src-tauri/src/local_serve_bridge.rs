use serde_json::{json, Value};
#[cfg(not(test))]
use std::sync::Arc;
#[cfg(not(test))]
use tauri::Manager;

use crate::cli_fast::{emit_error_detail, emit_value, CliGlobalOpts, LiveConn};
#[cfg(not(test))]
use crate::local_serve_owner::{local_serve_status, LocalServeController};

pub(crate) fn offline_status_json(runtime_available: bool) -> Value {
    json!({
        "desktopRunning": false,
        "runtimeAvailable": runtime_available,
        "loaded": false,
        "ownerEpoch": 0,
        "listenerEpoch": Value::Null,
        "snapshotId": Value::Null,
        "model": Value::Null,
        "contextTokens": Value::Null,
        "residentBytes": Value::Null,
        "pssBytes": Value::Null,
        "rssBytes": Value::Null,
        "vramBytes": Value::Null,
        "httpServing": false,
        "httpPort": Value::Null,
        "activeProfiles": 0,
        "chatActive": false,
        "runtimeTelemetry": Value::Null,
    })
}

#[cfg(not(test))]
pub(crate) fn status_from_app(app: &tauri::AppHandle) -> Result<Value, String> {
    let controller = app.state::<Arc<LocalServeController>>();
    let snapshot = tauri::async_runtime::block_on(local_serve_status(app.clone(), controller))
        .map_err(|diag| format!("{}: {}", diag.code, diag.summary))?;
    let mut val = serde_json::to_value(snapshot)
        .map_err(|err| format!("failed serializing local-serve status: {err}"))?;
    if let Some(obj) = val.as_object_mut() {
        obj.insert("desktopRunning".to_owned(), Value::Bool(true));
    }
    Ok(val)
}

#[cfg(test)]
pub(crate) fn status_from_app(_app: &tauri::AppHandle) -> Result<Value, String> {
    Ok(offline_status_json(false))
}

pub(crate) fn execute_local_serve_status(opts: &CliGlobalOpts) -> i32 {
    if !opts.headless {
        match LiveConn::connect(opts, opts.launch) {
            Ok(mut client) => match client.request("live.local_serve.status", json!({})) {
                Ok(val) => {
                    emit_value(opts, &val);
                    return 0;
                }
                Err(detail) => {
                    emit_error_detail(opts.json_output || opts.compact, opts.compact, &detail);
                    return detail.exit_code;
                }
            },
            Err(detail) if opts.launch => {
                emit_error_detail(opts.json_output || opts.compact, opts.compact, &detail);
                return detail.exit_code;
            }
            Err(_) => {}
        }
    }

    let val = offline_status_json(false);
    emit_value(opts, &val);
    0
}
