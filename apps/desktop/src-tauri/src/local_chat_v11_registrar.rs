//! Private Linux x86_64 CPU desktop registrar. The stock launcher and its
//! authenticated handoff do not exist here. No renderer entrypoint and no
//! production constructors for NativeLease or VerifiedReadySnapshot.

use super::*;

#[path = "local_chat_v11_loss.rs"]
mod native_loss;
use native_loss::LossWriter;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_component_inventory.rs"]
pub(crate) mod component_inventory;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_child_peer.rs"]
pub(crate) mod child_peer;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_child_image.rs"]
pub(crate) mod child_image;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_bootstrap_fd.rs"]
mod bootstrap_fd;

#[path = "local_chat_v11_bootstrap.rs"]
mod bootstrap;

#[path = "local_chat_v11_loader.rs"]
mod loader;
pub(crate) use loader::{LoaderChallenge, LoaderOffer, VerifiedLoaderArm};
use loader::LoaderGate;
#[cfg(test)]
use std::os::fd::OwnedFd;

// Signal only, never block for worker cleanup or invoke UI callbacks.
type WakeSupervisor = Box<dyn FnOnce() + Send + 'static>;

fn wake_supervisor(wake: Option<WakeSupervisor>) {
    if let Some(wake) = wake {
        // A faulty wake must not escape or stand for worker cleanup evidence.
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(wake));
    }
}

#[derive(Default)]
struct LossState {
    lost: bool,
    armed: Option<ExactOwnerLoss>,
    wake: Option<WakeSupervisor>,
    writer: Option<LossWriter>,
    receipt_wait_claimed: bool,
    receipt_wake: Option<LossWriter>,
}

/// Kept by the original native lifecycle, independently of the UI. It must
/// invalidate this exact signal before losing/replacing its source or document.
pub(crate) struct LeaseLoss(Mutex<LossState>);

#[cfg(test)]
pub(super) fn fixture_lifecycle_signal() -> Arc<LeaseLoss> {
    Arc::new(LeaseLoss(Mutex::new(LossState::default())))
}

impl LeaseLoss {
    fn arm(self: &Arc<Self>, exact: ExactOwnerLoss) -> Result<(), ()> {
        #[cfg(test)]
        {
            self.arm_checked(exact, || {})
        }
        #[cfg(not(test))]
        {
            self.arm_checked(exact)
        }
    }

    fn arm_refusal(state: &LossState, exact: &ExactOwnerLoss) -> Option<bool> {
        if state.lost {
            return Some(false);
        }
        let armed = state.armed.as_ref()?;
        Some(armed.registry.ptr_eq(&exact.registry)
            && armed.right.epoch.ptr_eq(&exact.right.epoch)
            && armed.right.claim.ptr_eq(&exact.right.claim)
            && armed.fence.ptr_eq(&exact.fence)
            && armed.right.epoch.upgrade().is_some_and(|epoch| epoch.live())
            && armed.right.claim.upgrade().is_some_and(|claim| {
                armed.fence.ptr_eq(&Arc::downgrade(&claim.fence)) && claim.fence.live()
            }))
    }

    fn refuse_arm(mut exact: ExactOwnerLoss, redundant_live: bool) -> Result<(), ()> {
        if redundant_live {
            // Only the redundant destructor is disabled; the original
            // observer still owns revocation for this live registration.
            exact.fence = Weak::new();
            exact.registry = Weak::new();
        }
        Err(())
    }

    fn arm_checked(
        self: &Arc<Self>,
        exact: ExactOwnerLoss,
        #[cfg(test)] prechecked: impl FnOnce(),
    ) -> Result<(), ()> {
        let registry = exact.registry.upgrade().ok_or(())?;
        let initial_refusal = {
            let state = self.0.lock().map_err(|_| ())?;
            Self::arm_refusal(&state, &exact)
        };
        if let Some(redundant_live) = initial_refusal {
            return Self::refuse_arm(exact, redundant_live);
        }
        #[cfg(test)]
        prechecked();

        // Never hold the state used by invalidate() while waiting for
        // presentation. Invalidate releases state before Registry work.
        let mut watch = registry.1.lock().map_err(|_| ())?;
        let mut state = self.0.lock().map_err(|_| ())?;
        if let Some(redundant_live) = Self::arm_refusal(&state, &exact) {
            drop(state);
            drop(watch);
            return Self::refuse_arm(exact, redundant_live);
        }
        if watch.loss.strong_count() != 0 || !watch.epoch.live()
            || !exact.right.epoch.ptr_eq(&Arc::downgrade(&watch.epoch))
            || !exact.fence.upgrade().is_some_and(|fence| fence.live())
        {
            drop(state);
            drop(watch);
            return Self::refuse_arm(exact, false);
        }
        watch.loss = Arc::downgrade(self);
        state.armed = Some(exact);
        Ok(())
    }

