//! Opt-in Linux QA using real Wry, an inert page and no production entry point.
//!
//! Normal CI compiles but ignores this test. Run the exact ignored test from a
//! matching CI-built test binary in a disposable non-root Linux x64 Xvfb/D-Bus
//! session with fresh HOME/XDG paths, no network, and an outer 45-second timeout.
//! Never build inside the display container or disable WebKit sandboxing.
//! This proves pre-attach native descriptor loss, not Python/Owner or Quit.

use super::super::super::{
    lifecycle, local_document, Adoption, AuthenticatedNativeSource, BindingIdentity,
    ChannelIdentity, ExactNativeSource, LoadReceiptIdentity, LoopIdentity, RegistrarIdentity,
    Registry,
};
use super::super::{begin, LeaseLoss, LossState, NativeLease, VerifiedLoaderArm};
use std::{
    borrow::Cow,
    io::{ErrorKind, Read},
    num::NonZeroU64,
    os::{fd::OwnedFd, unix::net::UnixStream},
    panic::{catch_unwind, resume_unwind, AssertUnwindSafe},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, Receiver, TryRecvError},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};
use tauri::{
    utils::assets::{AssetKey, AssetsIter, CspHash},
    webview::PageLoadEvent,
    Assets, Url, Webview, WebviewUrl, WebviewWindowBuilder, Wry,
};

const LABEL: &str = "qa-native-reload";
const PAGE: &str = "df16-lifecycle.html";
const URL: &str = "tauri://localhost/df16-lifecycle.html";
const HTML: &[u8] = b"<!doctype html><meta charset=utf-8><title>DataForge isolated lifecycle fixture</title><p>Inert page</p>";

struct FixtureAssets(Arc<AtomicUsize>);

impl Assets<Wry> for FixtureAssets {
    fn get(&self, key: &AssetKey) -> Option<Cow<'_, [u8]>> {
        if key.as_ref().trim_start_matches('/') != PAGE {
            return None;
        }
        self.0.fetch_add(1, Ordering::SeqCst);
        Some(Cow::Borrowed(HTML))
    }

    fn iter(&self) -> Box<AssetsIter<'_>> {
        Box::new(std::iter::once((Cow::Borrowed(PAGE), Cow::Borrowed(HTML))))
    }

    fn csp_hashes(&self, _: &AssetKey) -> Box<dyn Iterator<Item = CspHash<'_>> + '_> {
        Box::new(std::iter::empty())
    }
}

struct Load {
    event: PageLoadEvent,
    url: Url,
    view: Webview,
}

fn next_load(events: &Receiver<Load>, url: &Url, within: Duration) -> Webview {
    let until = Instant::now() + within;
    let started = events
        .recv_timeout(until.saturating_duration_since(Instant::now()))
        .expect("real Wry load Started");
    assert!(matches!(started.event, PageLoadEvent::Started));
    assert_eq!(&started.url, url);
    let finished = events
        .recv_timeout(until.saturating_duration_since(Instant::now()))
        .expect("real Wry load Finished");
    assert!(matches!(finished.event, PageLoadEvent::Finished));
    assert_eq!(&finished.url, url);
    assert_eq!(finished.view.url().as_ref().ok(), Some(url));
    finished.view
}

