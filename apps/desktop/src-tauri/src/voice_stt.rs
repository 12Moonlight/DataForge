use crate::DesktopDiagnostic;
#[cfg(target_os = "macos")]
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::{AppHandle, State};

#[derive(Default)]
pub struct VoiceSttController {
    #[cfg(target_os = "macos")]
    active: AtomicBool,
}

fn diagnostic(code: &str, summary: &str) -> DesktopDiagnostic {
    DesktopDiagnostic {
        code: code.into(),
        severity: "ERROR".into(),
        summary: summary.into(),
        plugin_invocation: None,
    }
}

#[cfg(any(test, target_os = "macos"))]
fn validate_voice_locale(locale: Option<&str>) -> Result<String, DesktopDiagnostic> {
    let value = locale.filter(|s| !s.trim().is_empty()).unwrap_or("vi-VN");
    if !(2..=20).contains(&value.len())
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
    {
        return Err(diagnostic("voice_locale", "Invalid speech locale."));
    }
    Ok(value.into())
}

#[cfg(target_os = "macos")]
mod native {
    use super::*;
    use std::ffi::{c_char, c_void, CStr, CString};
    use std::sync::Mutex;
    use tauri::{Emitter, Manager};

    static SENDER: Mutex<Option<AppHandle>> = Mutex::new(None);
    type Callback = extern "C" fn(*const c_char, *const c_char, *mut c_void);
    extern "C" {
        fn df_voice_start(locale: *const c_char, cb: Callback, ctx: *mut c_void) -> i32;
        pub(super) fn df_voice_stop();
        pub(super) fn df_voice_cancel();
    }

    extern "C" fn receive(kind: *const c_char, text: *const c_char, _: *mut c_void) {
        // The Objective-C strings are valid only during this call.
        let kind = unsafe { CStr::from_ptr(kind) }.to_string_lossy();
        let text = unsafe { CStr::from_ptr(text) }.to_string_lossy();
        let terminal = matches!(kind.as_ref(), "final" | "stopped" | "cancelled" | "error");
        let app = {
            let mut slot = SENDER.lock().unwrap_or_else(|e| e.into_inner());
            if terminal {
                slot.take()
            } else {
                slot.clone()
            }
        };
        if let Some(app) = app {
            if terminal {
                app.state::<VoiceSttController>()
                    .active
                    .store(false, Ordering::Release);
            }
            let _ = app.emit(
                "dataforge:agent-voice-event",
                serde_json::json!({ "kind": kind, "text": text }),
            );
        }
    }

    pub(super) fn start(
        app: AppHandle,
        controller: &VoiceSttController,
        locale: String,
    ) -> Result<(), DesktopDiagnostic> {
        let locale = CString::new(locale).expect("validated ASCII locale");
        if !controller.active.swap(true, Ordering::AcqRel) {
            let mut slot = SENDER.lock().unwrap_or_else(|e| e.into_inner());
            *slot = Some(app);
            if unsafe { df_voice_start(locale.as_ptr(), receive, std::ptr::null_mut()) } == 0 {
                return Ok(());
            }
            *slot = None;
            controller.active.store(false, Ordering::Release);
        }
        Err(diagnostic("voice_busy", "Speech recognition is busy."))
    }
}

#[cfg(not(target_os = "macos"))]
fn unsupported() -> DesktopDiagnostic {
    diagnostic("voice_unsupported", "Native dictation requires macOS.")
}

impl VoiceSttController {
    pub fn shutdown(&self) {
        #[cfg(target_os = "macos")]
        if self.active.load(Ordering::Acquire) {
            unsafe { native::df_voice_cancel() };
        }
    }
}

#[tauri::command]
pub fn research_agent_voice_start(
    app: AppHandle,
    controller: State<'_, VoiceSttController>,
    locale: Option<String>,
) -> Result<(), DesktopDiagnostic> {
    #[cfg(target_os = "macos")]
    return native::start(app, &controller, validate_voice_locale(locale.as_deref())?);
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (app, controller, locale);
        Err(unsupported())
    }
}

#[tauri::command]
pub fn research_agent_voice_stop(
    _app: AppHandle,
    controller: State<'_, VoiceSttController>,
) -> Result<(), DesktopDiagnostic> {
    #[cfg(target_os = "macos")]
    if controller.active.load(Ordering::Acquire) {
        unsafe { native::df_voice_stop() };
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = controller;
        return Err(unsupported());
    }
    #[cfg(target_os = "macos")]
    Ok(())
}

#[tauri::command]
pub fn research_agent_voice_cancel(
    _app: AppHandle,
    controller: State<'_, VoiceSttController>,
) -> Result<(), DesktopDiagnostic> {
    controller.shutdown();
    #[cfg(not(target_os = "macos"))]
    return Err(unsupported());
    #[cfg(target_os = "macos")]
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn voice_locales() {
        for locale in [None, Some(""), Some("  ")] {
            assert_eq!(validate_voice_locale(locale).unwrap(), "vi-VN");
        }
        for locale in ["vi-VN", "en-US", "zh_Hant", "es-419"] {
            assert_eq!(validate_voice_locale(Some(locale)).unwrap(), locale);
        }
        for locale in [
            "a",
            "en US",
            " en",
            "en\0US",
            "vi\n",
            "en.US",
            "éé",
            "123456789012345678901",
        ] {
            assert!(validate_voice_locale(Some(locale)).is_err());
        }
    }
}
