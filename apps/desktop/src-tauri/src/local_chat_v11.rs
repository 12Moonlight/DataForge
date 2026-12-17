//! Desktop 1.1 control plane, independent of v1 IPC. Nothing enabled by default.
//! The trusted native owner must install the already-bound display port.
//! A command caller cannot install a port, supply a window label, run a worker,
//! publish bytes, or declare a commit. All recipient messages use one Channel.

use serde::Serialize;
use std::num::NonZeroU64;
use std::sync::{atomic::{AtomicU8, Ordering}, Arc, Mutex, Weak};
use std::time::{Duration, Instant};
use tauri::{ipc::Channel, Manager, Resource, ResourceId, RunEvent, State, Url, Webview, WindowEvent};
use uuid::Uuid;

#[path = "local_chat_v11_bridge.rs"]
mod bridge;
#[path = "local_chat_v11_preload.rs"]
mod preload;
#[path = "local_chat_v11_registrar.rs"]
pub(crate) mod registrar;
pub(crate) use bridge::{Offer, OwnerMailbox, PullTicket};
use bridge::{DocumentEpoch, MailboxPort};

const UNAVAILABLE: &str = "local_chat_v11_unavailable";
const MAX_SAFE: u64 = (1_u64 << 53) - 1;
const MAX_DELTA: usize = 65_536;
// Native time starts at attach, not at the JS call site. No wire clock/time field.
const BOUND_TTL: Duration = Duration::from_secs(4);

type Reply<T> = Result<T, &'static str>;

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum UiState {
    Receiving,
    WireEnded,
    WireCut,
    Unconfirmed,
    Interrupted,
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Kind {
    Delta,
    Stop,
    Length,
    End,
    Error,
}

#[derive(Clone, PartialEq, Eq, Serialize)]
pub(crate) struct View {
    pub(crate) receipt: Option<u64>,
    pub(crate) kind: Option<Kind>,
    pub(crate) last_delta: String,
}

#[derive(Clone, PartialEq, Eq, Serialize)]
pub(crate) struct Snapshot {
    pub(crate) view: View,
    pub(crate) ui_state: UiState,
}

/// Trusted, bounded, nonblocking port, captured for this single native
/// window/session/attempt. It may return only the typed immutable image from
/// that receiver's atomic read_committed, never raw bytes or a worker ACK.
/// Separate owner-loop transport is responsible for admission, lease and EOF.
/// None means there is no update ready; Err(()), a native failure, is terminal.
pub(crate) trait DisplayPort: Send + Sync + 'static {
    fn read_committed(&self) -> Result<Option<Snapshot>, ()>;
}

#[derive(Clone, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", rename_all_fields = "camelCase")]
pub(crate) enum Notice {
    Bound { binding_id: String, turn_id: String, model: String },
    Snapshot {
        binding_id: String,
        turn_id: String,
        view: View,
        #[serde(rename = "ui_state")]
        ui_state: UiState,
    },
    Revoked { binding_id: String, turn_id: String },
}

// There is no Webview comparison by label. This object lives inside the
// exact Webview's distinct Tauri ResourceTable for its incarnation.
struct Incarnation;
impl Resource for Incarnation {}

struct Grant {
    rid: ResourceId,
    marker: Arc<Incarnation>,
    document: Url,
    binding_id: String,
    turn_id: String,
    model: String,
    epoch: Arc<DocumentEpoch>,
    claim: Arc<PermitId>,
    port: Arc<MailboxPort>,
}

struct Active {
    scope: Arc<Grant>,
    webview: Webview,
    ordered: Option<Channel<Notice>>,
    in_read: bool,
    last: Option<Snapshot>,
    seen_nonblank: bool,
}

/// Only the native owner may retain this exact handle to revoke on loss,
/// generation change, session replacement, or unload.
pub(crate) struct Registration(Arc<Grant>);

#[derive(Default)]
struct PermitId {
    fence: Arc<LeaseFence>,
}

// One native linearization point for source loss and publication. A separate
// checked Python Bool or a queued loss notification does not cross this seam.
const FENCE_NEW: u8 = 0;
const FENCE_READY: u8 = 1;
const FENCE_PUBLISHED: u8 = 2;
const FENCE_CLOSED: u8 = 3;
const FENCE_DISPLAY_READY: u8 = 4;

#[derive(Default)]
pub(crate) struct LeaseFence {
    state: AtomicU8,
    port: Mutex<Option<Weak<MailboxPort>>>,
}

impl LeaseFence {
    pub(crate) fn live(&self) -> bool {
        self.state.load(Ordering::SeqCst) != FENCE_CLOSED
    }

    fn published(&self) -> bool {
        matches!(self.state.load(Ordering::SeqCst), FENCE_PUBLISHED | FENCE_DISPLAY_READY)
    }

    // Native publication precedes the post-attach Ready challenge. Neither a
    // published port nor a matching Webview alone may start the UI handshake.
    fn display_ready(&self) -> bool {
        self.state.load(Ordering::SeqCst) == FENCE_DISPLAY_READY
    }

    fn confirm_display(&self) -> bool {
        self.state.compare_exchange(
            FENCE_PUBLISHED, FENCE_DISPLAY_READY, Ordering::SeqCst, Ordering::SeqCst,
        ).is_ok()
    }

    fn track(&self, port: &Arc<MailboxPort>) -> Reply<()> {
        let mut slot = self.port.lock().map_err(|_| UNAVAILABLE)?;
        if !self.live() || slot.is_some() {
            return Err(UNAVAILABLE);
        }
        *slot = Some(Arc::downgrade(port));
        Ok(())
    }

    fn ready(&self) -> bool {
        self.state.compare_exchange(FENCE_NEW, FENCE_READY, Ordering::SeqCst, Ordering::SeqCst).is_ok()
    }

    fn publish_before(&self, proof_by: Instant) -> bool {
        Instant::now() < proof_by && self.publish_once()
    }

    fn publish_once(&self) -> bool {
        self.state.compare_exchange(FENCE_READY, FENCE_PUBLISHED, Ordering::SeqCst, Ordering::SeqCst).is_ok()
    }

    fn close(&self) {
        // Publish closure before deferred Registry/Python notifications.
        self.state.store(FENCE_CLOSED, Ordering::SeqCst);
        let mut tracked = self.port.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(port) = tracked.take().and_then(|weak| weak.upgrade()) {
            port.close_and_release(); // bounded queue only; never reenters the tracked slot
        }
        // Concurrent close must not observe an empty slot mid-purge and wake
        // the supervisor before the mailbox is released.
        drop(tracked);
    }
}