    pub(crate) fn invalidate(&self) {
        let (exact, wake, writer, receipt_wake) = {
            let mut state = self.0.lock().unwrap_or_else(|err| err.into_inner());
            if state.lost {
                return;
            }
            // Linearize against Registry::publish_attached while recording
            // loss. Dropping the revoker to clear the mailbox/Registry may
            // call Tauri; that must happen after releasing this mutex.
            if let Some(fence) = state.armed.as_ref().and_then(|exact| exact.fence.upgrade()) {
                fence.state.store(FENCE_CLOSED, Ordering::SeqCst);
            }
            state.lost = true;
            (state.armed.take(), state.wake.take(), state.writer.take(), state.receipt_wake.take())
        };
        if let Some(exact) = exact.as_ref() {
            exact.close_delivery();
        }
        // Sole Rust writer closes here. The reader sees EOF after the
        // fence/mailbox is closed and before presentation cleanup can block.
        drop(writer);
        // A separate private poll wake; it is neither the moved loss reader
        // nor a receipt. Do not wait for the child or the Registry to retire.
        drop(receipt_wake);
        // Registry/Tauri cleanup may now block without holding up the
        // supervisor. The wake is a signal, not a worker Stop receipt.
        wake_supervisor(wake);
        // Source loss can precede navigation. A retained stale handle must
        // neither block the next lease nor remove its watch.
        if let Some(registry) = exact.as_ref().and_then(|right| right.registry.upgrade()) {
            let mut watch = registry.1.lock().unwrap_or_else(|err| err.into_inner());
            if std::ptr::eq(watch.loss.as_ptr(), self) {
                watch.loss = Weak::new();
            }
        }
        drop(exact);
    }
}

impl Drop for LeaseLoss {
    fn drop(&mut self) {
        self.invalidate();
    }
}

/// Linear, non-serializable intake. Future constructors must get all fields
/// from the trusted source/registrar, including exact native document
/// incarnation and independently retained supervisor cleanup authority. URL
/// equality, UI state, environment flags and installer readiness aren't input
/// authority. This branch deliberately has no production maker.
pub(crate) struct NativeLease {
    source: AuthenticatedNativeSource,
    webview: Webview,
    document: Url,
    loss: Arc<LeaseLoss>,
}

pub(crate) struct ArmedLease {
    gate: LoaderGate,
    pending: PendingLinuxCpuReview,
    webview: Webview,
    loss: Weak<LeaseLoss>,
}

pub(crate) fn begin(
    registry: &Arc<Registry>,
    adoption: Adoption,
    lease: Option<NativeLease>,
) -> Reply<ArmedLease> {
    if !cfg!(all(target_os = "linux", target_arch = "x86_64"))
        || !matches!(adoption, Adoption::ExplicitLinuxX86Cpu)
    {
        return Err(UNAVAILABLE);
    }
    let NativeLease { source, webview, document, loss } = lease.ok_or(UNAVAILABLE)?;
    // A caller must independently retain source lifecycle. The adapter must
    // never keep a lost source artificially alive across proof or Ready.
    let original_loss = Arc::downgrade(&loss);
    let mut pending = registry.begin_linux_cpu_review(
        adoption, Some(&source), &webview, document, |exact| loss.arm(exact),
    )?;
    drop(loss);
    if !pending.fence().live() {
        return Err(UNAVAILABLE);
    }
    pending.loader_loss = Some(original_loss.clone());
    let gate = LoaderGate::new(Arc::clone(&pending.original),
        Arc::clone(pending.fence()), original_loss.clone());
    Ok(ArmedLease { gate, pending, webview, loss: original_loss })
}

struct NativeBroker {
    original: Arc<ExactNativeSource>,
    mailbox: Option<OwnerMailbox>,
}

impl NativeBroker {
    fn attach(&mut self, mailbox: OwnerMailbox, challenge: BrokerChallenge)
        -> Result<BrokerAttached, ()>
    {
        if self.mailbox.is_some() || !Arc::ptr_eq(&self.original, &challenge.original) {
            return Err(());
        }
        self.mailbox = Some(mailbox);
        Ok(BrokerAttached { nonce: challenge.nonce, original: challenge.original })
    }
}

struct ReadyNonce;

/// Fresh only after broker attachment. For the trusted native sender, never
/// an IPC token. A nonce by itself is not a load/Ready observation.
#[derive(Clone)]
pub(crate) struct ReadyChallenge {
    nonce: Arc<ReadyNonce>,
    original: Arc<ExactNativeSource>,
}

pub(crate) struct VerifiedReadySnapshot {
    nonce: Arc<ReadyNonce>,
    original: Arc<ExactNativeSource>,
    model_id: String,
}

impl ReadyChallenge {
    fn after_attach(original: Arc<ExactNativeSource>) -> Self {
        Self { nonce: Arc::new(ReadyNonce), original }
    }

