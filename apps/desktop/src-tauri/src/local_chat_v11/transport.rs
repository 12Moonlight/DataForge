//! Native, bounded mailbox for the already-authenticated owner route.
//! No framing, socket, native worker, or serialized capability here. The
//! owner adapter must use the exact PullTicket captured before requesting
//! the Python owner-loop committed image; never look up a new turn after a wait.

use super::{display_nonblank, next, DisplayPort, Kind, LeaseFence, Snapshot, UiState};
use std::collections::BTreeMap;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Condvar, Mutex, OnceLock, TryLockError, Weak,
};
use std::time::{Duration, Instant};

pub(super) struct DocumentEpoch {
    live: AtomicBool,
}

impl Default for DocumentEpoch {
    fn default() -> Self {
        Self { live: AtomicBool::new(true) }
    }
}

impl DocumentEpoch {
    pub(super) fn live(&self) -> bool {
        self.live.load(Ordering::Acquire)
    }

    pub(super) fn invalidate(&self) {
        self.live.store(false, Ordering::Release);
    }
}

struct Pull {
    expires_at: Instant,
}

pub(crate) struct PullTicket(Arc<Pull>);

impl PullTicket {
    /// Local monotonic bound for the already-bound broker; never wire data.
    pub(crate) fn reply_deadline(&self) -> Instant {
        self.0.expires_at
    }
}

struct Demand {
    ticket: Arc<Pull>,
    claimed: bool,
    _armed: Option<Armed>,
}

const PULL_REPLY_BUDGET: Duration = Duration::from_secs(2);
const PENDING_CADENCE: Duration = Duration::from_millis(50);

// One process-wide timer, started only by a live demand. A timer entry owns
// neither endpoint, attempt nor reply. Keep one entry per mailbox, and fail
// closed if no timer slot/thread is available.
const MAX_ARMED_PULLS: usize = 128;

struct Alarm {
    scope: Weak<Shared>,
    pull: Weak<Pull>,
    at: Instant,
}

impl Alarm {
    fn fire(self) {
        let (Some(shared), Some(pull)) = (self.scope.upgrade(), self.pull.upgrade()) else {
            return;
        };
        // The timer table is unlocked before touching a mailbox. Mailbox
        // guards cover bounded in-memory work only (no call into the owner).
        let mut q = shared.queue.lock().unwrap_or_else(|e| e.into_inner());
        if q.demand.as_ref().is_some_and(|d| Arc::ptr_eq(&d.ticket, &pull)) {
            shared.expired(&mut q, (shared.clock)());
        }
    }
}

#[derive(Default)]
struct Timer {
    alarms: Mutex<BTreeMap<usize, Alarm>>,
    changed: Condvar,
}

impl Timer {
    fn arm(self: &Arc<Self>, scope: &Arc<Shared>, pull: &Arc<Pull>) -> Result<Armed, ()> {
        let key = Arc::as_ptr(scope) as usize;
        let pull_ref = Arc::downgrade(pull);
        let mut alarms = self.alarms.lock().unwrap_or_else(|e| e.into_inner());
        if alarms.len() >= MAX_ARMED_PULLS || alarms.contains_key(&key) {
            return Err(());
        }
        alarms.insert(key, Alarm { scope: Arc::downgrade(scope), pull: pull_ref.clone(), at: pull.expires_at });
        self.changed.notify_one();
        Ok(Armed { timer: Arc::clone(self), key, pull: pull_ref })
    }

    fn wait_due(&self) -> Alarm {
        let mut alarms = self.alarms.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            if let Some((&key, next)) = alarms.iter().min_by_key(|(_, alarm)| alarm.at) {
                let wait = next.at.saturating_duration_since(Instant::now());
                if wait.is_zero() {
                    // Removing under the same lock guarantees the key is present.
                    if let Some(alarm) = alarms.remove(&key) {
                        return alarm;
                    }
                } else {
                    alarms = self.changed.wait_timeout(alarms, wait).unwrap_or_else(|e| e.into_inner()).0;
                }
            } else {
                alarms = self.changed.wait(alarms).unwrap_or_else(|e| e.into_inner());
            }
        }
    }
}

struct Armed {
    timer: Arc<Timer>,
    key: usize,
    pull: Weak<Pull>,
}