// In-memory source identities only. A future authenticated caller reserves
// this scope before activation; load_receipt names its reserved slot, not an
// observed worker or model. A separate measured witness is required later.
// IPC labels, booleans, health probes and deserialized data cannot issue it.
struct RegistrarIdentity;
struct LoopIdentity;
struct ChannelIdentity;
struct BindingIdentity;
struct LoadReceiptIdentity;

struct ExactNativeSource {
    registrar: Arc<RegistrarIdentity>,
    owner_loop: Arc<LoopIdentity>,
    channel: Arc<ChannelIdentity>,
    binding: Arc<BindingIdentity>,
    load_receipt: Arc<LoadReceiptIdentity>,
    generation: NonZeroU64,
}

impl ExactNativeSource {
    fn same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.registrar, &other.registrar)
            && Arc::ptr_eq(&self.owner_loop, &other.owner_loop)
            && Arc::ptr_eq(&self.channel, &other.channel)
            && Arc::ptr_eq(&self.binding, &other.binding)
            && Arc::ptr_eq(&self.load_receipt, &other.load_receipt)
            && self.generation == other.generation
    }
}

pub(crate) struct AuthenticatedNativeSource(Arc<ExactNativeSource>);

pub(crate) struct VerifiedOwnerProof {
    original: Arc<ExactNativeSource>,
    fence: Arc<LeaseFence>,
    model_id: String,
    measured: preload::BoundLoadReceipt,
}

fn owner_scope_matches(
    original: &Arc<ExactNativeSource>, original_fence: &Arc<LeaseFence>,
    expected: &Arc<ExactNativeSource>, fence: &Arc<LeaseFence>, model_id: &str,
) -> bool {
    Arc::ptr_eq(original, expected) && original.same(expected)
        && Arc::ptr_eq(original_fence, fence) && fence.live() && valid_model(model_id)
}

impl VerifiedOwnerProof {
    fn matches(&self, expected: &Arc<ExactNativeSource>, fence: &Arc<LeaseFence>) -> bool {
        owner_scope_matches(&self.original, &self.fence, expected, fence, &self.model_id)
            && self.measured.still_exact(expected, fence)
    }
}

struct AttachNonce;

pub(crate) struct BrokerChallenge {
    nonce: Arc<AttachNonce>,
    original: Arc<ExactNativeSource>,
}

pub(crate) struct BrokerAttached {
    nonce: Arc<AttachNonce>,
    original: Arc<ExactNativeSource>,
}

impl BrokerChallenge {
    fn accepts(&self, reply: &BrokerAttached) -> bool {
        Arc::ptr_eq(&self.nonce, &reply.nonce)
            && Arc::ptr_eq(&self.original, &reply.original)
            && self.original.same(&reply.original)
    }
}

/// Captured before the asynchronous native-owner proof. It must never be
/// recreated from that proof's returned URL/window/attempt labels.
struct DocumentPermit {
    epoch: Arc<DocumentEpoch>,
    claim: Arc<PermitId>,
    webview: Webview,
    document: Url,
}

impl DocumentPermit {
    /// Keep with the trusted native loss observer before starting its proof.
    /// This can only revoke, including after this permit is consumed.
    fn owner_revoker(&self) -> OwnerRevoker {
        OwnerRevoker::new(&self.epoch, &self.claim)
    }
}

/// Neither strong ownership nor a serialized/renderer capability.
struct OwnerRevoker {
    epoch: Weak<DocumentEpoch>,
    claim: Weak<PermitId>,
}

impl OwnerRevoker {
    fn new(epoch: &Arc<DocumentEpoch>, claim: &Arc<PermitId>) -> Self {
        Self { epoch: Arc::downgrade(epoch), claim: Arc::downgrade(claim) }
    }

