//! Guard descriptor arm and Owner proof with separate native deadlines.
//! The caller supplies an absolute monotonic cutoff. No clock is read from
//! a renderer, helper message or environment variable.
use super::{LeaseLoss, Reply, UNAVAILABLE};
use std::sync::{Arc, Condvar, Mutex, Weak};
use std::time::Instant;

struct Watch {
    pending: Mutex<bool>,
    changed: Condvar,
}

/// Only the authenticated source owns the strong lifetime. This guard can
/// revoke it while the bootstrap callback is stalled, not interrupt foreign
/// code or certify that the peer has cleaned up.
pub(super) struct StageDeadline {
    cutoff: Instant,
    watch: Option<Arc<Watch>>,
}

impl StageDeadline {
    pub(super) fn start(cutoff: Instant, loss: Weak<LeaseLoss>) -> Reply<Self> {
        if Instant::now() >= cutoff {
            return Err(UNAVAILABLE);
        }
        let watch = Arc::new(Watch {
            pending: Mutex::new(true),
            changed: Condvar::new(),
        });
        let alarm = Arc::clone(&watch);
        std::thread::Builder::new()
            .name("df-load-watch".into())
            .spawn(move || {
                let mut pending = alarm.pending.lock().unwrap_or_else(|e| e.into_inner());
                while *pending {
                    let remaining = cutoff.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        *pending = false;
                        drop(pending);
                        // Close the exact writer and wake independently of the
                        // loader. No timer lock across presentation cleanup.
                        if let Some(source) = loss.upgrade() {
                            source.invalidate();
                        }
                        return;
                    }
                    pending = alarm.changed.wait_timeout(pending, remaining)
                        .unwrap_or_else(|e| e.into_inner()).0;
                }
            })
            .map_err(|_| UNAVAILABLE)?;
        Ok(Self { cutoff, watch: Some(watch) })
    }

    pub(super) fn cutoff(&self) -> Instant {
        self.cutoff
    }

    fn finish(&mut self) -> bool {
        let Some(watch) = self.watch.take() else { return false; };
        let mut pending = watch.pending.lock().unwrap_or_else(|e| e.into_inner());
        // The alarm need not have been scheduled yet. A late handoff still fails.
        let timely = *pending && Instant::now() < self.cutoff;
        *pending = false;
        watch.changed.notify_one();
        timely
    }

    pub(super) fn accept(mut self) -> bool {
        self.finish()
    }
}

impl Drop for StageDeadline {
    fn drop(&mut self) {
        // The owning loader or lease revokes on refusal or unwind.
        // Don't leave a sleeping timer after failure or successful handoff.
        self.finish();
    }
}