impl Drop for Armed {
    fn drop(&mut self) {
        let mut alarms = self.timer.alarms.lock().unwrap_or_else(|e| e.into_inner());
        if alarms.get(&self.key).is_some_and(|a| a.pull.ptr_eq(&self.pull)) {
            alarms.remove(&self.key);
            self.timer.changed.notify_one();
        }
    }
}

fn expiry_timer() -> Option<&'static Arc<Timer>> {
    static TIMER: OnceLock<Option<Arc<Timer>>> = OnceLock::new();
    TIMER.get_or_init(|| {
        let timer = Arc::new(Timer::default());
        let runner = Arc::clone(&timer);
        std::thread::Builder::new().name("dataforge-pull-expiry".into())
            .spawn(move || loop { runner.wait_due().fire(); })
            .ok().map(|_| timer)
    }).as_ref()
}

#[derive(Default)]
struct Queue {
    demand: Option<Demand>,
    not_before: Option<Instant>,
    ready: Option<Snapshot>,
    last: Option<Snapshot>,
    seen_nonblank: bool,
}

struct Shared {
    epoch: Arc<DocumentEpoch>,
    fence: Option<Arc<LeaseFence>>,
    clock: Arc<dyn Fn() -> Instant + Send + Sync>,
    closed: AtomicBool,
    queue: Mutex<Queue>,
    autonomous: bool,
}

impl Shared {
    fn open(&self) -> bool {
        self.epoch.live() && self.fence.as_ref().map_or(true, |fence| fence.live())
            && !self.closed.load(Ordering::Acquire)
    }

    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        if let Ok(mut queue) = self.queue.try_lock() {
            *queue = Queue::default();
        }
    }

    fn close_locked(&self, queue: &mut Queue) {
        self.closed.store(true, Ordering::Release);
        *queue = Queue::default();
    }

    fn expired(&self, queue: &mut Queue, now: Instant) -> bool {
        if queue.demand.as_ref().is_some_and(|x| now >= x.ticket.expires_at) {
            self.close_locked(queue);
            true
        } else {
            false
        }
    }
}

/// Only the already-authenticated, exact owner bridge receives this endpoint.
/// A Drop or explicit failure retires the local lane, not the worker.
pub(crate) struct OwnerMailbox(Arc<Shared>);

pub(super) struct MailboxPort(Arc<Shared>);

pub(super) fn pair_fenced(
    epoch: Arc<DocumentEpoch>,
    fence: Arc<LeaseFence>,
) -> (Arc<MailboxPort>, OwnerMailbox) {
    new_pair(epoch, Some(fence), Arc::new(Instant::now), true)
}

#[cfg(test)]
fn pair(epoch: Arc<DocumentEpoch>) -> (Arc<MailboxPort>, OwnerMailbox) {
    new_pair(epoch, None, Arc::new(Instant::now), true)
}

#[cfg(test)]
fn pair_with_clock(
    epoch: Arc<DocumentEpoch>,
    clock: Arc<dyn Fn() -> Instant + Send + Sync>,
) -> (Arc<MailboxPort>, OwnerMailbox) {
    new_pair(epoch, None, clock, false)
}