    fn matches(&self, epoch: &Arc<DocumentEpoch>, claim: &Arc<PermitId>) -> bool {
        epoch.live() && self.epoch.ptr_eq(&Arc::downgrade(epoch))
            && self.claim.ptr_eq(&Arc::downgrade(claim))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RevokeNotice {
    NotAttached,
    Queued,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum OwnerRevocation {
    Unavailable,
    Stale,
    PendingRetired,
    RegistrationRetired(RevokeNotice),
}

#[derive(Default)]
pub(crate) enum Adoption {
    #[default]
    LegacyOff,
    // Set only by a trusted native caller on explicit per-review opt-in.
    // This selects the expected pilot profile, not proof of the actual load.
    ExplicitLinuxX86Cpu,
}

fn review_enabled(adoption: Adoption) -> bool {
    cfg!(all(target_os = "linux", target_arch = "x86_64"))
        && matches!(adoption, Adoption::ExplicitLinuxX86Cpu)
}

/// The authenticated native source retains this drop-revoker across its proof
/// and transport lifetime. A loss callback can drop it even before attach.
/// It cannot keep the registry, document or claim alive.
pub(crate) struct ExactOwnerLoss {
    registry: Weak<Registry>,
    right: OwnerRevoker,
    fence: Weak<LeaseFence>,
}

impl ExactOwnerLoss {
    /// No Registry/Tauri lookup: seal the fence and release the exact bounded
    /// mailbox. A supervisor can now wake without waiting for presentation.
    fn close_delivery(&self) {
        if let Some(fence) = self.fence.upgrade() {
            fence.close();
        }
    }
}

impl Drop for ExactOwnerLoss {
    fn drop(&mut self) {
        // Preserve fail-closed behavior for a discarded or refused observer.
        // A registrar that already closed delivery before its wake is safe to
        // repeat this exact bounded closure before retiring the Registry slot.
        self.close_delivery();
        if let Some(registry) = self.registry.upgrade() {
            let _ = registry.revoke_owner(&self.right);
        }
    }
}

/// Native-only, single-use authorization for publication, NOT Owner proof.
/// No startup producer constructs this on the review base.
pub(crate) struct PendingLinuxCpuReview {
    registry: Arc<Registry>,
    permit: Option<DocumentPermit>,
    abort: Option<OwnerRevoker>,
    loader_loss: Option<Weak<registrar::LeaseLoss>>,
    original: Arc<ExactNativeSource>,
    fence: Arc<LeaseFence>,
}

impl PendingLinuxCpuReview {
    /// Used only by the trusted producer to correlate its local proof. This
    /// is not an authorization bit or a token to pass to the renderer.
    pub(crate) fn fence(&self) -> &Arc<LeaseFence> {
        &self.fence
    }

    /// Transfer a cold mailbox to the exact already-authenticated broker; no
    /// external waits, worker calls, renderer/HTTP/alias admission or bool ACK.
    fn publish(
        mut self,
        proof: VerifiedOwnerProof,
        proof_by: Instant,
        attach: impl FnOnce(OwnerMailbox, BrokerChallenge) -> Result<BrokerAttached, ()>,
    ) -> Reply<Registration> {
        if !proof.matches(&self.original, &self.fence) {
            return Err(UNAVAILABLE);
        }
        let permit = self.permit.take().ok_or(UNAVAILABLE)?;
        let registration = self.registry.publish_attached(permit, proof, proof_by, attach)?;
        self.abort = None;
        Ok(registration)
    }
}

impl Drop for PendingLinuxCpuReview {
    fn drop(&mut self) {
        if let Some(right) = self.abort.take() {
            if let Some(loss) = self.loader_loss.take().and_then(|source| source.upgrade()) {
                // The read endpoint sees EOF before Registry/Tauri rollback.
                loss.invalidate();
            }
            self.fence.close();
            let _ = self.registry.revoke_owner(&right);
        }
    }
}

/// Closes the read port if publication fails, even when a rejected broker
/// retained the owner endpoint or its callback unwinds.
struct StagedPort(Option<Arc<MailboxPort>>);

impl Drop for StagedPort {
    fn drop(&mut self) {
        if let Some(port) = &self.0 {
            port.close();
        }
    }
}

fn stage_attached_port<T>(
    epoch: &Arc<DocumentEpoch>,
    fence: &Arc<LeaseFence>,
    attach: impl FnOnce(OwnerMailbox) -> Result<T, ()>,
) -> Reply<(StagedPort, T)> {
    let (port, owner) = bridge::pair_fenced(Arc::clone(epoch), Arc::clone(fence));
    let staged = StagedPort(Some(Arc::clone(&port)));
    fence.track(&port)?;
    let attached = attach(owner).map_err(|()| UNAVAILABLE)?;
    if !port.is_live() {
        return Err(UNAVAILABLE);
    }
    Ok((staged, attached))
}

#[derive(Default)]
struct Core {
    epoch: Arc<DocumentEpoch>,
    pending: Option<Arc<PermitId>>,
    active: Option<Active>,
    bound_wait: Option<Instant>,
    expiry_running: bool,
}

impl Core {
    fn may_promote(&self, epoch: &Arc<DocumentEpoch>, claim: &Arc<PermitId>) -> bool {
        epoch.live() && claim.fence.live() && self.active.is_none() && Arc::ptr_eq(&self.epoch, epoch)
            && self.pending.as_ref().is_some_and(|pending| Arc::ptr_eq(pending, claim))
    }

    fn take_active(&mut self) -> Option<Active> {
        // This deadline belongs to only the previous exact active scope.
        self.bound_wait = None;
        self.active.take()
    }
}

fn bound_expired(wait: Option<Instant>, now: Instant) -> bool {
    wait.is_some_and(|deadline| now >= deadline)
}

// Separate from presentation: lifecycle loss must reach the exact reader
// even while Core is held in a Registry/Tauri operation. Never call out or
// take Core/LeaseLoss while holding this watch. No strong source retention.
struct DocumentWatch {
    epoch: Arc<DocumentEpoch>,
    loss: Weak<registrar::LeaseLoss>,
}

pub(crate) struct Registry(Mutex<Core>, Mutex<DocumentWatch>);

impl Default for Registry {
    fn default() -> Self {
        let core = Core::default();
        let watch = DocumentWatch { epoch: Arc::clone(&core.epoch), loss: Weak::new() };
        Self(Mutex::new(core), Mutex::new(watch))
    }
}

impl Registry {
    /// Only a trusted native lifecycle hook may call this. It must supply
    /// the exact current document, not choose it by a renderer-supplied label.
    /// Install the exact native source-loss observer before async verification.
    pub(crate) fn begin_linux_cpu_review(
        self: &Arc<Self>,
        adoption: Adoption,
        source: Option<&AuthenticatedNativeSource>,
        webview: &Webview,
        document: Url,
        arm_loss: impl FnOnce(ExactOwnerLoss) -> Result<(), ()>,
    ) -> Reply<PendingLinuxCpuReview> {
        if !review_enabled(adoption) || !local_document(&document) {
            return Err(UNAVAILABLE);
        }
        let original = Arc::clone(&source.ok_or(UNAVAILABLE)?.0);
        let permit = self.capture_document(webview, document)?;
        // Create rollback before calling out; missing/lost producer remains closed.
        let pending = PendingLinuxCpuReview {
            registry: Arc::clone(self),
            abort: Some(permit.owner_revoker()),
            loader_loss: None,
            fence: Arc::clone(&permit.claim.fence),
            original,
            permit: Some(permit),
        };
        let captured = pending.permit.as_ref().ok_or(UNAVAILABLE)?;
        self.arm_exact_source_loss(&captured.epoch, &captured.claim, arm_loss)?;
        Ok(pending)
    }

    fn arm_exact_source_loss(
        self: &Arc<Self>,
        epoch: &Arc<DocumentEpoch>,
        claim: &Arc<PermitId>,
        arm_loss: impl FnOnce(ExactOwnerLoss) -> Result<(), ()>,
    ) -> Reply<()> {
        // No Registry mutex is held: an already-lost source can revoke inline.
        arm_loss(ExactOwnerLoss {
            registry: Arc::downgrade(self),
            right: OwnerRevoker::new(epoch, claim),
            fence: Arc::downgrade(&claim.fence),
        }).map_err(|()| UNAVAILABLE)?;
        self.require_pending(epoch, claim)
    }

    fn require_pending(&self, epoch: &Arc<DocumentEpoch>, claim: &Arc<PermitId>) -> Reply<()> {
        let core = self.0.lock().map_err(|_| UNAVAILABLE)?;
        if !core.may_promote(epoch, claim) {
            return Err(UNAVAILABLE);
        }
        Ok(())
    }

    fn capture_document(&self, webview: &Webview, document: Url) -> Reply<DocumentPermit> {
        // A wait on Core must not silently move a capture to a new document.
        let observed = Arc::clone(&self.1.lock().map_err(|_| UNAVAILABLE)?.epoch);
        let (epoch, claim) = {
            let mut core = self.0.lock().map_err(|_| UNAVAILABLE)?;
            if bound_expired(core.bound_wait, Instant::now()) {
                fail_slot(core);
                core = self.0.lock().map_err(|_| UNAVAILABLE)?;
            }
            if !observed.live() || !Arc::ptr_eq(&observed, &core.epoch)
                || core.active.is_some() || core.pending.is_some()
            {
                return Err(UNAVAILABLE);
            }
            let claim = Arc::new(PermitId::default());
            core.pending = Some(Arc::clone(&claim));
            (Arc::clone(&core.epoch), claim)
        };
        if webview.url().ok().as_ref() != Some(&document) {
            let _ = self.revoke_owner(&OwnerRevoker::new(&epoch, &claim));
            return Err(UNAVAILABLE);
        }
        Ok(DocumentPermit { epoch, claim, webview: webview.clone(), document })
    }

    fn publish_attached(
        &self,
        permit: DocumentPermit,
        proof: VerifiedOwnerProof,
        proof_by: Instant,
        attach: impl FnOnce(OwnerMailbox, BrokerChallenge) -> Result<BrokerAttached, ()>,
    ) -> Reply<Registration> {
        if permit.webview.url().ok().as_ref() != Some(&permit.document) {
            return Err(UNAVAILABLE);
        }
        self.require_pending(&permit.epoch, &permit.claim)?;
        // The owner receives its unique endpoint while no grant is visible.
        // Neither callback execution nor Tauri resource access happens under
        // the Registry mutex. A synchronous exact loss can retire the permit.
        let expected = BrokerChallenge {
            nonce: Arc::new(AttachNonce),
            original: Arc::clone(&proof.original),
        };
        let offered = BrokerChallenge {
            nonce: Arc::clone(&expected.nonce),
            original: Arc::clone(&expected.original),
        };
        let (mut staged, attached) = stage_attached_port(&permit.epoch, &permit.claim.fence,
            |mailbox| attach(mailbox, offered))?;
        if !expected.accepts(&attached)
            || permit.webview.url().ok().as_ref() != Some(&permit.document)
            || !permit.claim.fence.ready()
        {
            return Err(UNAVAILABLE);
        }
        let port = Arc::clone(staged.0.as_ref().ok_or(UNAVAILABLE)?);
        let marker = Arc::new(Incarnation);
        let rid = permit.webview.resources_table().add_arc(Arc::clone(&marker));
        let scope = Arc::new(Grant {
            rid, marker, document: permit.document, model: proof.model_id,
            binding_id: Uuid::new_v4().simple().to_string(),
            turn_id: Uuid::new_v4().simple().to_string(),
            epoch: Arc::clone(&permit.epoch), claim: Arc::clone(&permit.claim), port,
        });
        let Ok(mut core) = self.0.lock() else {
            drop_marker(&permit.webview, &scope);
            return Err(UNAVAILABLE);
        };
        // Exact loss and attach use this mutex, too. No proof or transport
        // operation can happen between the final checks and publication.
        if !core.may_promote(&permit.epoch, &permit.claim) || !scope.port.is_live()
            || !scope.claim.fence.publish_before(proof_by)
        {
            drop(core);
            drop_marker(&permit.webview, &scope);
            return Err(UNAVAILABLE);
        }
        core.pending = None;
        core.active = Some(Active {
            scope: Arc::clone(&scope), webview: permit.webview, ordered: None,
            in_read: false, last: None, seen_nonblank: false,
        });
        // The published Registry now owns closing the port.
        drop(staged.0.take());
        Ok(Registration(scope))
    }

    /// Future authenticated native receiver's last check before typed
    /// presentation. A queued Bound/Snapshot is not retractable or an ACK.
    /// This is never a renderer command and does not (re)create a grant.
    pub(crate) fn accepts_delivery(&self, webview: &Webview, registration: &Registration) -> bool {
        let scope = &registration.0;
        if !caller_is(webview, scope) {
            return false;
        }
        let Ok(core) = self.0.lock() else { return false; };
        !bound_expired(core.bound_wait, Instant::now())
            && core.active.as_ref().is_some_and(|slot| Arc::ptr_eq(&slot.scope, scope)
                && scope.claim.fence.display_ready() && scope.port.is_live() && slot.ordered.is_some())
    }

    pub(crate) fn revoke(&self, registration: &Registration) -> bool {
        self.retire(&registration.0)
    }

    /// Trusted exact native source loss, not a JS command or worker cancel.
    /// The same lock orders revocation with pending -> active promotion.
    fn revoke_owner(&self, right: &OwnerRevoker) -> OwnerRevocation {
        let Ok(mut core) = self.0.lock() else { return OwnerRevocation::Unavailable; };
        if core.pending.as_ref().is_some_and(|claim| right.matches(&core.epoch, claim)) {
            if let Some(claim) = core.pending.take() {
                claim.fence.close();
            }
            return OwnerRevocation::PendingRetired;
        }
        if !core.active.as_ref().is_some_and(|slot| right.matches(&slot.scope.epoch, &slot.scope.claim)) {
            return OwnerRevocation::Stale;
        }
        retire_active(core).map_or(OwnerRevocation::Stale, OwnerRevocation::RegistrationRetired)
    }

    fn scope(&self) -> Reply<Arc<Grant>> {
        let guard = self.0.lock().map_err(|_| UNAVAILABLE)?;
        if bound_expired(guard.bound_wait, Instant::now()) {
            fail_slot(guard);
            return Err(UNAVAILABLE);
        }
        let scope = Arc::clone(&current(&guard.active)?.scope);
        if !scope.claim.fence.published() {
            fail_slot(guard);
            return Err(UNAVAILABLE);
        }
        // A premature attach must neither replace the native Ready timeout
        // with a fresh display deadline nor retire a still-pending handshake.
        if !scope.claim.fence.display_ready() {
            return Err(UNAVAILABLE);
        }
        Ok(scope)
    }

    fn arm_bound_expiry(self: &Arc<Self>, core: &mut Core) -> Reply<()> {
        if core.expiry_running {
            return Ok(());
        }
        // At most one waiter per Registry across close/reload/reopen. If the
        // scope changes, the waiter reads the new deadline, not the old IDs.
        core.expiry_running = true;
        let registry = Arc::downgrade(self);
        if std::thread::Builder::new().name("df-display-bound-expiry".into())
            .spawn(move || Self::bound_expiry_loop(registry)).is_err()
        {
            core.expiry_running = false;
            return Err(UNAVAILABLE);
        }
        Ok(())
    }

    fn bound_expiry_loop(registry: Weak<Self>) {
        loop {
            let Some(owner) = registry.upgrade() else { return; };
            let Ok(mut core) = owner.0.lock() else { return; };
            let now = Instant::now();
            let Some(deadline) = core.bound_wait else {
                core.expiry_running = false;
                return;
            };
            if bound_expired(Some(deadline), now) {
                core.expiry_running = false;
                // Same serialization as detach/read; drop_marker runs unlocked.
                fail_slot(core);
                return;
            }
            drop(core);
            drop(owner); // The sleeper does not keep the application/registry alive.
            std::thread::sleep(deadline.saturating_duration_since(now));
        }
    }

    fn retire(&self, expected: &Arc<Grant>) -> bool {
        let Ok(guard) = self.0.lock() else { return false; };
        let Some(slot) = guard.active.as_ref() else { return false; };
        if !Arc::ptr_eq(expected, &slot.scope) {
            return false;
        }
        retire_active(guard).is_some_and(|notice| notice != RevokeNotice::Failed)
    }

    fn invalidate_document(&self) {
        // The first event owns rotation. Even a same-URL reload seals the
        // original epoch before waiting for presentation or late proof.
        let loss = {
            let watch = self.1.lock().unwrap_or_else(|err| err.into_inner());
            if !watch.epoch.live() {
                return;
            }
            watch.epoch.invalidate();
            watch.loss.upgrade()
        };
        if let Some(loss) = loss {
            loss.invalidate(); // purge, EOF and supervisor signal before Core
        }
        let Ok(mut core) = self.0.lock() else { return; };
        core.epoch = Arc::new(DocumentEpoch::default());
        *self.1.lock().unwrap_or_else(|err| err.into_inner()) =
            DocumentWatch { epoch: Arc::clone(&core.epoch), loss: Weak::new() };
        if let Some(claim) = core.pending.take() {
            claim.fence.close();
        }
        if let Some(slot) = core.take_active() {
            slot.scope.claim.fence.close();
            slot.scope.port.close();
            let _ = notify_revoked(&slot);
            drop(core);
            drop_marker(&slot.webview, &slot.scope);
        }
    }
}

// Caller already matched the exact active scope under this same guard.
fn retire_active(mut core: std::sync::MutexGuard<'_, Core>) -> Option<RevokeNotice> {
    let slot = core.take_active()?;
    slot.scope.claim.fence.close();
    slot.scope.port.close();
    let notice = notify_revoked(&slot);
    drop(core);
    drop_marker(&slot.webview, &slot.scope);
    Some(notice)
}

// Call under the registry lock, serialized with every snapshot send. A
// failed notice does not undo retirement; queued is not recipient receipt.
fn notify_revoked(slot: &Active) -> RevokeNotice {
    let Some(ordered) = slot.ordered.as_ref() else { return RevokeNotice::NotAttached; };
    if ordered.send(Notice::Revoked {
        binding_id: slot.scope.binding_id.clone(), turn_id: slot.scope.turn_id.clone(),
    }).is_ok() {
        RevokeNotice::Queued
    } else {
        RevokeNotice::Failed
    }
}

fn drop_marker(webview: &Webview, scope: &Grant) {
    let mut resources = webview.resources_table();
    if resources.get::<Incarnation>(scope.rid).ok()
        .is_some_and(|actual| Arc::ptr_eq(&actual, &scope.marker))
    {
        let _ = resources.take::<Incarnation>(scope.rid);
    }
}

fn fail_slot(mut slot: std::sync::MutexGuard<'_, Core>) {
    if let Some(old) = slot.take_active() {
        old.scope.claim.fence.close();
        old.scope.port.close();
        let _ = notify_revoked(&old);
        drop(slot);
        drop_marker(&old.webview, &old.scope);
    }
}

fn current(slot: &Option<Active>) -> Reply<&Active> {
    slot.as_ref().ok_or(UNAVAILABLE)
}

fn exact<'a>(slot: &'a mut Option<Active>, scope: &Arc<Grant>) -> Reply<&'a mut Active> {
    let slot = slot.as_mut().ok_or(UNAVAILABLE)?;
    if !scope.epoch.live() || !scope.claim.fence.display_ready() || !Arc::ptr_eq(&slot.scope, scope) {
        return Err(UNAVAILABLE);
    }
    Ok(slot)
}

fn has_marker(webview: &Webview, scope: &Grant) -> bool {
    webview.resources_table().get::<Incarnation>(scope.rid).ok()
        .is_some_and(|actual| Arc::ptr_eq(&actual, &scope.marker))
}

fn caller_is(webview: &Webview, scope: &Grant) -> bool {
    scope.epoch.live() && scope.claim.fence.published() && has_marker(webview, scope)
        && webview.url().ok().as_ref() == Some(&scope.document)
}

fn exact_ids(scope: &Grant, binding_id: &str, turn_id: &str) -> bool {
    scope.binding_id == binding_id && scope.turn_id == turn_id
}

fn valid_model(model: &str) -> bool {
    model.strip_prefix("df-").is_some_and(|hash| {
        hash.len() == 64 && hash.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            && hash.bytes().any(|b| b != b'0')
    })
}

fn local_document(url: &Url) -> bool {
    matches!((url.scheme(), url.host_str()), ("tauri", Some("localhost"))
        | ("http" | "https", Some("tauri.localhost")))
        && url.port().is_none() && url.username().is_empty() && url.password().is_none()
        && url.query().is_none() && url.fragment().is_none()
}

// Match Python str.strip(): Unicode whitespace and the four separators that
// Python additionally treats as whitespace. A trailing blank Delta does not
// erase content committed at an older receipt.
fn display_nonblank(text: &str) -> bool {
    text.chars().any(|ch| !ch.is_whitespace()
        && !matches!(ch as u32, 0x1c..=0x1f))
}

fn next(last: Option<&Snapshot>, seen_nonblank: bool, update: &Snapshot) -> Result<bool, ()> {
    if last.is_some_and(|old| old == update) {
        return Ok(false);
    }
    let view = &update.view;
    let prev = last.and_then(|last| last.view.receipt);
    if last.is_some_and(|old| old.ui_state != UiState::Receiving)
        || view.receipt.is_some_and(|n| n == 0 || n > MAX_SAFE)
        || view.last_delta.len() > MAX_DELTA || view.last_delta.contains('\0')
    {
        return Err(());
    }
    if view.receipt == prev {
        // Source loss can freeze metadata at the same receipt; never the payload.
        return if update.ui_state == UiState::Interrupted && last.map_or(
            view.kind.is_none() && view.last_delta.is_empty(), |old| &old.view == view,
        ) {
            Ok(true)
        } else if last.is_none() && update.ui_state == UiState::Receiving
            && view.kind.is_none() && view.last_delta.is_empty()
        {
            Ok(false)
        } else {
            Err(())
        };
    }
    if view.receipt != Some(prev.unwrap_or(0) + 1) {
        return Err(());
    }
    use Kind::*;
    use UiState::*;
    // The owner retains last_delta across reason/end/error. It is not new text.
    if view.kind != Some(Delta) && view.last_delta.as_str() !=
        last.map_or("", |old| old.view.last_delta.as_str())
    {
        return Err(());
    }
    let previous_kind = last.and_then(|old| old.view.kind);
    if matches!(previous_kind, Some(Stop | Length))
        && !matches!(view.kind, Some(End | Error))
    {
        return Err(());
    }
    let end_state = match (previous_kind, seen_nonblank) {
        (Some(Stop), true) => WireEnded,
        (Some(Length), true) => WireCut,
        _ => Unconfirmed,
    };
    let legal = match (view.kind, update.ui_state) {
        (Some(Delta), Receiving | Interrupted) => !view.last_delta.is_empty(),
        (Some(Stop | Length), Receiving | Interrupted) => true,
        (Some(End), reported) => reported == end_state,
        (Some(Error), Interrupted) => true,
        _ => false,
    };
    if legal { Ok(true) } else { Err(()) }
}

pub(crate) fn local_chat_v11_attach(
    webview: Webview,
    state: State<'_, Arc<Registry>>,
    channel: Channel<Notice>,
) -> Reply<bool> {
    let scope = state.scope()?;
    if !caller_is(&webview, &scope) {
        return Err(UNAVAILABLE);
    }
    let mut slot = state.inner().0.lock().map_err(|_| UNAVAILABLE)?;
    let active = exact(&mut slot.active, &scope)?;
    if !scope.port.is_live() {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    }
    if active.ordered.is_some() {
        return Err(UNAVAILABLE);
    }
    let Some(deadline) = Instant::now().checked_add(BOUND_TTL) else {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    };
    slot.bound_wait = Some(deadline);
    if state.inner().arm_bound_expiry(&mut slot).is_err() {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    }
    let active = exact(&mut slot.active, &scope)?;
    active.ordered = Some(channel);
    let accepted = active.ordered.as_ref().is_some_and(|ordered| ordered.send(Notice::Bound {
        binding_id: scope.binding_id.clone(), turn_id: scope.turn_id.clone(), model: scope.model.clone(),
    }).is_ok());
    if !accepted || !scope.claim.fence.published() {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    }
    Ok(true)
}

pub(crate) fn local_chat_v11_read(
    webview: Webview,
    state: State<'_, Arc<Registry>>,
    binding_id: String,
    turn_id: String,
) -> Reply<bool> {
    let scope = state.scope()?;
    if !exact_ids(&scope, &binding_id, &turn_id) || !caller_is(&webview, &scope) {
        return Err(UNAVAILABLE);
    }
    {
        let mut slot = state.inner().0.lock().map_err(|_| UNAVAILABLE)?;
        let active = exact(&mut slot.active, &scope)?;
        if !scope.port.is_live() {
            fail_slot(slot);
            return Err(UNAVAILABLE);
        }
        if active.ordered.is_none() || active.in_read {
            return Err(UNAVAILABLE);
        }
        if bound_expired(slot.bound_wait, Instant::now()) {
            fail_slot(slot);
            return Err(UNAVAILABLE);
        }
        // The authorized caller knows the exact IDs sent in Bound. The first
        // read confirms the display handshake, not the worker's operation.
        slot.bound_wait = None;
        exact(&mut slot.active, &scope)?.in_read = true;
    }
    // Never hold the registry lock across the owner call. A concurrent loss
    // can revoke the exact scope before the result reaches this command.
    let reply = scope.port.read_committed();
    if !caller_is(&webview, &scope) {
        let _ = state.retire(&scope);
        return Err(UNAVAILABLE);
    }
    let mut slot = state.inner().0.lock().map_err(|_| UNAVAILABLE)?;
    let active = exact(&mut slot.active, &scope)?;
    if !scope.port.is_live() {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    }
    active.in_read = false;
    let delivered = match reply {
        Ok(None) => return Ok(false),
        Ok(Some(update)) => {
            match next(active.last.as_ref(), active.seen_nonblank, &update) {
                Ok(false) => return Ok(false),
                Ok(true) => {
                    let accepted = active.ordered.as_ref().is_some_and(|ordered| {
                        ordered.send(Notice::Snapshot {
                            binding_id: scope.binding_id.clone(), turn_id: scope.turn_id.clone(),
                            view: update.view.clone(), ui_state: update.ui_state,
                        }).is_ok()
                    });
                    if accepted {
                        if update.view.kind == Some(Kind::Delta) {
                            active.seen_nonblank |= display_nonblank(&update.view.last_delta);
                        }
                        active.last = Some(update);
                    }
                    accepted
                }
                Err(()) => false,
            }
        }
        Err(()) => false,
    };
    if !delivered || !scope.claim.fence.published() {
        fail_slot(slot);
        return Err(UNAVAILABLE);
    }
    Ok(true)
}

pub(crate) fn local_chat_v11_detach(
    webview: Webview,
    state: State<'_, Arc<Registry>>,
    binding_id: String,
    turn_id: String,
) -> Reply<bool> {
    let scope = state.scope()?;
    if !exact_ids(&scope, &binding_id, &turn_id) || !caller_is(&webview, &scope)
        || !state.retire(&scope)
    {
        return Err(UNAVAILABLE);
    }
    Ok(true)
}

/// No command or capability installation in this plugin; only revocation.
/// Window close/exit is a conservative native fence for the single active
/// review port, never a replacement for the existing application teardown.
pub(crate) fn lifecycle() -> tauri::plugin::TauriPlugin<tauri::Wry> {
    tauri::plugin::Builder::new("local-chat-v11-lifecycle")
        .on_navigation(|webview, _| {
            if let Some(state) = webview.try_state::<Arc<Registry>>() {
                state.invalidate_document();
            }
            true
        })
        .on_page_load(|webview, payload| {
            if matches!(payload.event(), tauri::webview::PageLoadEvent::Started) {
                if let Some(state) = webview.try_state::<Arc<Registry>>() {
                    state.invalidate_document();
                }
            }
        })
        .on_event(|app, event| {
            if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::WindowEvent {
                event: WindowEvent::CloseRequested { .. } | WindowEvent::Destroyed, ..
            }) {
                if let Some(state) = app.try_state::<Arc<Registry>>() {
                    state.invalidate_document();
                }
            }
        })
        .build()
}


