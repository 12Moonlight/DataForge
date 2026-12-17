//! Lifecycle for an optional diagnostic runtime. Only a release owner's compile-time
//! build|binary_sha256|probe_sha256|architecture|tokenizer|template_sha256 is accepted.
//! This is not permission to load arbitrary library files. No runtime is bundled by default.

use super::local_runtime::{Artifact, Fault, LocalRuntime, Phase, Profile, RuntimePin};
use serde_json::{json, Value};
use std::{
    path::Path,
    sync::{Arc, Mutex, MutexGuard},
    thread,
    time::{Duration, Instant},
};

const INVALID: &str = "LOCAL_RUNTIME_INVALID_PIN";
const STOPPED: &str = "LOCAL_RUNTIME_CANCELLED";

fn digest(s: &str) -> Result<[u8; 32], &'static str> {
    if s.len() != 64
        || !s
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(INVALID);
    }
    let mut bytes = [0; 32];
    for (i, b) in bytes.iter_mut().enumerate() {
        *b = u8::from_str_radix(&s[2 * i..2 * i + 2], 16).map_err(|_| INVALID)?;
    }
    if bytes == [0; 32] {
        return Err(INVALID);
    }
    Ok(bytes)
}

fn prepare(
    root: &Path,
    pin: &str,
) -> Result<impl FnOnce() -> Result<LocalRuntime, Fault> + 'static, &'static str> {
    if pin.len() > 512 {
        return Err(INVALID);
    }
    let fields: Vec<_> = pin.split('|').collect();
    let [build, binary, model, arch, tokenizer, template] = fields.as_slice() else {
        return Err(INVALID);
    };
    for field in [build, arch, tokenizer] {
        if field.is_empty()
            || field.len() > 80
            || !field
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        {
            return Err(INVALID);
        }
    }
    let pack = root.join("dataforge-local-runtime");
    let profile = Profile {
        architecture: arch,
        tokenizer,
        template_sha256: digest(template)?,
    };
    let runtime = RuntimePin {
        executable: &pack.join(if cfg!(windows) {
            "llama-server.exe"
        } else {
            "llama-server"
        }),
        build,
        sha256: digest(binary)?,
        supported: &[profile],
    };
    let artifact = Artifact {
        file: &pack.join("probe.gguf"),
        sha256: digest(model)?,
        profile,
        max_context: 512,
    };
    if !pack.symlink_metadata().is_ok_and(|meta| meta.is_dir()) {
        return Err("LOCAL_RUNTIME_PACK_UNAVAILABLE");
    }
    LocalRuntime::prepare(&runtime, &artifact, 512).map_err(summary)
}

fn summary(fault: Fault) -> &'static str {
    match fault {
        Fault::Model => "LOCAL_RUNTIME_MODEL_REJECTED",
        Fault::Runtime => "LOCAL_RUNTIME_BINARY_REJECTED",
        Fault::Launch => "LOCAL_RUNTIME_LAUNCH_FAILED",
        Fault::Exited => "LOCAL_RUNTIME_EXITED",
        Fault::Timeout => "LOCAL_RUNTIME_LOAD_TIMEOUT",
        Fault::Transport => "LOCAL_RUNTIME_TRANSPORT_FAILED",
        Fault::Protocol => "LOCAL_RUNTIME_INVALID_RESPONSE",
        _ => "LOCAL_RUNTIME_NOT_READY",
    }
}

#[derive(Default)]
struct Slot {
    generation: u64,
    preparing: bool,
    closing: bool,
    failure: Option<&'static str>,
    runtime: Option<LocalRuntime>,
}

impl Slot {
    fn stop(&mut self) {
        self.generation = self.generation.wrapping_add(1);
        self.preparing = false;
        self.failure = None;
        drop(self.runtime.take());
    }

    fn result(&self, root: &Path, pin: Option<&str>) -> Value {
        if let Some(failure) = self.failure {
            return json!({"phase":"failed", "reason":failure});
        }
        if self.preparing {
            return json!({"phase":"loading"});
        }
        if let Some(runtime) = &self.runtime {
            let hash: String = runtime
                .model_sha256
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            return json!({
                "phase": if runtime.phase() == Phase::Ready { "ready" } else { "loading" },
                "build":runtime.build, "context":runtime.context, "probeSha256":hash,
            });
        }
        let dir = root.join("dataforge-local-runtime");
        let exe = if cfg!(windows) {
            "llama-server.exe"
        } else {
            "llama-server"
        };
        if pin.is_none()
            || !dir.symlink_metadata().is_ok_and(|m| m.is_dir())
            || !dir.join(exe).symlink_metadata().is_ok_and(|m| m.is_file())
            || !dir
                .join("probe.gguf")
                .symlink_metadata()
                .is_ok_and(|m| m.is_file())
        {
            return json!({"phase":"unavailable"});
        }
        json!({"phase":"stopped"})
    }
}

#[derive(Default)]
pub(super) struct Controller(Mutex<Slot>);

impl Controller {
    fn lock(&self) -> MutexGuard<'_, Slot> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(super) fn shutdown(&self) {
        let mut slot = self.lock();
        slot.closing = true;
        slot.stop();
    }

    // Called on a blocking worker. A Stop during hashing invalidates this generation;
    // no stale launch or monitor can acquire ownership of a replacement child.
    pub(super) fn request(self: &Arc<Self>, action: &str, root: &Path, pin: Option<&str>) -> Value {
        let generation = {
            let mut slot = self.lock();
            match action {
                "status" => return slot.result(root, pin),
                "stop" => {
                    slot.stop();
                    return slot.result(root, pin);
                }
                "start" if !slot.closing => (),
                _ => return json!({"phase":"failed", "reason":STOPPED}),
            }
            if slot.preparing || slot.runtime.is_some() {
                return slot.result(root, pin);
            }
            slot.stop();
            if slot.result(root, pin)["phase"] == "unavailable" {
                return slot.result(root, pin);
            }
            slot.preparing = true;
            slot.generation
        };
        let launch = prepare(root, pin.unwrap_or_default());
        let mut slot = self.lock();
        if slot.closing || generation != slot.generation {
            return slot.result(root, pin);
        }
        slot.preparing = false;
        match launch.and_then(|start| start().map_err(summary)) {
            Ok(child) => slot.runtime = Some(child),
            Err(reason) => {
                slot.failure = Some(reason);
                return slot.result(root, pin);
            }
        }
        let weak = Arc::downgrade(self);
        let monitor = thread::Builder::new()
            .name("df-runtime-monitor".into())
            .spawn(move || {
                let started = Instant::now();
                loop {
                    thread::sleep(Duration::from_millis(100));
                    let Some(owner) = weak.upgrade() else { return };
                    let mut slot = owner.lock();
                    if slot.closing || generation != slot.generation {
                        return;
                    }
                    // Bound an abandoned diagnostic even if the webview disappears.
                    if started.elapsed() >= Duration::from_secs(300) {
                        slot.stop();
                        return;
                    }
                    let Some(runtime) = slot.runtime.as_mut() else {
                        return;
                    };
                    if let Err(fault) = runtime.poll() {
                        slot.stop();
                        slot.failure = Some(summary(fault));
                        return;
                    }
                }
            });
        if monitor.is_err() {
            slot.stop();
            slot.failure = Some("LOCAL_RUNTIME_MONITOR_FAILED");
        }
        slot.result(root, pin)
    }
}

#[cfg(test)]
#[path = "managed_llama_tests.rs"]
mod tests;