fn new_pair(
    epoch: Arc<DocumentEpoch>,
    fence: Option<Arc<LeaseFence>>,
    clock: Arc<dyn Fn() -> Instant + Send + Sync>,
    autonomous: bool,
) -> (Arc<MailboxPort>, OwnerMailbox) {
    let shared = Arc::new(Shared {
        epoch, fence, clock,
        closed: AtomicBool::new(false),
        queue: Mutex::new(Queue::default()),
        autonomous,
    });
    (Arc::new(MailboxPort(Arc::clone(&shared))), OwnerMailbox(shared))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Offer {
    Accepted,
    Pending,
    RetrySame,
    Stale,
    Expired,
    Lost,
    Fault,
}

impl MailboxPort {
    pub(super) fn is_live(&self) -> bool {
        self.0.open()
    }

    pub(super) fn close(&self) {
        self.0.close();
    }

    /// Loss callback: bounded in-memory queue only. Timer entries take no
    /// mailbox guard while the timer table is locked; no Owner/IPC callback.
    pub(super) fn close_and_release(&self) {
        self.0.closed.store(true, Ordering::Release);
        let mut queue = self.0.queue.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        self.0.close_locked(&mut queue);
    }

    #[cfg(test)]
    pub(super) fn closed_and_empty(&self) -> bool {
        let queue = self.0.queue.lock().expect("fixture queue");
        self.0.closed.load(Ordering::Acquire) && queue.demand.is_none()
            && queue.ready.is_none() && queue.last.is_none() && queue.not_before.is_none()
    }
}

impl DisplayPort for MailboxPort {
    fn read_committed(&self) -> Result<Option<Snapshot>, ()> {
        if !self.0.open() {
            return Err(());
        }
        let mut q = match self.0.queue.try_lock() {
            Ok(q) => q,
            Err(TryLockError::WouldBlock) => return Ok(None),
            Err(TryLockError::Poisoned(_)) => return Err(()),
        };
        let now = (self.0.clock)();
        if !self.0.open() || self.0.expired(&mut q, now) {
            return Err(());
        }
        if let Some(image) = q.ready.take() {
            return Ok(Some(image));
        }
        if q.last.as_ref().is_some_and(|x| x.ui_state != UiState::Receiving) {
            return Ok(None); // committed terminal payload already consumed
        }
        // Polling during an existing pull never refreshes its deadline.
        // A response of Pending consumes its ticket and starts a brief local
        // cadence delay; if an owner says nothing, the original demand expires.
        if q.demand.is_none() && q.not_before.map_or(true, |wake| now >= wake) {
            let Some(expires_at) = now.checked_add(PULL_REPLY_BUDGET) else {
                self.0.close_locked(&mut q);
                return Err(());
            };
            q.not_before = None;
            let ticket = Arc::new(Pull { expires_at });
            let armed = if self.0.autonomous {
                let Some(armed) = expiry_timer().and_then(|t| t.arm(&self.0, &ticket).ok()) else {
                    self.0.close_locked(&mut q);
                    return Err(());
                };
                Some(armed)
            } else {
                None
            };
            q.demand = Some(Demand { ticket, claimed: false, _armed: armed });
        }
        Ok(None)
    }
}

impl OwnerMailbox {
    pub(crate) fn take_demand(&self) -> Option<PullTicket> {
        if !self.0.open() {
            return None;
        }
        let mut q = match self.0.queue.try_lock() {
            Ok(q) => q,
            Err(TryLockError::WouldBlock) => return None,
            Err(TryLockError::Poisoned(_)) => {
                self.0.close();
                return None;
            }
        };
        let now = (self.0.clock)();
        if !self.0.open() || self.0.expired(&mut q, now) {
            return None;
        }
        let demand = q.demand.as_mut()?;
        if demand.claimed {
            return None;
        }
        demand.claimed = true;
        Some(PullTicket(Arc::clone(&demand.ticket)))
    }

    /// One exact owner-side transport reply:
    /// * Ok(None): still live, no image yet. Completes this pull; a later
    ///   recipient poll after cadence may make a fresh ticket.
    /// * Ok(Some(image)): commit, including an already-typed terminal image.
    /// * Err(()): authenticated owner/transport loss, never cancellation.
    /// RetrySame means no decision was made under lock; retry only with this
    /// exact ticket/result, never pull a second image or extend the deadline.
    pub(crate) fn complete(
        &self,
        ticket: &PullTicket,
        result: &Result<Option<Snapshot>, ()>,
    ) -> Offer {
        if !self.0.open() {
            return Offer::Stale;
        }
        let mut q = match self.0.queue.try_lock() {
            Ok(q) => q,
            Err(TryLockError::WouldBlock) => return Offer::RetrySame,
            Err(TryLockError::Poisoned(_)) => {
                self.0.close();
                return Offer::Fault;
            }
        };
        if !self.0.open()
            || !q.demand.as_ref().is_some_and(|demand| {
                demand.claimed && Arc::ptr_eq(&demand.ticket, &ticket.0)
            })
        {
            return Offer::Stale;
        }
        let accepted_at = (self.0.clock)();
        if self.0.expired(&mut q, accepted_at) {
            return Offer::Expired;
        }
        let image = match result {
            Ok(Some(image)) => image,
            Ok(None) => {
                let Some(wake) = accepted_at.checked_add(PENDING_CADENCE) else {
                    self.0.close_locked(&mut q);
                    return Offer::Fault;
                };
                if !self.0.open() {
                    self.0.close_locked(&mut q);
                    return Offer::Stale;
                }
                if self.0.expired(&mut q, (self.0.clock)()) {
                    return Offer::Expired;
                }
                q.demand = None;
                q.not_before = Some(wake);
                return Offer::Pending;
            }
            Err(()) => {
                self.0.close_locked(&mut q);
                return Offer::Lost;
            }
        };
        let validated = next(q.last.as_ref(), q.seen_nonblank, image);
        let changes = matches!(validated, Ok(true));
        // Prepare owned data first, then recheck the same deadline. Never hold
        // raw/borrowed bytes here or publish after a late validation.
        let stored = changes.then(|| {
            (image.clone(), image.clone(),
             image.view.kind == Some(Kind::Delta) && display_nonblank(&image.view.last_delta))
        });
        if !self.0.open() {
            self.0.close_locked(&mut q);
            return Offer::Stale;
        }
        if self.0.expired(&mut q, (self.0.clock)()) {
            return Offer::Expired;
        }
        if let Err(()) = validated {
            self.0.close_locked(&mut q);
            return Offer::Fault;
        }
        q.demand = None;
        if let Some((ready, last, nonblank)) = stored {
            q.seen_nonblank |= nonblank;
            q.ready = Some(ready);
            q.last = Some(last);
        }
        Offer::Accepted
    }

    pub(crate) fn disconnect(&self) {
        self.0.close();
    }
}

impl Drop for OwnerMailbox {
    fn drop(&mut self) {
        self.disconnect();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::local_chat_v11::View;

    fn image(seq: u64, text: &str) -> Snapshot {
        Snapshot {
            view: View { receipt: Some(seq), kind: Some(Kind::Delta), last_delta: text.into() },
            ui_state: UiState::Receiving,
        }
    }

    #[test]
    fn single_demand_and_exact_reply_no_overwrite() {
        let (port, owner) = pair(Arc::new(DocumentEpoch::default()));
        assert!(owner.take_demand().is_none());
        for _ in 0..8 {
            assert!(port.read_committed().unwrap().is_none());
        }
        let token = owner.take_demand().unwrap();
        let old = PullTicket(Arc::new(Pull { expires_at: token.0.expires_at }));
        assert_eq!(owner.complete(&old, &Ok(Some(image(1, "foreign")))), Offer::Stale);
        assert!(port.read_committed().unwrap().is_none());
        assert!(owner.take_demand().is_none());
        assert_eq!(owner.complete(&token, &Ok(Some(image(1, "x")))), Offer::Accepted);
        assert_eq!(owner.complete(&token, &Ok(Some(image(1, "altered")))), Offer::Stale);
        assert!(owner.take_demand().is_none());
        let got = port.read_committed().unwrap().unwrap();
        assert_eq!(got.view.last_delta, "x");
        assert!(owner.take_demand().is_none());
    }

    #[test]
    fn old_document_and_old_attempt_never_feed_new_receiver() {
        let epoch = Arc::new(DocumentEpoch::default());
        let (old, a) = pair(Arc::clone(&epoch));
        assert!(old.read_committed().unwrap().is_none());
        let late = a.take_demand().unwrap();
        epoch.invalidate(); // same URL reload: replacement epoch, not same identity
        let (new, b) = pair(Arc::new(DocumentEpoch::default()));
        assert!(new.read_committed().unwrap().is_none());
        let now = b.take_demand().unwrap();
        assert_eq!(a.complete(&late, &Ok(Some(image(1, "old")))), Offer::Stale);
        assert_eq!(b.complete(&late, &Ok(Some(image(1, "old")))), Offer::Stale);
        assert!(old.read_committed().is_err());
        assert_eq!(b.complete(&now, &Ok(Some(image(1, "new")))), Offer::Accepted);
        assert_eq!(new.read_committed().unwrap().unwrap().view.last_delta, "new");
    }

    #[test]
    fn producer_loss_and_native_retire_are_local() {
        let (p, o) = pair(Arc::new(DocumentEpoch::default()));
        let _ = p.read_committed();
        let t = o.take_demand().unwrap();
        assert_eq!(o.complete(&t, &Ok(Some(image(1, "pending")))), Offer::Accepted);
        drop(o);
        assert!(p.read_committed().is_err());
        let (p, o) = pair(Arc::new(DocumentEpoch::default()));
        let _ = p.read_committed();
        let t = o.take_demand().unwrap();
        p.close();
        assert_eq!(o.complete(&t, &Ok(Some(image(1, "late")))), Offer::Stale);
    }

    #[test]
    fn malformed_commit_seals_without_retry() {
        let (p, o) = pair(Arc::new(DocumentEpoch::default()));
        let _ = p.read_committed();
        let t = o.take_demand().unwrap();
        assert_eq!(o.complete(&t, &Ok(Some(image(2, "gap")))), Offer::Fault);
        assert!(p.read_committed().is_err());
        assert!(o.take_demand().is_none());
    }
}


#[cfg(test)]
mod deadline_tests {
    use super::*;
    use crate::local_chat_v11::View;
    use std::sync::atomic::AtomicU64;

    fn controlled() -> (Arc<MailboxPort>, OwnerMailbox, Arc<AtomicU64>, Instant) {
        let zero = Instant::now();
        let millis = Arc::new(AtomicU64::new(0));
        let sample = Arc::clone(&millis);
        let (port, owner) = pair_with_clock(
            Arc::new(DocumentEpoch::default()),
            Arc::new(move || zero + Duration::from_millis(sample.load(Ordering::Relaxed))),
        );
        (port, owner, millis, zero)
    }

    fn image(seq: u64, kind: Kind, phase: UiState) -> Snapshot {
        Snapshot {
            view: View { receipt: Some(seq), kind: Some(kind), last_delta: "fixture".into() },
            ui_state: phase,
        }
    }

    #[test]
    fn claim_after_silence_and_poll_never_refresh_original_deadline() {
        let (port, owner, clock, zero) = controlled();
        assert!(port.read_committed().unwrap().is_none());
        clock.store(1_500, Ordering::Relaxed);
        for _ in 0..10 {
            assert!(port.read_committed().unwrap().is_none());
        }
        let ticket = owner.take_demand().unwrap();
        assert_eq!(ticket.reply_deadline(), zero + PULL_REPLY_BUDGET);
        clock.store(1_999, Ordering::Relaxed);
        assert!(port.read_committed().unwrap().is_none());
        clock.store(2_000, Ordering::Relaxed);
        let value = Ok(Some(image(1, Kind::Delta, UiState::Receiving)));
        assert_eq!(owner.complete(&ticket, &value), Offer::Expired);
        assert!(port.read_committed().is_err());
        assert!(owner.take_demand().is_none());
        let q = owner.0.queue.lock().unwrap();
        assert!(q.demand.is_none() && q.ready.is_none() && q.last.is_none());
    }

    #[test]
    fn unclaimed_demand_also_expires() {
        let (port, owner, clock, _) = controlled();
        let _ = port.read_committed();
        clock.store(2_000, Ordering::Relaxed);
        assert!(owner.take_demand().is_none());
        assert!(port.read_committed().is_err());
    }

    #[test]
    fn pending_closes_one_ticket_then_respects_local_cadence() {
        let (port, owner, clock, zero) = controlled();
        let _ = port.read_committed();
        let old = owner.take_demand().unwrap();
        clock.store(40, Ordering::Relaxed);
        assert_eq!(owner.complete(&old, &Ok(None)), Offer::Pending);
        assert_eq!(owner.complete(&old, &Ok(None)), Offer::Stale);
        let _ = port.read_committed();
        clock.store(89, Ordering::Relaxed);
        let _ = port.read_committed();
        assert!(owner.take_demand().is_none());
        clock.store(90, Ordering::Relaxed);
        let _ = port.read_committed();
        let new = owner.take_demand().unwrap();
        assert!(!Arc::ptr_eq(&new.0, &old.0));
        assert_eq!(new.reply_deadline(), zero + Duration::from_millis(2_090));
        let value = Ok(Some(image(1, Kind::Delta, UiState::Receiving)));
        assert_eq!(owner.complete(&old, &value), Offer::Stale);
        assert_eq!(owner.complete(&new, &value), Offer::Accepted);
        assert!(port.read_committed().unwrap().is_some());
    }

    #[test]
    fn busy_retry_preserves_due_time_and_foreign_ticket_never_commits() {
        let (port, owner, clock, zero) = controlled();
        let _ = port.read_committed();
        let right = owner.take_demand().unwrap();
        clock.store(1_950, Ordering::Relaxed);
        {
            let _contended = owner.0.queue.lock().unwrap();
            assert_eq!(owner.complete(&right, &Ok(None)), Offer::RetrySame);
        }
        clock.store(2_001, Ordering::Relaxed);
        let fake = PullTicket(Arc::new(Pull { expires_at: zero + Duration::from_secs(4) }));
        assert_eq!(owner.complete(&fake, &Ok(None)), Offer::Stale);
        assert!(port.is_live());
        assert_eq!(owner.complete(&right, &Ok(None)), Offer::Expired);
        assert!(port.read_committed().is_err());
    }

    #[test]
    fn loss_and_typed_terminal_are_distinct_from_pending() {
        let (port, owner, _, _) = controlled();
        let _ = port.read_committed();
        let ticket = owner.take_demand().unwrap();
        assert_eq!(owner.complete(&ticket, &Err(())), Offer::Lost);
        assert!(port.read_committed().is_err());

        let (port, owner, clock, _) = controlled();
        for (i, kind, phase) in [
            (1, Kind::Delta, UiState::Receiving),
            (2, Kind::Stop, UiState::Receiving),
            (3, Kind::End, UiState::WireEnded),
        ] {
            assert!(port.read_committed().unwrap().is_none());
            let ticket = owner.take_demand().unwrap();
            assert_eq!(owner.complete(&ticket, &Ok(Some(image(i, kind, phase)))), Offer::Accepted);
            let snapshot = port.read_committed().unwrap().unwrap();
            assert!(snapshot.ui_state == phase);
        }
        clock.store(10_000, Ordering::Relaxed);
        assert!(port.read_committed().unwrap().is_none());
        assert!(owner.take_demand().is_none());
        assert!(port.is_live());
    }

    #[test]
    fn crossing_bound_during_validation_cannot_commit() {
        let zero = Instant::now();
        let count = Arc::new(AtomicU64::new(0));
        let sample = Arc::clone(&count);
        let (port, owner) = pair_with_clock(
            Arc::new(DocumentEpoch::default()),
            Arc::new(move || zero + Duration::from_millis(match sample.fetch_add(1, Ordering::Relaxed) {
                0 | 1 => 0,
                2 => 1_999,
                _ => 2_000,
            })),
        );
        let _ = port.read_committed(); // sample 0
        let token = owner.take_demand().unwrap(); // sample 1
        assert_eq!(owner.complete(&token, &Ok(Some(image(1, Kind::Delta, UiState::Receiving)))),
                   Offer::Expired); // samples 2 and 3, no late publication
        assert!(port.read_committed().is_err());
    }

    #[test]
    fn accept_before_deadline_can_be_read_after_it_without_new_pull() {
        let (port, owner, clock, _) = controlled();
        let _ = port.read_committed();
        let token = owner.take_demand().unwrap();
        clock.store(1_999, Ordering::Relaxed);
        assert_eq!(owner.complete(&token, &Ok(Some(image(1, Kind::Delta, UiState::Receiving)))),
                   Offer::Accepted);
        clock.store(5_000, Ordering::Relaxed);
        assert!(port.read_committed().unwrap().is_some());
        assert!(owner.take_demand().is_none());
    }
}

#[cfg(test)]
mod timer_tests {
    use super::*;
    use crate::local_chat_v11::View;
    use std::sync::atomic::AtomicU64;

    fn controlled(epoch: Arc<DocumentEpoch>) -> (Arc<MailboxPort>, OwnerMailbox, Arc<AtomicU64>) {
        let zero = Instant::now();
        let ms = Arc::new(AtomicU64::new(0));
        let sample = Arc::clone(&ms);
        let (port, owner) = pair_with_clock(
            epoch, Arc::new(move || zero + Duration::from_millis(sample.load(Ordering::Relaxed))),
        );
        (port, owner, ms)
    }

    // Drive production registration and callback directly; don't wait on an
    // OS timer or poll either side of the mailbox to trigger expiry.
    fn arm(driver: &Arc<Timer>, port: &MailboxPort) {
        assert!(port.read_committed().unwrap().is_none());
        let mut q = port.0.queue.lock().unwrap();
        let demand = q.demand.as_mut().unwrap();
        demand._armed = Some(driver.arm(&port.0, &demand.ticket).unwrap());
    }

    fn dequeue(driver: &Timer, port: &MailboxPort) -> Alarm {
        driver.alarms.lock().unwrap().remove(&(Arc::as_ptr(&port.0) as usize)).unwrap()
    }

    fn delta(text: &str) -> Result<Option<Snapshot>, ()> {
        Ok(Some(Snapshot {
            view: View { receipt: Some(1), kind: Some(Kind::Delta), last_delta: text.into() },
            ui_state: UiState::Receiving,
        }))
    }

    #[test]
    fn due_callback_clears_unpolled_demand_and_previous_receipt() {
        let (port, owner, ms) = controlled(Arc::new(DocumentEpoch::default()));
        let driver = Arc::new(Timer::default());
        arm(&driver, &port);
        let token = owner.take_demand().unwrap();
        assert_eq!(owner.complete(&token, &delta("first")), Offer::Accepted);
        assert!(driver.alarms.lock().unwrap().is_empty());
        assert!(port.read_committed().unwrap().is_some());
        arm(&driver, &port); // this time not even claimed
        let alarm = dequeue(&driver, &port);
        ms.store(2_000, Ordering::Relaxed);
        alarm.fire(); // neither endpoint polls here
        assert!(!port.is_live());
        let q = port.0.queue.lock().unwrap();
        assert!(q.demand.is_none() && q.ready.is_none() && q.last.is_none());
        assert!(!q.seen_nonblank);
    }

    #[test]
    fn dequeued_old_callback_cannot_remove_new_pending_ticket() {
        let (port, owner, ms) = controlled(Arc::new(DocumentEpoch::default()));
        let driver = Arc::new(Timer::default());
        arm(&driver, &port);
        let token = owner.take_demand().unwrap();
        let old_alarm = dequeue(&driver, &port);
        ms.store(100, Ordering::Relaxed);
        assert_eq!(owner.complete(&token, &Ok(None)), Offer::Pending);
        ms.store(150, Ordering::Relaxed);
        arm(&driver, &port);
        let live = owner.take_demand().unwrap();
        ms.store(2_000, Ordering::Relaxed);
        old_alarm.fire();
        assert!(port.is_live());
        assert_eq!(owner.complete(&live, &delta("new")), Offer::Accepted);
        assert!(driver.alarms.lock().unwrap().is_empty());
    }

    #[test]
    fn accepted_image_is_not_removed_by_callback_already_dequeued() {
        let (port, owner, ms) = controlled(Arc::new(DocumentEpoch::default()));
        let driver = Arc::new(Timer::default());
        arm(&driver, &port);
        let token = owner.take_demand().unwrap();
        let old_alarm = dequeue(&driver, &port);
        ms.store(1_999, Ordering::Relaxed);
        assert_eq!(owner.complete(&token, &delta("accepted")), Offer::Accepted);
        ms.store(4_000, Ordering::Relaxed);
        old_alarm.fire();
        assert!(port.is_live());
        assert_eq!(port.read_committed().unwrap().unwrap().view.last_delta, "accepted");
    }

    #[test]
    fn weak_old_scope_neither_keeps_endpoints_alive_nor_reaches_replacement() {
        let epoch = Arc::new(DocumentEpoch::default());
        let (old, former, _) = controlled(Arc::clone(&epoch));
        let driver = Arc::new(Timer::default());
        arm(&driver, &old);
        let old_alarm = dequeue(&driver, &old);
        let old_ticket = former.take_demand().unwrap();
        epoch.invalidate(); // independent new document at the same URL
        drop(former);
        drop(old);
        assert!(old_alarm.scope.upgrade().is_none());
        assert!(old_alarm.pull.upgrade().is_some()); // a broker may still hold old ticket
        let (new, owner, _) = controlled(Arc::new(DocumentEpoch::default()));
        arm(&driver, &new);
        let live = owner.take_demand().unwrap();
        old_alarm.fire();
        assert_eq!(owner.complete(&old_ticket, &delta("old")), Offer::Stale);
        assert_eq!(owner.complete(&live, &delta("new")), Offer::Accepted);
    }
}