#[cfg(test)]
mod owner_revoke_tests {
    use super::*;

    fn pending(registry: &Registry) -> OwnerRevoker {
        let mut core = registry.0.lock().unwrap();
        let claim = Arc::new(PermitId::default());
        let right = OwnerRevoker::new(&core.epoch, &claim);
        core.pending = Some(claim);
        right
    }

    fn source() -> Arc<ExactNativeSource> {
        Arc::new(ExactNativeSource {
            registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
            channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
            load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
        })
    }

    #[test]
    fn verified_source_and_attached_nonce_are_exact_not_model_or_labels() {
        let a = source();
        let b = Arc::new(ExactNativeSource {
            registrar: Arc::clone(&a.registrar), owner_loop: Arc::clone(&a.owner_loop),
            binding: Arc::clone(&a.binding), channel: Arc::new(ChannelIdentity),
            load_receipt: Arc::clone(&a.load_receipt), generation: a.generation,
        });
        let f = Arc::new(LeaseFence::default());
        let model = format!("df-{}", "a".repeat(64));
        assert!(owner_scope_matches(&a, &f, &a, &f, &model));
        assert!(!owner_scope_matches(&a, &f, &b, &f, &model));
        assert!(!owner_scope_matches(&a, &f, &a, &Arc::new(LeaseFence::default()), &model));
        let challenge = BrokerChallenge { nonce: Arc::new(AttachNonce), original: Arc::clone(&a) };
        assert!(!challenge.accepts(&BrokerAttached { nonce: Arc::new(AttachNonce), original: Arc::clone(&a) }));
        assert!(!challenge.accepts(&BrokerAttached { nonce: Arc::clone(&challenge.nonce), original: b }));
        assert!(challenge.accepts(&BrokerAttached { nonce: Arc::clone(&challenge.nonce), original: a }));
    }