    fn matches(&self, observed: &VerifiedReadySnapshot, model: &str) -> bool {
        Arc::ptr_eq(&self.nonce, &observed.nonce)
            && Arc::ptr_eq(&self.original, &observed.original)
            && self.original.same(&observed.original)
            && valid_model(&observed.model_id) && observed.model_id == model
    }
}

pub(crate) struct BoundLease {
    gate: LoaderGate,
    registry: Arc<Registry>,
    registration: Registration,
    webview: Webview,
    loss: Weak<LeaseLoss>,
    broker: NativeBroker,
    ready: ReadyChallenge,
}

impl ArmedLease {
    /// The trusted producer must use this same lifetime fence. It is not a
    /// live-lookaside permission to dispatch or a renderer credential.
    pub(crate) fn fence(&self) -> &Arc<LeaseFence> {
        self.pending.fence()
    }

    /// Deliver one offer containing the exact reader and native challenge
    /// together, after the deadline watches are armed. The trusted adapter
    /// must independently attest reader arm on the original Owner loop, not
    /// treat send/queue/retention or consumption as evidence. There is no
    /// production authority issuer here and no wire/renderer entry point.
    pub(crate) fn handoff_to_host(
        self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<LoadedLease> {
        let deadline = self.gate.handoff_to_host(arm_by, proof_by, loader)?;
        Ok(LoadedLease(self, deadline))
    }

    #[cfg(test)]
    fn handoff(
        self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<LoadedLease> {
        let deadline = self.gate.handoff(arm_by, proof_by, loader)?;
        Ok(LoadedLease(self, deadline))
    }
}

/// Exact reader armed; no application worker, measured load, or display
/// has been proved yet. A trusted caller must reserve before activation.
pub(crate) struct LoadedLease(ArmedLease, bootstrap::StageDeadline);

pub(super) struct AwaitingMeasuredOwner {
    lease: LoadedLease,
    reserved: preload::DesktopLoadReservation,
}

impl LoadedLease {
    pub(super) fn reserve_desktop_load(self, selected_model: String) -> Reply<AwaitingMeasuredOwner> {
        if !self.0.gate.eligible() {
            return Err(UNAVAILABLE);
        }
        let reserved = preload::DesktopLoadReservation::reserve(
            Arc::clone(&self.0.pending.original), Arc::clone(self.0.pending.fence()),
            self.0.loss.clone(), selected_model, self.1.cutoff(),
        )?;
        Ok(AwaitingMeasuredOwner { lease: self, reserved })
    }

    fn attach(self, proof: VerifiedOwnerProof) -> Reply<BoundLease> {
        let LoadedLease(ArmedLease { gate, pending, webview, loss }, deadline) = self;
        if !gate.eligible() || Instant::now() >= deadline.cutoff() {
            return Err(UNAVAILABLE);
        }
        let registry = Arc::clone(&pending.registry);
        let mut broker = NativeBroker { original: Arc::clone(&pending.original), mailbox: None };
        let registration = pending.publish(proof, deadline.cutoff(), |mailbox, challenge| {
            if !gate.eligible() || Instant::now() >= deadline.cutoff() {
                return Err(());
            }
            broker.attach(mailbox, challenge)
        })?;
        let ready = ReadyChallenge::after_attach(Arc::clone(&broker.original));
        let bound = BoundLease { gate, registry, registration, webview, loss, broker, ready };
        bound.arm_ready_deadline(deadline)?;
        Ok(bound)
    }
}

impl AwaitingMeasuredOwner {
    /// Native-local scope only. It may be supplied to an independent measured
    /// load observer, never to a renderer or HTTP caller.
    pub(super) fn load_scope(&self) -> &preload::LoadObservationScope {
        self.reserved.scope()
    }

    /// Missing/mismatched evidence consumes this attempt. The retained lease
    /// performs ordinary exact source cleanup on refusal. No retry or Ready.
    pub(super) fn attach_measured(
        self, measured: Option<preload::MeasuredOwnerLoad>,
    ) -> Reply<BoundLease> {
        let proof = self.reserved.materialize(measured)?;
        self.lease.attach(proof)
    }
}

fn waiting_for_ready(deadline: Option<Instant>, now: Instant) -> bool {
    deadline.is_some() && !bound_expired(deadline, now)
}

/// Call with the exact slot selected under Core. All readers of the display
/// gate also hold Core, so a refused transition cannot escape this guard.
fn confirm_display_in_bound_window(
    fence: &LeaseFence,
    bound_wait: &mut Option<Instant>,
    mut now: impl FnMut() -> Instant,
) -> bool {
    if !waiting_for_ready(*bound_wait, now()) || !fence.confirm_display() {
        return false;
    }
    if !waiting_for_ready(*bound_wait, now()) {
        // The CAS may have crossed the cutoff. Keep the original deadline
        // and seal the exact fence before Core readers can observe Ready.
        // The caller's ordinary refusal Drop handles cleanup outside Core.
        fence.state.store(FENCE_CLOSED, Ordering::SeqCst);
        return false;
    }
    *bound_wait = None;
    true
}

impl BoundLease {
    fn slot_is_exact_and_live(&self, core: &Core) -> bool {
        let scope = &self.registration.0;
        self.gate.eligible() && self.loss.strong_count() != 0 && self.broker.mailbox.is_some()
            && core.active.as_ref().is_some_and(|slot| Arc::ptr_eq(&slot.scope, scope))
            && scope.epoch.live() && scope.claim.fence.published() && scope.port.is_live()
    }

    fn arm_ready_deadline(&self, proof: bootstrap::StageDeadline) -> Reply<()> {
        if !caller_is(&self.webview, &self.registration.0) {
            return Err(UNAVAILABLE);
        }
        let mut core = self.registry.0.lock().map_err(|_| UNAVAILABLE)?;
        if !self.slot_is_exact_and_live(&core) || core.bound_wait.is_some()
            || core.active.as_ref().is_some_and(|slot| slot.ordered.is_some())
        {
            return Err(UNAVAILABLE);
        }
        // Keep the original proof watch alive across presentation calls and
        // lock contention. Its timer never takes Registry while holding Watch.
        if !proof.accept() {
            return Err(UNAVAILABLE);
        }
        core.bound_wait = Some(Instant::now().checked_add(BOUND_TTL).ok_or(UNAVAILABLE)?);
        self.registry.arm_bound_expiry(&mut core)
    }

    fn current(&self) -> bool {
        if !caller_is(&self.webview, &self.registration.0) {
            return false;
        }
        let Ok(core) = self.registry.0.lock() else { return false; };
        self.slot_is_exact_and_live(&core) && !bound_expired(core.bound_wait, Instant::now())
    }

    pub(crate) fn ready_challenge(&self) -> Reply<ReadyChallenge> {
        self.current().then(|| self.ready.clone()).ok_or(UNAVAILABLE)
    }

    /// Bound alone gives no ready session. Refusal consumes this offer and
    /// retires that exact display lane; no automatic replacement or retry.
    pub(crate) fn accept_ready(self, observed: VerifiedReadySnapshot) -> Reply<ReadyLease> {
        if !self.ready.matches(&observed, &self.registration.0.model)
            || !caller_is(&self.webview, &self.registration.0)
        {
            return Err(UNAVAILABLE);
        }
        {
            let mut core = self.registry.0.lock().map_err(|_| UNAVAILABLE)?;
            if !self.slot_is_exact_and_live(&core)
                || core.active.as_ref().is_some_and(|slot| slot.ordered.is_some())
            {
                return Err(UNAVAILABLE);
            }
            // The original bound cutoff must remain live through the exact
            // transition. Concurrent source loss cannot be overwritten.
            if !confirm_display_in_bound_window(
                &self.registration.0.claim.fence, &mut core.bound_wait, Instant::now,
            ) {
                return Err(UNAVAILABLE);
            }
        }
        Ok(ReadyLease(self))
    }
}

impl Drop for BoundLease {
    fn drop(&mut self) {
        self.gate.revoke();
        let _ = self.registry.revoke(&self.registration);
    }
}

/// Native display eligibility only. No worker start/cancel/shutdown proof.
pub(crate) struct ReadyLease(BoundLease);

impl ReadyLease {
    /// Call at the immediate native receiver gate; do not cache readiness or
    /// interpret this as a cross-thread dispatch/admission permit.
    pub(crate) fn registration(&self) -> Option<&Registration> {
        self.0.current().then_some(&self.0.registration)
    }

    /// The already authenticated broker may carry only this typed mailbox;
    /// each operation rechecks closure. There is still no real transport.
    pub(crate) fn mailbox(&self) -> Option<&OwnerMailbox> {
        if self.registration().is_none() {
            return None;
        }
        self.0.broker.mailbox.as_ref()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;

    fn source() -> Arc<ExactNativeSource> {
        Arc::new(ExactNativeSource {
            registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
            channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
            load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
        })
    }

    fn loss(wakes: &Arc<AtomicUsize>) -> LeaseLoss {
        let wakes = Arc::clone(wakes);
        LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(move || { wakes.fetch_add(1, Ordering::SeqCst); })),
            ..LossState::default()
        }))
    }

    fn staged(registry: &Arc<Registry>) -> (Arc<PermitId>, Arc<DocumentEpoch>) {
        let mut core = registry.0.lock().unwrap();
        let permit = Arc::new(PermitId::default());
        core.pending = Some(Arc::clone(&permit));
        (permit, Arc::clone(&core.epoch))
    }

    fn observed(challenge: &ReadyChallenge, model: &str) -> VerifiedReadySnapshot {
        VerifiedReadySnapshot {
            nonce: Arc::clone(&challenge.nonce), original: Arc::clone(&challenge.original),
            model_id: model.to_owned(),
        }
    }

    #[test]
    fn default_off_and_missing_native_lease_fail_closed() {
        let registry = Arc::new(Registry::default());
        assert!(begin(&registry, Adoption::default(), None).is_err());
        assert!(begin(&registry, Adoption::ExplicitLinuxX86Cpu, None).is_err());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn loss_before_arm_refuses_and_wakes_once() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let loss = Arc::new(loss(&wakes));
        loss.invalidate();
        assert!(registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).is_err());
        loss.invalidate();
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
        assert!(!permit.fence.live());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn same_signal_cannot_arm_for_another_registration() {
        let original = Arc::new(Registry::default());
        let foreign = Arc::new(Registry::default());
        let (a, ea) = staged(&original);
        let (b, eb) = staged(&foreign);
        let wakes = Arc::new(AtomicUsize::new(0));
        let loss = Arc::new(loss(&wakes));
        original.arm_exact_source_loss(&ea, &a, |exact| loss.arm(exact)).unwrap();
        assert!(foreign.arm_exact_source_loss(&eb, &b, |exact| loss.arm(exact)).is_err());
        assert!(!b.fence.live());
        assert!(a.fence.live());
        loss.invalidate();
        assert!(!a.fence.live());
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn first_arm_wait_does_not_delay_pre_arm_loss() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let (wake_tx, wake_rx) = std::sync::mpsc::channel();
        let signal = Arc::new(LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(move || { let _ = wake_tx.send(()); })),
            ..LossState::default()
        })));
        let held_watch = registry.1.lock().unwrap();
        let (checked_tx, checked_rx) = std::sync::mpsc::channel();
        let arm_registry = Arc::clone(&registry);
        let arm_permit = Arc::clone(&permit);
        let arm_signal = Arc::clone(&signal);
        let arm = std::thread::spawn(move || {
            arm_registry.arm_exact_source_loss(&epoch, &arm_permit, |exact| {
                arm_signal.arm_checked(exact, || { let _ = checked_tx.send(()); })
            })
        });
        let prechecked = checked_rx.recv_timeout(Duration::from_secs(3));
        let lost = Arc::clone(&signal);
        let invalidate = std::thread::spawn(move || lost.invalidate());
        let woke_under_watch = wake_rx.recv_timeout(Duration::from_secs(3));
        // Both workers can exit even if the lock ordering regresses.
        drop(held_watch);
        invalidate.join().unwrap();
        assert!(arm.join().unwrap().is_err());
        assert_eq!(prechecked, Ok(()));
        assert_eq!(woke_under_watch, Ok(()));
        assert!(!permit.fence.live());
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert_eq!(registry.1.lock().unwrap().loss.strong_count(), 0);
    }

    #[test]
    fn two_prechecked_exact_attempts_keep_one_live_registration() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let signal = Arc::new(loss(&wakes));
        let held_watch = registry.1.lock().unwrap();
        let (checked_tx, checked_rx) = std::sync::mpsc::channel();
        let spawn = || {
            let next_registry = Arc::clone(&registry);
            let next_epoch = Arc::clone(&epoch);
            let next_permit = Arc::clone(&permit);
            let next_signal = Arc::clone(&signal);
            let checked = checked_tx.clone();
            std::thread::spawn(move || {
                next_registry.arm_exact_source_loss(&next_epoch, &next_permit, |exact| {
                    next_signal.arm_checked(exact, || { let _ = checked.send(()); })
                }).is_ok()
            })
        };
        let a = spawn();
        let b = spawn();
        let first = checked_rx.recv_timeout(Duration::from_secs(3));
        let second = checked_rx.recv_timeout(Duration::from_secs(3));
        drop(held_watch);
        let accepted = [a.join().unwrap(), b.join().unwrap()];
        assert_eq!(first, Ok(()));
        assert_eq!(second, Ok(()));
        assert_eq!(accepted.into_iter().filter(|value| *value).count(), 1);
        assert!(permit.fence.live());
        assert!(registry.require_pending(&epoch, &permit).is_ok());
        assert_eq!(wakes.load(Ordering::SeqCst), 0);
        signal.invalidate();
        assert!(!permit.fence.live());
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn redundant_exact_live_arm_is_refused_without_revoking_original() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let signal = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).unwrap();
        assert!(registry.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).is_err());
        assert!(permit.fence.live());
        assert!(registry.require_pending(&epoch, &permit).is_ok());
        assert_eq!(wakes.load(Ordering::SeqCst), 0);
        signal.invalidate();
        assert!(!permit.fence.live());
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn closed_exact_arm_retains_the_normal_refusal_revocation() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let signal = Arc::new(LeaseLoss(Mutex::new(LossState::default())));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).unwrap();
        permit.fence.close();
        assert!(registry.0.lock().unwrap().pending.is_some());
        assert!(registry.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).is_err());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn foreign_watch_cannot_delay_exact_reader_and_receipt_wake() {
        use std::io::{ErrorKind, Read};
        use std::os::fd::AsRawFd;
        use std::os::unix::net::UnixStream;

        let original = Arc::new(Registry::default());
        let foreign = Arc::new(Registry::default());
        let (permit, epoch) = staged(&original);
        let (foreign_permit, foreign_epoch) = staged(&foreign);
        let (wake_tx, wake_rx) = std::sync::mpsc::channel();
        let signal = Arc::new(LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(move || { let _ = wake_tx.send(()); })),
            ..LossState::default()
        })));
        original.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).unwrap();
        let source = source();
        let read = signal.take_native_read_end(&source, &permit.fence).unwrap();
        let mut reader = UnixStream::from(
            read.into_exact_fd(&source, &permit.fence, &Arc::downgrade(&signal)).unwrap(),
        );
        reader.set_nonblocking(true).unwrap();
        assert_eq!(reader.read(&mut [0]).unwrap_err().kind(), ErrorKind::WouldBlock);
        let receipt = signal.take_receipt_wait_end(&Arc::downgrade(&permit.fence)).unwrap();
        let mut watch = libc::pollfd { fd: receipt.fd().as_raw_fd(), events: libc::POLLIN, revents: 0 };
        // SAFETY: the poll borrows the same live receipt descriptor on both calls.
        assert_eq!(unsafe { libc::poll(&mut watch, 1, 0) }, 0);

        let foreign_watch = foreign.1.lock().unwrap();
        let (result_tx, result_rx) = std::sync::mpsc::channel();
        let duplicate_registry = Arc::clone(&foreign);
        let duplicate_signal = Arc::clone(&signal);
        let duplicate_permit = Arc::clone(&foreign_permit);
        let duplicate = std::thread::spawn(move || {
            let refused = duplicate_registry.arm_exact_source_loss(
                &foreign_epoch, &duplicate_permit, |exact| duplicate_signal.arm(exact),
            ).is_err();
            let _ = result_tx.send(refused);
        });
        let declined = result_rx.recv_timeout(Duration::from_secs(3));
        let original_was_live = permit.fence.live();
        let lost = Arc::clone(&signal);
        let invalidate = std::thread::spawn(move || lost.invalidate());
        let woke = wake_rx.recv_timeout(Duration::from_secs(3));
        let eof = reader.read(&mut [0]);
        // SAFETY: receipt still owns the descriptor and the poll does not read it.
        let receipt_woke = unsafe { libc::poll(&mut watch, 1, 0) };
        // Even the regression path must not leave either test thread blocked.
        drop(foreign_watch);
        duplicate.join().unwrap();
        invalidate.join().unwrap();

        assert_eq!(declined, Ok(true));
        assert!(original_was_live);
        assert!(!foreign_permit.fence.live());
        assert!(!permit.fence.live());
        assert_eq!(woke, Ok(()));
        assert_eq!(eof.unwrap(), 0);
        assert_eq!(receipt_woke, 1);
        assert_ne!(watch.revents & (libc::POLLIN | libc::POLLHUP), 0);
    }

    #[test]
    fn supervisor_wakes_with_registry_held_after_exact_queue_purge() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let (port, mailbox) = bridge::pair_fenced(epoch.clone(), Arc::clone(&permit.fence));
        permit.fence.track(&port).unwrap();
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().expect("fixture demand");
        let (sent, seen) = std::sync::mpsc::channel();
        let wakes = Arc::new(AtomicUsize::new(0));
        let wake_count = Arc::clone(&wakes);
        let wake_port = Arc::clone(&port);
        let loss = Arc::new(LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(move || {
                wake_count.fetch_add(1, Ordering::SeqCst);
                let _ = sent.send((wake_port.closed_and_empty(),
                    mailbox.complete(&ticket, &Ok(None))));
            })),
            ..LossState::default()
        })));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).unwrap();
        let mut registry_lock = registry.0.lock().unwrap();
        let old_signal = Arc::clone(&loss);
        let retire = std::thread::spawn(move || old_signal.invalidate());
        // Hold the exact Registry mutex, never poll the renderer, and observe
        // the actual wake callback's view of the closed/purged native mailbox.
        let wake_while_locked = seen.recv_timeout(Duration::from_secs(3));
        let was_pending = registry_lock.pending.as_ref()
            .is_some_and(|claim| Arc::ptr_eq(claim, &permit));
        // Simulate a replacement in this same document while the delayed old
        // Registry operation waits. Unlock and join even on failure.
        let replacement = Arc::new(PermitId::default());
        registry_lock.pending = Some(Arc::clone(&replacement));
        drop(registry_lock);
        retire.join().unwrap();
        assert_eq!(wake_while_locked.unwrap(), (true, Offer::Stale));
        assert!(was_pending); // notification did not require Registry retirement
        assert!(!permit.fence.live());
        loss.invalidate(); // delayed duplicate for the old lease
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
        assert!(replacement.fence.live());
        assert!(registry.0.lock().unwrap().pending.as_ref()
            .is_some_and(|claim| Arc::ptr_eq(claim, &replacement)));
    }

    #[test]
    fn failing_supervisor_wake_does_not_keep_registry_slot() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let loss = Arc::new(LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(|| panic!("synthetic wake failure"))),
            ..LossState::default()
        })));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).unwrap();
        loss.invalidate();
        assert!(!permit.fence.live());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn concrete_broker_owns_mailbox_and_replies_only_to_original_source() {
        let original = source();
        let fence = Arc::new(LeaseFence::default());
        let epoch = Arc::new(DocumentEpoch::default());
        let mut broker = NativeBroker { original: Arc::clone(&original), mailbox: None };
        let wrong = BrokerChallenge { nonce: Arc::new(AttachNonce), original: source() };
        assert!(stage_attached_port(&epoch, &fence, |mailbox| broker.attach(mailbox, wrong)).is_err());
        assert!(broker.mailbox.is_none());

        let fence = Arc::new(LeaseFence::default());
        let accepted = BrokerChallenge { nonce: Arc::new(AttachNonce), original };
        let offered = BrokerChallenge {
            nonce: Arc::clone(&accepted.nonce), original: Arc::clone(&accepted.original),
        };
        let (port, reply) = stage_attached_port(&epoch, &fence, |mailbox| broker.attach(mailbox, offered)).unwrap();
        assert!(accepted.accepts(&reply));
        assert!(port.0.as_ref().unwrap().is_live());
        assert!(broker.mailbox.is_some());
    }

    #[test]
    fn loss_after_attach_discards_claimed_reply_without_consumer_poll() {
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let loss = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).unwrap();
        let (port, mailbox) = bridge::pair_fenced(epoch, Arc::clone(&permit.fence));
        permit.fence.track(&port).unwrap();
        assert!(permit.fence.ready());
        assert!(permit.fence.publish_once());
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().expect("fixture demand");
        loss.invalidate();
        assert_eq!(mailbox.complete(&ticket, &Ok(None)), Offer::Stale);
        assert!(!port.is_live());
        assert_eq!(wakes.load(Ordering::SeqCst), 1);

        let (next, _) = staged(&registry);
        loss.invalidate(); // old callback, potentially same model and URL
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
        assert!(next.fence.live());
        assert!(registry.0.lock().unwrap().pending.as_ref().is_some_and(|p| Arc::ptr_eq(p, &next)));
    }

    #[test]
    fn publication_alone_never_admits_display_and_retirement_is_final() {
        let fence = LeaseFence::default();
        assert!(!fence.confirm_display() && !fence.display_ready());
        assert!(fence.ready());
        assert!(!fence.confirm_display() && !fence.display_ready());
        assert!(fence.publish_once() && fence.published());
        assert!(!fence.display_ready());
        assert!(fence.confirm_display());
        assert!(fence.published() && fence.display_ready());
        assert!(!fence.confirm_display() && !fence.publish_once());
        fence.close();
        assert!(!fence.display_ready() && !fence.published());

        let lost = LeaseFence::default();
        assert!(lost.ready() && lost.publish_once());
        lost.close();
        assert!(!lost.confirm_display() && !lost.display_ready());
    }

    #[test]
    fn missing_or_expired_ready_wait_is_not_an_approval() {
        let now = Instant::now();
        assert!(!waiting_for_ready(None, now));
        assert!(!waiting_for_ready(Some(now), now));
        assert!(waiting_for_ready(now.checked_add(BOUND_TTL), now));
    }

    #[test]
    fn ready_crossing_bound_cutoff_is_sealed_before_admission() {
        let fence = LeaseFence::default();
        let other = LeaseFence::default();
        assert!(fence.ready() && fence.publish_once());
        assert!(other.ready() && other.publish_once());
        let before = Instant::now();
        let cutoff = before.checked_add(Duration::from_nanos(1)).unwrap();
        let mut bound_wait = Some(cutoff);
        let mut samples = 0;
        assert!(!confirm_display_in_bound_window(&fence, &mut bound_wait, || {
            samples += 1;
            if samples == 1 {
                assert!(!fence.display_ready());
                before
            } else {
                assert!(fence.display_ready());
                cutoff
            }
        }));
        assert_eq!(samples, 2);
        assert_eq!(bound_wait, Some(cutoff));
        assert!(!fence.live() && !fence.display_ready());
        assert!(other.published() && !other.display_ready());
    }

    #[test]
    fn ready_with_both_samples_before_original_cutoff_clears_bound_wait() {
        let fence = LeaseFence::default();
        assert!(fence.ready() && fence.publish_once());
        let before = Instant::now();
        let mut bound_wait = before.checked_add(Duration::from_nanos(1));
        assert!(confirm_display_in_bound_window(&fence, &mut bound_wait, || before));
        assert_eq!(bound_wait, None);
        assert!(fence.display_ready());
    }

    #[test]
    fn ready_snapshot_must_match_exact_post_attach_challenge_and_load() {
        let model = format!("df-{}", "ab".repeat(32));
        let digest_mismatch = format!("df-{}", "ba".repeat(32));
        let original = source();
        let old = ReadyChallenge::after_attach(Arc::clone(&original));
        let current = ReadyChallenge::after_attach(original);
        assert!(current.matches(&observed(&current, &model), &model));
        assert!(!current.matches(&observed(&old, &model), &model));
        assert!(!current.matches(&observed(&current, &digest_mismatch), &model));
        let mut wrong = observed(&current, &model);
        wrong.original = source();
        assert!(!current.matches(&wrong, &model));
    }

    #[test]
    fn document_loss_closes_reader_and_wakes_before_registry_unlock() {
        use std::io::{ErrorKind, Read};
        use std::os::unix::net::UnixStream;
        let registry = Arc::new(Registry::default());
        let (permit, epoch) = staged(&registry);
        let (sent, seen) = std::sync::mpsc::channel();
        let signal = Arc::new(LeaseLoss(Mutex::new(LossState {
            wake: Some(Box::new(move || { let _ = sent.send(()); })),
            ..LossState::default()
        })));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| signal.arm(exact)).unwrap();
        let source = source();
        let reader = signal.take_native_read_end(&source, &permit.fence).unwrap();
        let mut reader = UnixStream::from(reader.into_exact_fd(
            &source, &permit.fence, &Arc::downgrade(&signal),
        ).unwrap());
        reader.set_nonblocking(true).unwrap();
        assert_eq!(reader.read(&mut [0]).unwrap_err().kind(), ErrorKind::WouldBlock);
        let other = Arc::new(LeaseFence::default());
        assert!(signal.take_receipt_wait_end(&Arc::downgrade(&other)).is_err());
        let receipt = signal.take_receipt_wait_end(&Arc::downgrade(&permit.fence)).unwrap();
        assert!(signal.take_receipt_wait_end(&Arc::downgrade(&permit.fence)).is_err());
        use std::os::fd::AsRawFd;
        let mut watch = libc::pollfd { fd: receipt.fd().as_raw_fd(), events: libc::POLLIN, revents: 0 };
        // SAFETY: the descriptor remains owned by receipt across both polls.
        assert_eq!(unsafe { libc::poll(&mut watch, 1, 0) }, 0);
        let (port, mailbox) = bridge::pair_fenced(Arc::clone(&epoch), Arc::clone(&permit.fence));
        permit.fence.track(&port).unwrap();
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().unwrap();

        let locked = registry.0.lock().unwrap();
        let event = Arc::clone(&registry);
        let retire = std::thread::spawn(move || event.invalidate_document());
        let woke = seen.recv_timeout(Duration::from_secs(3));
        // SAFETY: same borrowed descriptor is still owned by receipt.
        let receipt_woke = unsafe { libc::poll(&mut watch, 1, 0) };
        let eof = reader.read(&mut [0]);
        let sealed = !epoch.live() && !permit.fence.live() && port.closed_and_empty();
        let pending = locked.pending.is_some();
        drop(locked);
        retire.join().unwrap();
        assert_eq!(woke, Ok(()));
        assert_eq!(receipt_woke, 1);
        assert_ne!(watch.revents & (libc::POLLIN | libc::POLLHUP), 0);
        assert_eq!(eof.unwrap(), 0);
        assert!(sealed && pending);
        assert_eq!(mailbox.complete(&ticket, &Ok(None)), Offer::Stale);
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn document_loss_is_weak_exact_and_independent_of_a_late_source_callback() {
        let registry = Arc::new(Registry::default());
        let (a, ea) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let first = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&ea, &a, |exact| first.arm(exact)).unwrap();
        registry.invalidate_document();
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
        assert!(!ea.live() && !a.fence.live());

        let (b, eb) = staged(&registry);
        let next = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&eb, &b, |exact| next.arm(exact)).unwrap();
        first.invalidate();
        assert!(!Arc::ptr_eq(&ea, &eb) && eb.live() && b.fence.live());
        assert_eq!(wakes.load(Ordering::SeqCst), 1);
        drop(next); // Registry must not keep a disconnected source alive.
        assert_eq!(wakes.load(Ordering::SeqCst), 2);
        assert!(!b.fence.live() && eb.live());
    }

    #[test]
    fn retired_source_does_not_block_a_fresh_lease_in_same_document() {
        let registry = Arc::new(Registry::default());
        let (a, ea) = staged(&registry);
        let wakes = Arc::new(AtomicUsize::new(0));
        let old = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&ea, &a, |exact| old.arm(exact)).unwrap();
        old.invalidate();
        let (b, eb) = staged(&registry);
        assert!(Arc::ptr_eq(&ea, &eb) && eb.live());
        let new = Arc::new(loss(&wakes));
        registry.arm_exact_source_loss(&eb, &b, |exact| new.arm(exact)).unwrap();
        old.invalidate();
        assert!(b.fence.live());
        registry.invalidate_document();
        assert_eq!(wakes.load(Ordering::SeqCst), 2);
        assert!(!b.fence.live());
    }
}