#[test]
#[ignore = "requires separately approved isolated Xvfb/D-Bus and the matching CI-built test binary"]
fn real_wry_same_url_reload_closes_exact_pending_descriptor() {
    assert_eq!(
        std::env::var("DATAFORGE_QA_WRY_LIFECYCLE").as_deref(),
        Ok("1"),
        "explicit QA opt-in required"
    );
    // SAFETY: geteuid has no caller-provided pointers or preconditions.
    assert_ne!(unsafe { libc::geteuid() }, 0, "test must run non-root");
    for name in ["DISPLAY", "DBUS_SESSION_BUS_ADDRESS"] {
        assert!(
            std::env::var_os(name).is_some_and(|value| !value.is_empty()),
            "isolated QA session missing {name}"
        );
    }
    assert!(std::env::var_os("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS").is_none());

    let exact_url = Url::parse(URL).unwrap();
    assert!(local_document(&exact_url));
    let mut context = tauri::generate_context!();
    let config = context.config_mut();
    // In both build modes use only the built-in Tauri protocol and explicit
    // fixture window. Do not start devUrl, the app renderer or a sidecar.
    config.build.dev_url = None;
    config.build.frontend_dist = None;
    config.app.windows.clear();
    config.app.with_global_tauri = false;
    let asset_reads = Arc::new(AtomicUsize::new(0));
    drop(context.set_assets(Box::new(FixtureAssets(Arc::clone(&asset_reads)))));

    let registry = Arc::new(Registry::default());
    let (send, events) = mpsc::channel();
    let allowed = exact_url.clone();
    let app = tauri::Builder::<Wry>::default()
        .any_thread()
        .manage(Arc::clone(&registry))
        .plugin(lifecycle())
        .on_page_load(move |view, payload| {
            if view.label() == LABEL {
                let _ = send.send(Load {
                    event: payload.event(),
                    url: payload.url().clone(),
                    view: view.clone(),
                });
            }
        })
        .setup(move |app| {
            WebviewWindowBuilder::new(app, LABEL, WebviewUrl::App(PAGE.into()))
                .incognito(true)
                .on_navigation(move |candidate| *candidate == allowed)
                .build()?;
            Ok(())
        })
        .build(context)
        .expect("isolated real Wry fixture");
    let exit = app.handle().clone();

    // The event loop never blocks waiting for loss. This thread owns the
    // pending handoff while the real lifecycle plugin invalidates the document.
    let control = thread::spawn(move || {
        let result = catch_unwind(AssertUnwindSafe(|| {
            let view = next_load(&events, &exact_url, Duration::from_secs(12));
            assert!(
                asset_reads.load(Ordering::SeqCst) > 0,
                "inert page not served"
            );

            let (wakes, loss_seen) = mpsc::channel();
            let loss = Arc::new(LeaseLoss(Mutex::new(LossState {
                wake: Some(Box::new(move || {
                    let _ = wakes.send(());
                })),
                ..LossState::default()
            })));
            let exact = Arc::new(ExactNativeSource {
                registrar: Arc::new(RegistrarIdentity),
                owner_loop: Arc::new(LoopIdentity),
                channel: Arc::new(ChannelIdentity),
                binding: Arc::new(BindingIdentity),
                load_receipt: Arc::new(LoadReceiptIdentity),
                generation: NonZeroU64::new(1).unwrap(),
            });
            let lease = NativeLease {
                source: AuthenticatedNativeSource(exact),
                webview: view.clone(),
                document: exact_url.clone(),
                loss: Arc::clone(&loss),
            };
            let armed = begin(&registry, Adoption::ExplicitLinuxX86Cpu, Some(lease))
                .expect("one pending fixture lease");
            let fence = Arc::clone(armed.fence());
            let arm_by = Instant::now() + Duration::from_secs(18);
            let proof_by = arm_by + Duration::from_secs(2);
            let mut proved = false;
            let loader = |reader: OwnedFd| -> Result<VerifiedLoaderArm, ()> {
                let mut reader = UnixStream::from(reader);
                reader.set_nonblocking(true).unwrap();
                assert_eq!(
                    reader.read(&mut [0]).unwrap_err().kind(),
                    ErrorKind::WouldBlock
                );
                assert!(fence.live() && registry.0.lock().unwrap().pending.is_some());
                assert_eq!(loss_seen.try_recv(), Err(TryRecvError::Empty));
                assert!(matches!(events.try_recv(), Err(TryRecvError::Empty)));

                view.reload().expect("native same-URL Wry reload");
                next_load(&events, &exact_url, Duration::from_secs(7));
                loss_seen
                    .recv_timeout(Duration::from_secs(2))
                    .expect("exact supervisor signal from real reload");
                assert!(Instant::now() < arm_by, "watchdog cannot count as proof");
                assert_eq!(reader.read(&mut [0]).unwrap(), 0, "exact descriptor EOF");
                assert!(!fence.live());
                assert!(loss.0.lock().unwrap().lost);
                {
                    let core = registry.0.lock().unwrap();
                    assert!(core.pending.is_none() && core.active.is_none());
                }
                assert_ne!(loss_seen.try_recv(), Ok(()));
                proved = true;
                Err(()) // Refuse after observation, never create an arm or Ready witness.
            };
            assert!(armed.handoff(arm_by, proof_by, Some(loader)).is_err());
            assert!(proved, "callback rollback is not lifecycle proof");
        }));
        exit.exit(if result.is_ok() { 0 } else { 1 });
        result
    });
    let code = app.run_return(|_, _| {});
    if let Err(payload) = control.join().expect("join isolated Wry controller") {
        resume_unwind(payload);
    }
    assert_eq!(code, 0);
}