    #[test]
    fn observed_loss_blocks_publish_before_deferred_cleanup_and_releases_port() {
        let registry = Registry::default();
        let _right = pending(&registry);
        let locked = registry.0.lock().unwrap();
        let claim = Arc::clone(locked.pending.as_ref().unwrap());
        let epoch = Arc::clone(&locked.epoch);
        let (port, _owner) = bridge::pair_fenced(Arc::clone(&epoch), Arc::clone(&claim.fence));
        claim.fence.track(&port).unwrap();
        assert!(claim.fence.ready() && port.is_live());
        // Source invalidation does not need a Registry lock, renderer call or poll.
        claim.fence.close();
        assert!(!port.is_live() && !claim.fence.publish_once());
        assert!(locked.pending.is_some()); // Registry cleanup is still queued in this vector
        assert!(!locked.may_promote(&epoch, &claim));
    }

    #[test]
    fn proof_consumption_is_single_use_and_late_delivery_gate_never_reopens() {
        let f = LeaseFence::default();
        assert!(f.ready() && f.publish_once() && f.published());
        assert!(!f.publish_once());
        f.close();
        assert!(!f.published() && !f.ready() && !f.live());
    }

    #[test]
    fn pilot_is_explicit_linux_x86_64_only() {
        assert!(!review_enabled(Adoption::default()));
        assert_eq!(review_enabled(Adoption::ExplicitLinuxX86Cpu),
            cfg!(all(target_os = "linux", target_arch = "x86_64")));
    }

    #[test]
    fn source_can_be_already_lost_before_proof() {
        let registry = Arc::new(Registry::default());
        let _right = pending(&registry);
        let (epoch, claim) = {
            let core = registry.0.lock().unwrap();
            (Arc::clone(&core.epoch), Arc::clone(core.pending.as_ref().unwrap()))
        };
        let result = registry.arm_exact_source_loss(&epoch, &claim, |lost| {
            assert!(registry.0.try_lock().is_ok(), "do not arm source under registry lock");
            drop(lost);
            Ok(())
        });
        assert_eq!(result, Err(UNAVAILABLE));
        assert!(registry.0.lock().unwrap().active.is_none());
    }

    #[test]
    fn broker_must_keep_the_mailbox_it_attaches() {
        let epoch = Arc::new(DocumentEpoch::default());
        let fence = Arc::new(LeaseFence::default());
        assert!(stage_attached_port(&epoch, &fence, |mailbox| {
            drop(mailbox);
            Ok(())
        }).is_err());
    }

    #[test]
    fn exact_loss_during_attach_prevents_promotion_and_staged_port_closes() {
        let registry = Arc::new(Registry::default());
        let _right = pending(&registry);
        let (epoch, claim) = {
            let core = registry.0.lock().unwrap();
            (Arc::clone(&core.epoch), Arc::clone(core.pending.as_ref().unwrap()))
        };
        let mut loss = None;
        registry.arm_exact_source_loss(&epoch, &claim, |right| {
            loss = Some(right);
            Ok(())
        }).unwrap();

        let mut retained = None;
        let result = stage_attached_port(&epoch, &claim.fence, |mailbox| {
            assert!(registry.0.try_lock().unwrap().active.is_none());
            drop(loss.take());
            retained = Some(mailbox);
            Ok(())
        });
        assert!(result.is_err());
        assert!(!claim.fence.live());
        assert_eq!(registry.require_pending(&epoch, &claim), Err(UNAVAILABLE));
        assert!(retained.is_some());
    }

    #[test]
    fn abandoning_proof_cannot_retire_a_successor() {
        let registry = Arc::new(Registry::default());
        let old = pending(&registry);
        let abandoned = PendingLinuxCpuReview {
            registry: Arc::clone(&registry),
            permit: None,
            fence: Arc::clone(&registry.0.lock().unwrap().pending.as_ref().unwrap().fence),
            original: source(),
            abort: Some(old),
            loader_loss: None,
        };
        let successor = pending(&registry);
        drop(abandoned);
        assert_eq!(registry.revoke_owner(&successor), OwnerRevocation::PendingRetired);
    }

    #[test]
    fn revoking_pending_blocks_late_promotion_without_rotating_document() {
        let registry = Registry::default();
        let right = pending(&registry);
        let (epoch, proof_still_running) = {
            let core = registry.0.lock().unwrap();
            (Arc::clone(&core.epoch), Arc::clone(core.pending.as_ref().unwrap()))
        };
        assert_eq!(registry.revoke_owner(&right), OwnerRevocation::PendingRetired);
        let core = registry.0.lock().unwrap();
        assert!(Arc::ptr_eq(&core.epoch, &epoch) && epoch.live());
        assert!(right.matches(&epoch, &proof_still_running));
        assert!(core.pending.is_none()); // late proof no longer meets register's guard
        drop(core);
        assert_eq!(registry.revoke_owner(&right), OwnerRevocation::Stale);
    }

    #[test]
    fn old_or_foreign_revoker_cannot_retire_same_document_successor() {
        let registry = Registry::default();
        let other = Registry::default();
        let previous = pending(&registry);
        let successor = pending(&registry);
        let foreign = pending(&other);
        assert_eq!(registry.revoke_owner(&previous), OwnerRevocation::Stale);
        assert_eq!(registry.revoke_owner(&foreign), OwnerRevocation::Stale);
        assert_eq!(other.revoke_owner(&successor), OwnerRevocation::Stale);
        assert_eq!(registry.revoke_owner(&successor), OwnerRevocation::PendingRetired);
        assert_eq!(other.revoke_owner(&foreign), OwnerRevocation::PendingRetired);
    }

    #[test]
    fn stale_callback_after_document_rotation_cannot_clear_new_pending() {
        let registry = Registry::default();
        let old = pending(&registry);
        let old_epoch = Arc::clone(&registry.0.lock().unwrap().epoch);
        registry.invalidate_document(); // no Active or Webview in this fixture
        let successor = pending(&registry);
        assert!(!old_epoch.live());
        assert_eq!(registry.revoke_owner(&old), OwnerRevocation::Stale);
        assert_eq!(registry.revoke_owner(&successor), OwnerRevocation::PendingRetired);
    }

    #[test]
    fn identity_survives_promotion_but_revoker_does_not_hold_it_alive() {
        let epoch = Arc::new(DocumentEpoch::default());
        let pending_claim = Arc::new(PermitId::default());
        let right = OwnerRevoker::new(&epoch, &pending_claim);
        // Same Arc clones held by Grant on successful register.
        let active = (Arc::clone(&epoch), Arc::clone(&pending_claim));
        drop(epoch);
        drop(pending_claim);
        assert!(right.matches(&active.0, &active.1));
        assert!(!right.matches(&active.0, &Arc::new(PermitId::default())));
        drop(active);
        assert!(right.epoch.upgrade().is_none() && right.claim.upgrade().is_none());
    }
}

#[cfg(test)]
mod bound_expiry_tests {
    use super::*;

    #[test]
    fn deadline_is_inclusive_and_confirmation_removes_only_wait() {
        let now = Instant::now();
        let end = now + BOUND_TTL;
        assert!(!bound_expired(Some(end), end - Duration::from_millis(1)));
        assert!(bound_expired(Some(end), end));
        assert!(bound_expired(Some(end), end + BOUND_TTL));
        assert!(!bound_expired(None, end + BOUND_TTL));
    }

    #[test]
    fn terminal_path_removes_wait_for_next_grant() {
        let mut core = Core::default();
        core.bound_wait = Some(Instant::now());
        assert!(core.take_active().is_none());
        assert!(core.bound_wait.is_none());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn view(receipt: u64, kind: Kind, body: &str, state: UiState) -> Snapshot {
        Snapshot { view: View { receipt: Some(receipt), kind: Some(kind),
                               last_delta: body.into() }, ui_state: state }
    }

    #[test]
    fn snapshots_keep_one_immutable_payload_per_receipt() {
        let first = view(1, Kind::Delta, "Chào", UiState::Receiving);
        assert_eq!(next(None, false, &first), Ok(true));
        assert_eq!(next(Some(&first), true, &first), Ok(false));
        let altered = view(1, Kind::Delta, "different", UiState::Interrupted);
        assert_eq!(next(Some(&first), true, &altered), Err(()));
        let frozen = view(1, Kind::Delta, "Chào", UiState::Interrupted);
        assert_eq!(next(Some(&first), true, &frozen), Ok(true));
        assert_eq!(next(Some(&frozen), true, &first), Err(()));
    }

    #[test]
    fn terminal_classification_and_no_gaps() {
        let first = view(1, Kind::Delta, "x", UiState::Receiving);
        let stop = view(2, Kind::Stop, "x", UiState::Receiving);
        let length = view(2, Kind::Length, "x", UiState::Receiving);
        let wire_end = view(3, Kind::End, "x", UiState::WireEnded);
        let wire_cut = view(3, Kind::End, "x", UiState::WireCut);
        assert_eq!(next(Some(&first), true, &stop), Ok(true));
        assert_eq!(next(Some(&first), true, &wire_end), Err(()));
        assert_eq!(next(Some(&first), true, &view(2, Kind::End, "x", UiState::WireEnded)), Err(()));
        assert_eq!(next(Some(&first), true, &view(2, Kind::End, "x", UiState::Unconfirmed)), Ok(true));
        assert_eq!(next(Some(&stop), true, &wire_end), Ok(true));
        assert_eq!(next(Some(&stop), false, &wire_end), Err(()));
        assert_eq!(next(Some(&stop), true, &wire_cut), Err(()));
        assert_eq!(next(Some(&length), true, &wire_cut), Ok(true));
        assert_eq!(next(Some(&length), true, &wire_end), Err(()));
        assert_eq!(next(Some(&stop), true, &view(3, Kind::Delta, "y", UiState::Receiving)), Err(()));
        assert_eq!(next(Some(&wire_end), true, &view(4, Kind::Delta, "y", UiState::Receiving)), Err(()));
        assert_eq!(next(None, false, &view(MAX_SAFE+1, Kind::Delta, "x", UiState::Receiving)), Err(()));
    }

    #[test]
    fn blank_and_last_delta_are_not_the_same_as_turn_content() {
        let blank = "\u{a0}\u{1c} ";
        let unicode = "Hà Nội";
        assert!(!display_nonblank(blank));
        assert!(display_nonblank(unicode));
        let stop = view(3, Kind::Stop, blank, UiState::Receiving);
        let unconfirmed = view(4, Kind::End, blank, UiState::Unconfirmed);
        let ended = view(4, Kind::End, blank, UiState::WireEnded);
        assert_eq!(next(Some(&stop), false, &unconfirmed), Ok(true));
        assert_eq!(next(Some(&stop), false, &ended), Err(()));
        // Earlier committed content still counts when the last Delta is blank.
        assert_eq!(next(Some(&stop), true, &ended), Ok(true));
    }

    #[test]
    fn no_external_document_or_alias_model() {
        for good in ["tauri://localhost/", "http://tauri.localhost/"] {
            assert!(local_document(&Url::parse(good).unwrap()));
        }
        for bad in ["http://127.0.0.1:5173/", "https://example.invalid/", "tauri://localhost/?x",
                    "http://user@tauri.localhost/", "http://tauri.localhost:1234/"] {
            assert!(!local_document(&Url::parse(bad).unwrap()));
        }
        assert!(valid_model(&format!("df-{}", "a".repeat(64))));
        assert!(!valid_model(&format!("df-{}", "0".repeat(64))));
        assert!(!valid_model("alias"));
    }

    #[test]
    fn notice_shape_has_no_originating_capability() {
        let snapshot = Notice::Snapshot { binding_id: "binding-fixture".into(),
            turn_id: "turn-fixture".into(),
            view: View { receipt: Some(1), kind: Some(Kind::Delta), last_delta: "x".into() },
            ui_state: UiState::Receiving };
        assert_eq!(serde_json::to_value(snapshot).unwrap(), serde_json::json!({
            "type": "snapshot", "bindingId": "binding-fixture", "turnId": "turn-fixture",
            "view": {"receipt": 1, "kind": "delta", "last_delta": "x"},
            "ui_state": "receiving"
        }));
    }
}
