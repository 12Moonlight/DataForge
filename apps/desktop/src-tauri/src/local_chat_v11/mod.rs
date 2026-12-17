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

#[path = "transport.rs"]
mod bridge;
mod preload {
    //! Private pre-load binding for one Desktop attempt. Reservation is not an
    //! installer, startup permit, measured Owner, HTTP capability or Ready.
    use super::{
        registrar::LeaseLoss, valid_model, Arc, ExactNativeSource, Instant, LeaseFence,
        Reply, VerifiedOwnerProof, Weak, UNAVAILABLE,
    };

    struct ReservationIdentity;

    /// Opaque native-local challenge; contains no worker handle, authority or
    /// value suitable for IPC. Send only to an independently trusted verifier.
    #[derive(Clone)]
    pub(super) struct LoadObservationScope {
        attempt: Arc<ReservationIdentity>,
        original: Weak<ExactNativeSource>,
        fence: Weak<LeaseFence>,
        loss: Weak<LeaseLoss>,
        reserved_at: Instant,
        cutoff: Instant,
    }

    impl LoadObservationScope {
        fn same(&self, other: &Self) -> bool {
            Arc::ptr_eq(&self.attempt, &other.attempt)
                && self.original.ptr_eq(&other.original)
                && self.fence.ptr_eq(&other.fence)
                && self.loss.ptr_eq(&other.loss)
                && self.reserved_at == other.reserved_at && self.cutoff == other.cutoff
        }

        fn current_at(&self, now: Instant) -> bool {
            now >= self.reserved_at && now < self.cutoff
                && self.loss.strong_count() != 0
                && self.fence.upgrade().is_some_and(|fence| fence.live())
        }
    }

    #[derive(PartialEq, Eq)]
    enum LoadPurpose { DesktopChat, ServeHttp }

    /// No issuer exists. A future issuer must have independently verified actual
    /// loaded model bytes, original Owner-loop binding, and the retained worker
    /// lifetime, not a transport packet, receipt slot, caller Boolean or PID.
    pub(super) struct MeasuredOwnerLoad {
        scope: LoadObservationScope,
        model_id: String,
        purpose: LoadPurpose,
        measured_at: Instant,
    }

    /// Only successful native materialization produces this exact, timed witness.
    pub(super) struct BoundLoadReceipt(LoadObservationScope);
    impl BoundLoadReceipt {
        pub(super) fn still_exact(&self, source: &Arc<ExactNativeSource>, fence: &Arc<LeaseFence>) -> bool {
            self.0.original.ptr_eq(&Arc::downgrade(source))
                && self.0.fence.ptr_eq(&Arc::downgrade(fence))
                && self.0.current_at(Instant::now())
        }
    }

    /// Linear: one reservation, one attempted consumption. This type purposefully
    /// has no worker start, IPC, proof emission, or HTTP authority API.
    pub(super) struct DesktopLoadReservation {
        original: Arc<ExactNativeSource>,
        fence: Arc<LeaseFence>,
        expected_model: String,
        scope: LoadObservationScope,
    }

    impl DesktopLoadReservation {
        pub(super) fn reserve(
            original: Arc<ExactNativeSource>, fence: Arc<LeaseFence>, loss: Weak<LeaseLoss>,
            expected_model: String, cutoff: Instant,
        ) -> Reply<Self> {
            let now = Instant::now();
            let scope = LoadObservationScope {
                attempt: Arc::new(ReservationIdentity),
                original: Arc::downgrade(&original), fence: Arc::downgrade(&fence),
                loss, reserved_at: now, cutoff,
            };
            if !valid_model(&expected_model) || !scope.current_at(now) {
                return Err(UNAVAILABLE);
            }
            Ok(Self { original, fence, expected_model, scope })
        }

        pub(super) fn scope(&self) -> &LoadObservationScope { &self.scope }

        fn matches_measurement(
            &self, scope: &LoadObservationScope, model_id: &str, purpose: &LoadPurpose,
            measured_at: Instant, now: Instant,
        ) -> bool {
            self.scope.same(scope) && self.scope.current_at(now)
                && measured_at >= self.scope.reserved_at && measured_at <= now
                && measured_at < self.scope.cutoff
                && purpose == &LoadPurpose::DesktopChat && model_id == self.expected_model.as_str()
        }

        pub(super) fn materialize(self, measured: Option<MeasuredOwnerLoad>) -> Reply<VerifiedOwnerProof> {
            let measured = measured.ok_or(UNAVAILABLE)?;
            if !self.matches_measurement(
                &measured.scope, &measured.model_id, &measured.purpose, measured.measured_at, Instant::now(),
            ) || !self.scope.current_at(Instant::now()) {
                return Err(UNAVAILABLE);
            }
            Ok(VerifiedOwnerProof {
                original: self.original, fence: self.fence, model_id: measured.model_id,
                measured: BoundLoadReceipt(self.scope),
            })
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use crate::local_chat_v11::{
            registrar::fixture_lifecycle_signal, BindingIdentity, ChannelIdentity, LoadReceiptIdentity,
            LoopIdentity, NonZeroU64, RegistrarIdentity,
        };
        use std::time::Duration;

        fn input() -> (Arc<ExactNativeSource>, Arc<LeaseFence>, Arc<LeaseLoss>, String) {
            let original = Arc::new(ExactNativeSource {
                registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
                channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
                load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
            });
            let fence = Arc::new(LeaseFence::default());
            (original, fence, fixture_lifecycle_signal(), format!("df-{}", "a".repeat(64)))
        }

        #[test]
        fn reservation_does_not_make_a_measured_owner_and_requires_a_live_scope() {
            let (source, fence, loss, model) = input();
            let cutoff = Instant::now() + Duration::from_secs(15);
            let reserved = DesktopLoadReservation::reserve(
                Arc::clone(&source), Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
            ).unwrap();
            assert!(reserved.materialize(None).is_err());
            fence.close();
            assert!(DesktopLoadReservation::reserve(
                source, fence, Arc::downgrade(&loss), model, cutoff,
            ).is_err());
        }

        #[test]
        fn desktop_measurement_shape_rejects_foreign_attempt_model_or_serve_purpose() {
            let (source, fence, loss, model) = input();
            let cutoff = Instant::now() + Duration::from_secs(15);
            let reserve = || DesktopLoadReservation::reserve(
                Arc::clone(&source), Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
            ).unwrap();
            let (one, two) = (reserve(), reserve());
            let now = Instant::now();
            let purpose = LoadPurpose::DesktopChat;
            // Exercise only the matcher, never manufacture MeasuredOwnerLoad.
            assert!(one.matches_measurement(one.scope(), &model, &purpose, now, now));
            assert!(!one.matches_measurement(two.scope(), &model, &purpose, now, now));
            let (other_source, other_fence, other_loss, _) = input();
            let mut wrong_source = one.scope().clone();
            wrong_source.original = Arc::downgrade(&other_source);
            let mut wrong_fence = one.scope().clone();
            wrong_fence.fence = Arc::downgrade(&other_fence);
            let mut wrong_loss = one.scope().clone();
            wrong_loss.loss = Arc::downgrade(&other_loss);
            for foreign in [wrong_source, wrong_fence, wrong_loss] {
                assert!(!one.matches_measurement(&foreign, &model, &purpose, now, now));
            }
            let other_model = format!("df-{}", "b".repeat(64));
            assert!(!one.matches_measurement(one.scope(), &other_model, &purpose, now, now));
            assert!(!one.matches_measurement(one.scope(), &model, &LoadPurpose::ServeHttp, now, now));
        }

        #[test]
        fn original_cutoff_and_source_lifetime_do_not_renew_at_measurement() {
            let (source, fence, loss, model) = input();
            let cutoff = Instant::now() + Duration::from_secs(15);
            let reserved = DesktopLoadReservation::reserve(
                source, Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
            ).unwrap();
            let scope = reserved.scope();
            let observed = scope.reserved_at;
            let purpose = LoadPurpose::DesktopChat;
            assert!(!reserved.matches_measurement(scope, &model, &purpose, observed, cutoff));
            let too_early = observed.checked_sub(Duration::from_nanos(1)).unwrap();
            assert!(!reserved.matches_measurement(scope, &model, &purpose, too_early, observed));
            let unobserved = observed + Duration::from_nanos(1);
            assert!(!reserved.matches_measurement(scope, &model, &purpose, unobserved, observed));
            drop(loss);
            assert!(!reserved.matches_measurement(scope, &model, &purpose, observed, observed));
        }
    }
}
// Resolve the registrar submodules beside this file.
#[path = ""]
pub(crate) mod registrar {
    //! Private Linux x86_64 CPU desktop registrar. The stock launcher and its
    //! authenticated handoff do not exist here. No renderer entrypoint and no
    //! production constructors for NativeLease or VerifiedReadySnapshot.

    use super::*;

    mod native_loss {
        //! Linux-only EOF handoff for an already authenticated native lease.
        //! No peer authenticator, child spawn, fd inheritance, renderer, or worker
        //! cleanup evidence. A future trusted caller transfers this exact read end.

        use super::*;
        use std::net::Shutdown;
        use std::os::fd::OwnedFd;
        use std::os::unix::net::UnixStream;

        /// Sole Rust writer held by LeaseLoss; no write, clone, fd getter or transfer.
        pub(super) struct LossWriter {
            _end: UnixStream,
        }

        /// Non-serializable, one-time handoff. The identities stay native-local; the
        /// descriptor stays CLOEXEC until an explicitly authorized bootstrap.
        pub(super) struct LossReadEnd {
            end: UnixStream,
            source: Weak<ExactNativeSource>,
            fence: Weak<LeaseFence>,
            loss: Weak<LeaseLoss>,
        }

        /// Native-only signal for the bounded child receipt poll. This uses a new
        /// pair, not a copy of the moved loss reader or the child's control socket.
        pub(super) struct ReceiptWaitEnd {
            reader: OwnedFd,
            loss: Weak<LeaseLoss>,
        }

        impl ReceiptWaitEnd {
            pub(super) fn fd(&self) -> &OwnedFd { &self.reader }
        }

        impl Drop for ReceiptWaitEnd {
            fn drop(&mut self) {
                if let Some(loss) = self.loss.upgrade() {
                    let writer = loss.0.lock().unwrap_or_else(|err| err.into_inner()).receipt_wake.take();
                    drop(writer); // no extra writer after a successful observation
                }
            }
        }

        impl LeaseLoss {
            pub(super) fn take_receipt_wait_end(
                self: &Arc<Self>,
                expected: &Weak<LeaseFence>,
            ) -> Reply<ReceiptWaitEnd> {
                let (writer, reader) = UnixStream::pair().map_err(|_| UNAVAILABLE)?;
                writer.shutdown(Shutdown::Read).map_err(|_| UNAVAILABLE)?;
                reader.shutdown(Shutdown::Write).map_err(|_| UNAVAILABLE)?;
                let mut state = self.0.lock().map_err(|_| UNAVAILABLE)?;
                if state.lost || state.writer.is_none() || state.receipt_wait_claimed
                    || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(expected))
                    || !expected.upgrade().is_some_and(|fence| fence.live())
                {
                    return Err(UNAVAILABLE);
                }
                state.receipt_wait_claimed = true;
                state.receipt_wake = Some(LossWriter { _end: writer });
                Ok(ReceiptWaitEnd { reader: reader.into(), loss: Arc::downgrade(self) })
            }

            pub(super) fn take_native_read_end(
                self: &Arc<Self>,
                source: &Arc<ExactNativeSource>,
                fence: &Arc<LeaseFence>,
            ) -> Reply<LossReadEnd> {
                // No names or rendezvous; both halves are directional before transfer.
                let (writer, reader) = UnixStream::pair().map_err(|_| UNAVAILABLE)?;
                writer.shutdown(Shutdown::Read).map_err(|_| UNAVAILABLE)?;
                reader.shutdown(Shutdown::Write).map_err(|_| UNAVAILABLE)?;
                let fence_id = Arc::downgrade(fence);
                let mut state = self.0.lock().map_err(|_| UNAVAILABLE)?;
                if state.lost || !fence.live() || state.writer.is_some()
                    || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(&fence_id))
                {
                    return Err(UNAVAILABLE);
                }
                state.writer = Some(LossWriter { _end: writer });
                Ok(LossReadEnd {
                    end: reader,
                    source: Arc::downgrade(source),
                    fence: fence_id,
                    loss: Arc::downgrade(self),
                })
            }
        }

        impl LossReadEnd {
            pub(super) fn into_exact_fd(
                self,
                source: &Arc<ExactNativeSource>,
                fence: &Arc<LeaseFence>,
                loss: &Weak<LeaseLoss>,
            ) -> Reply<OwnedFd> {
                if !self.source.ptr_eq(&Arc::downgrade(source))
                    || !self.fence.ptr_eq(&Arc::downgrade(fence)) || !self.loss.ptr_eq(loss)
                {
                    return Err(UNAVAILABLE);
                }
                // Preserve sticky EOF if loss won after pairing but before transfer.
                // Having an fd is not proof of a live, authenticated Owner.
                Ok(self.end.into())
            }
        }

        #[cfg(test)]
        mod tests {
            use super::*;
            use std::io::{ErrorKind, Read};

            fn scope() -> (
                Arc<Registry>, Arc<DocumentEpoch>, Arc<PermitId>,
                Arc<LeaseLoss>, Arc<ExactNativeSource>,
            ) {
                let registry = Arc::new(Registry::default());
                let permit = Arc::new(PermitId::default());
                let epoch = {
                    let mut core = registry.0.lock().unwrap();
                    core.pending = Some(Arc::clone(&permit));
                    Arc::clone(&core.epoch)
                };
                let loss = Arc::new(LeaseLoss(Mutex::new(LossState::default())));
                registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).unwrap();
                let source = Arc::new(ExactNativeSource {
                    registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
                    channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
                    load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
                });
                (registry, epoch, permit, loss, source)
            }

            #[test]
            fn anonymous_one_use_and_wrong_exact_lifetime_refused() {
                let (_registry, _epoch, permit, loss, source) = scope();
                let (_other_registry, _, other_permit, other_loss, other_source) = scope();
                let reader = loss.take_native_read_end(&source, &permit.fence).unwrap();
                assert!(reader.end.local_addr().unwrap().is_unnamed());
                assert!(reader.end.peer_addr().unwrap().is_unnamed());
                assert!(loss.take_native_read_end(&source, &permit.fence).is_err());
                assert!(reader.into_exact_fd(&other_source, &other_permit.fence,
                    &Arc::downgrade(&other_loss)).is_err());
                assert!(loss.take_native_read_end(&source, &permit.fence).is_err());
            }

            #[test]
            fn loss_purges_mailbox_then_eof_before_contended_registry_without_poll() {
                let (registry, epoch, permit, loss, source) = scope();
                let offered = loss.take_native_read_end(&source, &permit.fence).unwrap();
                let (port, mailbox) = bridge::pair_fenced(epoch, Arc::clone(&permit.fence));
                permit.fence.track(&port).unwrap();
                assert!(port.read_committed().unwrap().is_none());
                let ticket = mailbox.take_demand().expect("fixture demand");
                let mut reader = UnixStream::from(offered.into_exact_fd(
                    &source, &permit.fence, &Arc::downgrade(&loss),
                ).unwrap());
                let mut byte = [0];
                reader.set_nonblocking(true).unwrap();
                assert_eq!(reader.read(&mut byte).unwrap_err().kind(), ErrorKind::WouldBlock);
                reader.set_nonblocking(false).unwrap();
                reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
                let registry_lock = registry.0.lock().unwrap();
                let trigger = Arc::clone(&loss);
                let retire = std::thread::spawn(move || trigger.invalidate());
                let read = reader.read(&mut byte);
                let purged = port.closed_and_empty();
                let stale = mailbox.complete(&ticket, &Ok(None));
                let pending = registry_lock.pending.is_some();
                // Unlock and join even if EOF timed out.
                drop(registry_lock);
                retire.join().unwrap();
                assert_eq!(read.unwrap(), 0);
                assert!(pending && purged);
                assert_eq!(stale, Offer::Stale);
                assert!(registry.0.lock().unwrap().pending.is_none());
            }

            #[test]
            fn loss_before_handoff_is_sticky_and_another_lane_is_silent() {
                let (_registry, _, a, loss_a, source_a) = scope();
                let (_other_registry, _, b, loss_b, source_b) = scope();
                let end_a = loss_a.take_native_read_end(&source_a, &a.fence).unwrap();
                let end_b = loss_b.take_native_read_end(&source_b, &b.fence).unwrap();
                loss_a.invalidate();
                loss_a.invalidate();
                assert!(loss_a.take_native_read_end(&source_a, &a.fence).is_err());
                let mut reader_a = UnixStream::from(end_a.into_exact_fd(
                    &source_a, &a.fence, &Arc::downgrade(&loss_a),
                ).unwrap());
                let mut reader_b = UnixStream::from(end_b.into_exact_fd(
                    &source_b, &b.fence, &Arc::downgrade(&loss_b),
                ).unwrap());
                reader_a.set_nonblocking(true).unwrap();
                reader_b.set_nonblocking(true).unwrap();
                let mut byte = [0];
                assert_eq!(reader_a.read(&mut byte).unwrap(), 0);
                assert_eq!(reader_b.read(&mut byte).unwrap_err().kind(), ErrorKind::WouldBlock);
                assert!(b.fence.live());
            }
        }
    }
    use native_loss::LossWriter;

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[path = "trust.rs"]
    pub(crate) mod component_inventory;

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    pub(crate) mod child_peer {
        //! Receive-side Linux x86_64 bootstrap identity, not an Owner proof.
        //! A future host must pin the packaged executable, own the one-shot spawn
        //! and pass the peer exclusively to that direct child. No caller, launch
        //! path, receipt protocol producer, renderer or Ready is wired here.

        use super::child_image::{self, ImageError, MatchedExecutable, PinnedExecutable, ProtectedFrozenRuntime};
        use crate::ManagedChild;
        use std::io;
        use std::mem::{size_of, zeroed};
        use std::num::NonZeroU64;
        use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
        use std::os::unix::net::UnixDatagram;
        use std::time::Instant;
        use uuid::Uuid;

        const TAG_LEN: usize = 16;
        const FRAME_LEN: usize = 5 + TAG_LEN;
        const MARKER: &[u8; 5] = b"DF-R1";
        const OWNER_COMMIT_MARKER: &[u8; 5] = b"DF-O1";
        const OWNER_COMMIT_LEN: usize = FRAME_LEN + size_of::<u64>();
        const SCOPE_FRAME: &[u8; 5] = b"DF-C1";
        // Descriptor-bearing Linux ancillary types, independently of whether the
        // packaged caller enables either pidfd socket option. See linux/socket.h.
        const SCM_PIDFD: libc::c_int = 0x04;
        const SCM_PIDFD_THREAD: libc::c_int = 0x05;

        #[derive(Debug, PartialEq, Eq)]
        pub(crate) enum ChildPeerError {
            Deadline,
            Exited,
            SourceLost,
            Refused,
            Io,
        }

        /// A transport observation only. Not serializable/constructible outside this
        /// module and deliberately has no conversion to VerifiedLoaderArm.
        pub(crate) struct MatchedChildPacket(());

        /// One exact child datagram observation. Not proof of Python's Owner loop,
        /// application authority or permission to release a parked launch.
        pub(super) struct ObservedOwnerCommitPacket(());

        #[derive(Clone, Copy, PartialEq, Eq)]
        enum ReceiptStage { AwaitTransport, AwaitOwnerCommit, Spent }

        fn owner_commit_frame(tag: [u8; TAG_LEN], cookie: NonZeroU64) -> [u8; OWNER_COMMIT_LEN] {
            let mut frame = [0; OWNER_COMMIT_LEN];
            frame[..OWNER_COMMIT_MARKER.len()].copy_from_slice(OWNER_COMMIT_MARKER);
            frame[OWNER_COMMIT_MARKER.len()..FRAME_LEN].copy_from_slice(&tag);
            frame[FRAME_LEN..].copy_from_slice(&cookie.get().to_be_bytes());
            frame
        }

        /// Native-private scope staged before handing the child its only endpoint.
        pub(super) struct ChildScopeTag([u8; TAG_LEN]);

        impl ChildScopeTag {
            pub(super) fn new() -> Self {
                Self(*Uuid::new_v4().as_bytes())
            }

            pub(super) fn stage(&self, control: &UnixDatagram, cutoff: Instant) -> Result<(), ChildPeerError> {
                let mut frame = [0; FRAME_LEN];
                frame[..SCOPE_FRAME.len()].copy_from_slice(SCOPE_FRAME);
                frame[SCOPE_FRAME.len()..].copy_from_slice(&self.0);
                if Instant::now() >= cutoff {
                    return Err(ChildPeerError::Deadline);
                }
                // SAFETY: the native endpoint and the fixed frame are borrowed for
                // one nonblocking datagram without descriptor transfer.
                let sent = unsafe {
                    libc::send(control.as_raw_fd(), frame.as_ptr().cast(), frame.len(),
                               libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL)
                };
                if sent != frame.len() as libc::ssize_t {
                    return Err(ChildPeerError::Io);
                }
                Ok(())
            }
        }

        /// The same retained native child must own the lifetime through any future
        /// Owner stages. The still-unwired caller must not independently reap it.
        pub(crate) struct ChildPeer {
            child: ManagedChild,
            pidfd: OwnedFd,
            control: Option<UnixDatagram>,
            cutoff: Instant,
            tag: [u8; TAG_LEN],
            uid: libc::uid_t,
            gid: libc::gid_t,
            receipt_stage: ReceiptStage,
        }

        impl ChildPeer {
            /// Run on the host's newly-created anonymous receive socket before any
            /// bootstrap message is sent. SCM_CREDENTIALS describe this datagram's
            /// sender; SO_PEERCRED on a pre-created pair does not.
            pub(crate) fn enable_credentials(control: &UnixDatagram) -> io::Result<()> {
                let yes: libc::c_int = 1;
                // SAFETY: a borrowed live socket; the value is a correctly sized int.
                if unsafe { libc::setsockopt(control.as_raw_fd(), libc::SOL_SOCKET,
                    libc::SO_PASSCRED, (&yes as *const libc::c_int).cast(), size_of::<libc::c_int>() as _) } != 0
                {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            }

            #[cfg(test)]
            fn bind(
                child: ManagedChild,
                control: UnixDatagram,
                cutoff: Instant,
            ) -> Result<Self, ChildPeerError> {
                Self::bind_staged(child, control, cutoff, ChildScopeTag::new())
            }

            pub(super) fn bind_staged(
                mut child: ManagedChild,
                control: UnixDatagram,
                cutoff: Instant,
                tag: ChildScopeTag,
            ) -> Result<Self, ChildPeerError> {
                // No PID is accepted from the wire. No outside reaper/restart may
                // reuse this Child. A dead or unverifiable direct child fails closed.
                let mut setup = || {
                    if Instant::now() >= cutoff {
                        return Err(ChildPeerError::Deadline);
                    }
                    if !control.local_addr().map_err(|_| ChildPeerError::Io)?.is_unnamed()
                        || !control.peer_addr().map_err(|_| ChildPeerError::Io)?.is_unnamed()
                    {
                        return Err(ChildPeerError::Refused);
                    }
                    if child.try_wait().map_err(|_| ChildPeerError::Io)?.is_some() {
                        return Err(ChildPeerError::Exited);
                    }
                    // SAFETY: Linux pidfd_open takes the owned Child's unreaped
                    // kernel PID and flags=0; a successful return is a fresh FD.
                    let pid = libc::pid_t::try_from(child.process.id()).map_err(|_| ChildPeerError::Io)?;
                    let result = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
                    if result < 0 {
                        return Err(ChildPeerError::Io);
                    }
                    // SAFETY: a nonnegative successful return transfers this FD.
                    let pidfd = unsafe { OwnedFd::from_raw_fd(result as libc::c_int) };
                    if !live(&pidfd)? {
                        return Err(ChildPeerError::Exited);
                    }
                    Ok(pidfd)
                };
                let pidfd = match setup() {
                    Ok(pidfd) => pidfd,
                    Err(reason) => {
                        close_control_before_cleanup(Some(control), || retire_retained_child(&mut child));
                        return Err(reason);
                    }
                };
                // SAFETY: getuid/getgid only query the calling process.
                let (uid, gid) = unsafe { (libc::getuid(), libc::getgid()) };
                Ok(Self {
                    child, pidfd, control: Some(control), cutoff, tag: tag.0, uid, gid,
                    receipt_stage: ReceiptStage::AwaitTransport,
                })
            }

            /// In future, the private bootstrap protocol must carry this fresh scope
            /// tag, not expose it to the renderer or treat it as peer identity.
            pub(crate) fn challenge(&self) -> [u8; TAG_LEN] {
                self.tag
            }

            /// Observe this retained child's main executable, not the image at
            /// packet send or its loaded dependencies. No Owner proof is produced.
            pub(crate) fn observe_executable(
                &self,
                expected: PinnedExecutable,
            ) -> Result<MatchedExecutable, ImageError> {
                child_image::observe(expected, &self.pidfd, self.child.process.id(), self.cutoff)
            }

            pub(super) fn observe_frozen_runtime(
                &self, expected: PinnedExecutable, approved: &ProtectedFrozenRuntime, cutoff: Instant,
            ) -> Result<MatchedExecutable, ImageError> {
                child_image::observe_frozen_runtime(expected, &self.pidfd, self.child.process.id(),
                                                    cutoff.min(self.cutoff), approved)
            }

            #[cfg(test)]
            pub(crate) fn receive_once(&mut self) -> Result<MatchedChildPacket, ChildPeerError> {
                self.receive_transport(None, self.cutoff)
            }

            pub(super) fn receive_with_source_loss(
                &mut self, wake: &OwnedFd,
            ) -> Result<MatchedChildPacket, ChildPeerError> {
                self.receive_transport(Some(wake), self.cutoff)
            }

            pub(super) fn receive_transport(
                &mut self, wake: Option<&OwnedFd>, cutoff: Instant,
            ) -> Result<MatchedChildPacket, ChildPeerError> {
                if std::mem::replace(&mut self.receipt_stage, ReceiptStage::Spent) != ReceiptStage::AwaitTransport {
                    return Err(ChildPeerError::Refused);
                }
                let mut expected = [0; FRAME_LEN];
                expected[..MARKER.len()].copy_from_slice(MARKER);
                expected[MARKER.len()..].copy_from_slice(&self.tag);
                self.receive_packet(wake, cutoff, expected)?;
                self.receipt_stage = ReceiptStage::AwaitOwnerCommit;
                Ok(MatchedChildPacket(()))
            }

            /// No retry on bad body, source loss, deadline or receipt out of order.
            /// Even a successful credential-checked datagram cannot mint an Owner.
            pub(super) fn receive_owner_commit(
                &mut self, wake: &OwnedFd, cutoff: Instant, cookie: NonZeroU64,
            ) -> Result<ObservedOwnerCommitPacket, ChildPeerError> {
                if std::mem::replace(&mut self.receipt_stage, ReceiptStage::Spent) != ReceiptStage::AwaitOwnerCommit {
                    return Err(ChildPeerError::Refused);
                }
                self.receive_packet(Some(wake), cutoff, owner_commit_frame(self.tag, cookie))?;
                Ok(ObservedOwnerCommitPacket(()))
            }

            fn receive_packet<const N: usize>(
                &self, wake: Option<&OwnedFd>, cutoff: Instant, expected: [u8; N],
            ) -> Result<(), ChildPeerError> {
                let cutoff = cutoff.min(self.cutoff);
                let remaining = cutoff.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err(ChildPeerError::Deadline);
                }
                let control = self.control.as_ref().ok_or(ChildPeerError::Refused)?;
                let mut watches = [
                    libc::pollfd { fd: control.as_raw_fd(), events: libc::POLLIN, revents: 0 },
                    libc::pollfd { fd: self.pidfd.as_raw_fd(), events: libc::POLLIN, revents: 0 },
                    libc::pollfd { fd: wake.map_or(-1, |fd| fd.as_raw_fd()), events: libc::POLLIN, revents: 0 },
                ];
                let millis = remaining.as_nanos().div_ceil(1_000_000).min(libc::c_int::MAX as u128);
                // SAFETY: the two owned and optional borrowed FDs outlive poll;
                // Linux ignores the negative FD. Failure cannot renew the cutoff.
                let polled = unsafe { libc::poll(watches.as_mut_ptr(), watches.len() as libc::nfds_t,
                                                 millis as libc::c_int) };
                if polled < 0 {
                    return Err(ChildPeerError::Io);
                }
                // Loss wins over a packet made readable in the same wake. Never
                // read the loss endpoint or use receipt delivery as a loss signal.
                if watches[2].revents != 0 {
                    return Err(ChildPeerError::SourceLost);
                }
                if polled == 0 || Instant::now() >= cutoff {
                    return Err(ChildPeerError::Deadline);
                }
                if watches[1].revents != 0 {
                    return Err(ChildPeerError::Exited);
                }
                if watches[0].revents != libc::POLLIN {
                    return Err(ChildPeerError::Refused);
                }
                check_source_wake(wake)?;
                let (frame, creds) = read_packet::<N>(control)?;
                if creds.pid <= 0 || creds.pid as u32 != self.child.process.id()
                    || creds.uid != self.uid || creds.gid != self.gid || frame != expected
                {
                    return Err(ChildPeerError::Refused);
                }
                if !live(&self.pidfd)? {
                    return Err(ChildPeerError::Exited);
                }
                check_source_wake(wake)?;
                if Instant::now() >= cutoff {
                    return Err(ChildPeerError::Deadline);
                }
                Ok(())
            }
        }

        fn check_source_wake(wake: Option<&OwnedFd>) -> Result<(), ChildPeerError> {
            let Some(wake) = wake else { return Ok(()); };
            let mut poll = libc::pollfd { fd: wake.as_raw_fd(), events: libc::POLLIN, revents: 0 };
            // SAFETY: the borrowed wake descriptor is live; no reads are made.
            match unsafe { libc::poll(&mut poll, 1, 0) } {
                0 => Ok(()),
                1 => Err(ChildPeerError::SourceLost),
                _ => Err(ChildPeerError::Io),
            }
        }

        impl Drop for ChildPeer {
            fn drop(&mut self) {
                close_control_before_cleanup(self.control.take(), || retire_retained_child(&mut self.child));
            }
        }

        fn close_control_before_cleanup(control: Option<UnixDatagram>, cleanup: impl FnOnce()) {
            // Release this host endpoint and its receive queue before the existing
            // potentially blocking process cleanup. This does not close the child's
            // descriptor, signal loss on the transferred stream, or prove exit.
            drop(control);
            cleanup();
        }

        fn retire_retained_child(child: &mut ManagedChild) {
            // Do not signal a numeric process group once this exact child was reaped.
            // While unreaped, it cannot be replaced by a reused PID.
            if matches!(child.try_wait(), Ok(None)) {
                child.terminate();
            }
        }

        fn live(pidfd: &OwnedFd) -> Result<bool, ChildPeerError> {
            let mut watch = libc::pollfd { fd: pidfd.as_raw_fd(), events: libc::POLLIN, revents: 0 };
            // SAFETY: watch references the live, borrowed pidfd for one poll.
            match unsafe { libc::poll(&mut watch, 1, 0) } {
                0 => Ok(true),
                1 if watch.revents & libc::POLLIN != 0 => Ok(false),
                _ => Err(ChildPeerError::Io),
            }
        }

        // Linux x86_64 cmsghdr alignment is covered by usize. Space covers ucred
        // plus a short unexpected rights record; the kernel closes excess truncated
        // rights. Any delivered descriptor is adopted/dropped before refusal.
        #[repr(C)]
        struct Control([usize; 8]);

        fn read_packet<const N: usize>(
            control: &UnixDatagram,
        ) -> Result<([u8; N], libc::ucred), ChildPeerError> {
            let mut body = [0; N];
            let mut data = Control([0; 8]);
            let mut iov = libc::iovec { iov_base: body.as_mut_ptr().cast(), iov_len: body.len() };
            let mut credential = None;
            let mut valid = true;
            // SAFETY: the kernel writes into the live data/iovec buffers. We use
            // the kernel-returned header lengths, never bytes decoded from the body.
            let (got, flags) = unsafe {
                let mut msg: libc::msghdr = zeroed();
                msg.msg_iov = &mut iov;
                msg.msg_iovlen = 1;
                msg.msg_control = data.0.as_mut_ptr().cast();
                msg.msg_controllen = size_of::<Control>();
                let got = libc::recvmsg(control.as_raw_fd(), &mut msg,
                                        libc::MSG_DONTWAIT | libc::MSG_CMSG_CLOEXEC);
                if got < 0 {
                    return Err(ChildPeerError::Io);
                }
                let min = libc::CMSG_LEN(0) as usize;
                let mut hdr = libc::CMSG_FIRSTHDR(&msg);
                while !hdr.is_null() {
                    let offset = hdr.cast::<u8>().offset_from(data.0.as_ptr().cast()) as usize;
                    let span = (*hdr).cmsg_len.min(msg.msg_controllen - offset);
                    let payload_len = span.saturating_sub(min);
                    let payload = libc::CMSG_DATA(hdr);
                    match ((*hdr).cmsg_level, (*hdr).cmsg_type) {
                        (libc::SOL_SOCKET, libc::SCM_CREDENTIALS)
                            if credential.is_none() && payload_len == size_of::<libc::ucred>() =>
                        {
                            credential = Some(payload.cast::<libc::ucred>().read_unaligned());
                        }
                        (libc::SOL_SOCKET, libc::SCM_RIGHTS | SCM_PIDFD | SCM_PIDFD_THREAD) => {
                            for i in 0..payload_len / size_of::<libc::c_int>() {
                                let installed = payload.cast::<libc::c_int>().add(i).read_unaligned();
                                drop(OwnedFd::from_raw_fd(installed));
                            }
                            valid = false;
                        }
                        _ => valid = false,
                    }
                    hdr = libc::CMSG_NXTHDR(&msg, hdr);
                }
                (got, msg.msg_flags)
            };
            if !valid || got != N as libc::ssize_t || flags & (libc::MSG_TRUNC | libc::MSG_CTRUNC) != 0 {
                return Err(ChildPeerError::Refused);
            }
            credential.map(|id| (body, id)).ok_or(ChildPeerError::Refused)
        }

        #[cfg(test)]
        mod tests {
            use super::*;
            use std::os::unix::process::CommandExt;
            use std::process::{Command, Stdio};
            use std::time::Duration;

            const FIXTURE: &str = "DATAFORGE_TEST_CHILD_PEER";

            #[test]
            fn credential_fixture_child() {
                if std::env::var_os(FIXTURE).is_none() {
                    return;
                }
                // This stdin is the owned private socket inherited by this test child.
                // SAFETY: the fixture owns descriptor 0 and does not use stdio for it.
                let socket = unsafe { UnixDatagram::from_raw_fd(0) };
                socket.set_read_timeout(Some(Duration::from_secs(15))).unwrap();
                let mut frame = [0; FRAME_LEN];
                assert_eq!(socket.recv(&mut frame).unwrap(), FRAME_LEN);
                assert_eq!(socket.send(&frame).unwrap(), FRAME_LEN);
                let mut next = [0; OWNER_COMMIT_LEN + 1];
                if socket.recv(&mut next).ok() == Some(OWNER_COMMIT_LEN) {
                    assert_eq!(socket.send(&next[..OWNER_COMMIT_LEN]).unwrap(), OWNER_COMMIT_LEN);
                    let _ = socket.recv(&mut [0]);
                }
            }

            fn spawn() -> (UnixDatagram, ManagedChild) {
                let (native, child_end) = UnixDatagram::pair().unwrap();
                ChildPeer::enable_credentials(&native).unwrap();
                (native, spawn_exact_test_child(child_end.into()))
            }

            fn spawn_exact_test_child(child_end: OwnedFd) -> ManagedChild {
                let (_, test_module) = module_path!().split_once("::").unwrap();
                let fixture = format!("{test_module}::credential_fixture_child");
                let mut command = Command::new(std::env::current_exe().unwrap());
                command.args(["--exact", fixture.as_str()]).env_clear().env(FIXTURE, "1")
                    .process_group(0).stdin(Stdio::from(child_end))
                    .stdout(Stdio::null()).stderr(Stdio::null());
                let child = command.spawn().unwrap();
                drop(command);
                ManagedChild::new(child).unwrap()
            }

            fn staged_owner_fixture(
                make_commit: impl FnOnce([u8; TAG_LEN]) -> [u8; OWNER_COMMIT_LEN],
            ) -> (ChildPeer, std::os::unix::net::UnixStream, OwnedFd) {
                use std::os::unix::net::UnixStream;
                let (native, child_end) = UnixDatagram::pair().unwrap();
                let tag = ChildScopeTag::new();
                let mut first = [0; FRAME_LEN];
                first[..MARKER.len()].copy_from_slice(MARKER);
                first[MARKER.len()..].copy_from_slice(&tag.0);
                // Stage harmless fixture inputs before enabling reverse credentials,
                // then transfer the only peer. No native send after enabling them.
                assert_eq!(native.send(&first).unwrap(), FRAME_LEN);
                assert_eq!(native.send(&make_commit(tag.0)).unwrap(), OWNER_COMMIT_LEN);
                ChildPeer::enable_credentials(&native).unwrap();
                let child = spawn_exact_test_child(child_end.into());
                let peer = ChildPeer::bind_staged(child, native, Instant::now() + Duration::from_secs(15), tag)
                    .unwrap();
                let (writer, reader) = UnixStream::pair().unwrap();
                (peer, writer, reader.into())
            }

            #[test]
            fn owner_commit_transport_requires_r1_and_is_single_use() {
                let cookie = NonZeroU64::new(7).unwrap(); // framing fixture, not an Owner identity
                let (mut peer, _writer, wake) = staged_owner_fixture(|tag| owner_commit_frame(tag, cookie));
                let cutoff = peer.cutoff;
                assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
                assert_eq!(peer.receive_with_source_loss(&wake).err(), Some(ChildPeerError::Refused));

                let (mut peer, _writer, wake) = staged_owner_fixture(|tag| owner_commit_frame(tag, cookie));
                let cutoff = peer.cutoff;
                assert!(peer.receive_with_source_loss(&wake).is_ok());
                assert!(peer.receive_owner_commit(&wake, cutoff, cookie).is_ok());
                assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
            }

            #[test]
            fn owner_commit_transport_rejects_wrong_reader_scope_and_marker() {
                let cookie = NonZeroU64::new(7).unwrap();
                for field in [0, OWNER_COMMIT_MARKER.len(), FRAME_LEN] {
                    let (mut peer, _writer, wake) = staged_owner_fixture(|tag| {
                        let mut frame = owner_commit_frame(tag, cookie);
                        frame[field] ^= 1;
                        frame
                    });
                    let cutoff = peer.cutoff;
                    assert!(peer.receive_with_source_loss(&wake).is_ok());
                    assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
                    assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
                }
            }

            #[test]
            fn owner_commit_transport_refuses_a_foreign_sender_on_the_exact_channel() {
                use std::os::unix::net::UnixStream;
                let (native, child_end) = UnixDatagram::pair().unwrap();
                // The fixture retains a second holder solely to exercise the same
                // valid datagram from the test process, not the retained child PID.
                let foreign_end = child_end.try_clone().unwrap();
                let tag = ChildScopeTag::new();
                let cookie = NonZeroU64::new(7).unwrap();
                let expected = owner_commit_frame(tag.0, cookie);
                let mut first = [0; FRAME_LEN];
                first[..MARKER.len()].copy_from_slice(MARKER);
                first[MARKER.len()..].copy_from_slice(&tag.0);
                assert_eq!(native.send(&first).unwrap(), FRAME_LEN);
                ChildPeer::enable_credentials(&native).unwrap();
                let child = spawn_exact_test_child(child_end.into());
                let cutoff = Instant::now() + Duration::from_secs(15);
                let mut peer = ChildPeer::bind_staged(child, native, cutoff, tag).unwrap();
                let (_writer, reader) = UnixStream::pair().unwrap();
                let wake: OwnedFd = reader.into();
                assert!(peer.receive_with_source_loss(&wake).is_ok());
                assert_eq!(foreign_end.send(&expected).unwrap(), OWNER_COMMIT_LEN);
                assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
                assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::Refused));
            }

            #[test]
            fn owner_commit_transport_uses_original_cutoff_and_loss_before_any_packet() {
                let cookie = NonZeroU64::new(7).unwrap();
                let (mut peer, writer, wake) = staged_owner_fixture(|tag| owner_commit_frame(tag, cookie));
                let cutoff = peer.cutoff;
                assert!(peer.receive_with_source_loss(&wake).is_ok());
                let control = peer.control.as_ref().unwrap();
                let mut queued = libc::pollfd { fd: control.as_raw_fd(), events: libc::POLLIN, revents: 0 };
                // SAFETY: the owned fixture control socket outlives the bounded poll.
                assert_eq!(unsafe { libc::poll(&mut queued, 1, 5_000) }, 1);
                assert_eq!(queued.revents, libc::POLLIN);
                drop(writer);
                assert_eq!(peer.receive_owner_commit(&wake, cutoff, cookie).err(), Some(ChildPeerError::SourceLost));
                let (unread, creds) = read_packet::<OWNER_COMMIT_LEN>(peer.control.as_ref().unwrap()).unwrap();
                assert_eq!(unread, owner_commit_frame(peer.tag, cookie));
                assert_eq!(creds.pid as u32, peer.child.process.id());

                let (mut peer, _writer, wake) = staged_owner_fixture(|tag| owner_commit_frame(tag, cookie));
                assert!(peer.receive_with_source_loss(&wake).is_ok());
                let original = Instant::now();
                peer.cutoff = original; // no wall-clock advance needed to test equality
                let longer = original + Duration::from_secs(30);
                assert_eq!(peer.receive_owner_commit(&wake, longer, cookie).err(), Some(ChildPeerError::Deadline));
                assert_eq!(peer.receive_owner_commit(&wake, longer, cookie).err(), Some(ChildPeerError::Refused));
            }

            fn reply(peer: &ChildPeer, tag: [u8; TAG_LEN]) {
                let mut frame = [0; FRAME_LEN];
                frame[..MARKER.len()].copy_from_slice(MARKER);
                frame[MARKER.len()..].copy_from_slice(&tag);
                assert_eq!(peer.control.as_ref().unwrap().send(&frame).unwrap(), FRAME_LEN);
            }

            #[test]
            fn exact_live_child_and_frame_are_accepted_once_transport_only() {
                let (native, child) = spawn();
                let mut peer = ChildPeer::bind(child, native, Instant::now() + Duration::from_secs(15)).unwrap();
                reply(&peer, peer.challenge());
                assert!(peer.receive_once().is_ok());
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
            }

            #[test]
            fn host_control_is_closed_before_cleanup_starts() {
                let (host, peer) = UnixDatagram::pair().unwrap();
                peer.set_nonblocking(true).unwrap();
                assert_eq!(peer.send(b"parked").unwrap(), 6);
                let mut entered = false;
                close_control_before_cleanup(Some(host), || {
                    entered = true;
                    assert!(peer.send(b"after-close").is_err());
                });
                assert!(entered);
            }

            #[test]
            fn source_loss_wakes_a_receipt_wait_with_a_silent_live_child() {
                use std::os::unix::net::UnixStream;
                let (native, child) = spawn();
                let mut peer = ChildPeer::bind(child, native, Instant::now() + Duration::from_secs(8)).unwrap();
                let (writer, reader) = UnixStream::pair().unwrap();
                let wake: OwnedFd = reader.into();
                let (entered, entry) = std::sync::mpsc::channel();
                let (completed, result) = std::sync::mpsc::channel();
                let waiter = std::thread::spawn(move || {
                    entered.send(()).unwrap();
                    let observed = peer.receive_with_source_loss(&wake);
                    let _ = completed.send((observed.err(), live(&peer.pidfd).unwrap()));
                });
                // The child has no request to echo and cannot produce a receipt.
                // Start the wait phase, then signal independently of child/control.
                let started = entry.recv_timeout(Duration::from_secs(3));
                drop(writer);
                let ended = result.recv_timeout(Duration::from_secs(3));
                waiter.join().unwrap();
                assert_eq!(started, Ok(()));
                assert_eq!(ended, Ok((Some(ChildPeerError::SourceLost), true)));
            }

            #[test]
            fn source_loss_does_not_read_an_already_queued_exact_receipt() {
                use std::os::unix::net::UnixStream;
                let (native, child) = spawn();
                let mut peer = ChildPeer::bind(child, native, Instant::now() + Duration::from_secs(15)).unwrap();
                reply(&peer, peer.challenge());
                let mut control = libc::pollfd { fd: peer.control.as_ref().unwrap().as_raw_fd(), events: libc::POLLIN, revents: 0 };
                // SAFETY: peer owns the watched datagram endpoint.
                assert_eq!(unsafe { libc::poll(&mut control, 1, 5000) }, 1);
                assert_eq!(control.revents, libc::POLLIN);

                let (writer, reader) = UnixStream::pair().unwrap();
                let wake: OwnedFd = reader.into();
                drop(writer);
                assert_eq!(peer.receive_with_source_loss(&wake).err(), Some(ChildPeerError::SourceLost));
                let (frame, cred) = read_packet::<FRAME_LEN>(peer.control.as_ref().unwrap()).unwrap();
                assert_eq!(&frame[..MARKER.len()], MARKER);
                assert_eq!(frame[MARKER.len()..], peer.challenge());
                assert_eq!(cred.pid as u32, peer.child.process.id());
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
            }

            #[test]
            fn exact_bytes_from_another_live_child_do_not_match() {
                let (native, expected) = spawn();
                let (foreign_control, foreign_child) = spawn();
                let cutoff = Instant::now() + Duration::from_secs(15);
                let _other = ChildPeer::bind(foreign_child, native, cutoff).unwrap();
                let mut peer = ChildPeer::bind(expected, foreign_control, cutoff).unwrap();
                reply(&peer, peer.challenge()); // foreign child echoes the exact same fresh bytes
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
            }

            #[test]
            fn correct_child_cannot_reuse_a_different_scope_tag() {
                let (native, child) = spawn();
                let mut peer = ChildPeer::bind(child, native, Instant::now() + Duration::from_secs(15)).unwrap();
                let mut foreign = peer.challenge();
                foreign[0] ^= 1;
                reply(&peer, foreign);
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
            }

            fn count_own_pidfds() -> usize {
                let pid = std::process::id().to_string();
                // SAFETY: gettid only reports the currently running kernel thread.
                let tid = unsafe { libc::syscall(libc::SYS_gettid) }.to_string();
                std::fs::read_dir("/proc/self/fdinfo").unwrap().filter_map(Result::ok)
                    .filter_map(|entry| std::fs::read_to_string(entry.path()).ok())
                    .filter(|info| info.lines().filter_map(|line| line.strip_prefix("Pid:"))
                        .any(|value| value.trim() == pid || value.trim() == tid))
                    .count()
            }

            #[test]
            fn unexpected_kernel_pidfd_records_are_closed_before_refusal() {
                // Linux x86_64 SO_PASSPIDFD and SO_PASSPIDFD_THREAD.
                for option in [76, 86] {
                    let (native, sender) = UnixDatagram::pair().unwrap();
                    ChildPeer::enable_credentials(&native).unwrap();
                    let yes: libc::c_int = 1;
                    // SAFETY: both the borrowed socket and value are live.
                    let status = unsafe { libc::setsockopt(native.as_raw_fd(), libc::SOL_SOCKET,
                        option, (&yes as *const libc::c_int).cast(), size_of::<libc::c_int>() as _) };
                    if status != 0 {
                        let error = io::Error::last_os_error();
                        assert!(matches!(error.raw_os_error(), Some(libc::ENOPROTOOPT) | Some(libc::EINVAL)),
                                "unexpected kernel option error: {error}");
                        eprintln!("kernel option {option} unavailable; pidfd fixture omitted");
                        continue;
                    }
                    let before = count_own_pidfds();
                    assert_eq!(sender.send(&[0; FRAME_LEN]).unwrap(), FRAME_LEN);
                    assert_eq!(read_packet::<FRAME_LEN>(&native).err(), Some(ChildPeerError::Refused));
                    assert_eq!(count_own_pidfds(), before);
                }
            }

            #[test]
            fn no_retry_or_receipt_when_the_original_cutoff_has_elapsed() {
                let (native, child) = spawn();
                let mut peer = ChildPeer::bind(child, native, Instant::now() + Duration::from_secs(15)).unwrap();
                // Deterministically model an already elapsed original cutoff, without
                // waiting on wall-clock scheduling or refreshing that cutoff.
                peer.cutoff = Instant::now();
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Deadline));
                assert_eq!(peer.receive_once().err(), Some(ChildPeerError::Refused));
            }
        }
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    pub(crate) mod child_image {
        //! Private Linux x86_64 one-shot observation of the retained child's image.
        //! No packaged manifest verifier, launch wiring or Owner authority lives here.

        use sha2::{Digest, Sha256};
        use std::collections::BTreeSet;
        use std::ffi::CString;
        use std::fs::File;
        use std::io::Read;
        use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
        use std::os::unix::fs::{FileExt, MetadataExt};
        use std::time::Instant;

        const PROC_SUPER_MAGIC: libc::c_long = 0x9fa0;
        const MAX_IMAGE_BYTES: u64 = 256 * 1024 * 1024;

        #[derive(Debug, PartialEq, Eq)]
        pub(crate) enum ImageError { Deadline, Liveness, Mismatch, Io }

        #[derive(PartialEq, Eq)]
        struct Identity {
            device: u64, inode: u64, size: u64, mode: u32, uid: u32, gid: u32, links: u64,
            changed: (i64, i64), modified: (i64, i64),
        }

        fn identity(file: &File) -> Result<Identity, ImageError> {
            regular_identity(file, true)
        }

        fn regular_identity(file: &File, require_executable_bit: bool) -> Result<Identity, ImageError> {
            let m = file.metadata().map_err(|_| ImageError::Io)?;
            let mode = m.mode();
            if !m.is_file() || m.nlink() == 0 || m.size() == 0 || m.size() > MAX_IMAGE_BYTES
                || (require_executable_bit && mode & 0o111 == 0) || mode & 0o6000 != 0
            {
                return Err(ImageError::Mismatch);
            }
            Ok(Identity { device: m.dev(), inode: m.ino(), size: m.size(), mode,
                uid: m.uid(), gid: m.gid(), links: m.nlink(),
                changed: (m.ctime(), m.ctime_nsec()), modified: (m.mtime(), m.mtime_nsec()) })
        }

        /// The future caller must supply a file and digest from an independently
        /// approved installer manifest. This type pins/checks them, not approves them.
        pub(crate) struct PinnedExecutable { file: File, id: Identity, digest: [u8; 32], cutoff: Instant }

        impl PinnedExecutable {
            pub(crate) fn pin(file: File, digest: [u8; 32], cutoff: Instant) -> Result<Self, ImageError> {
                let id = identity(&file)?;
                verify_digest(&file, &id, &digest, cutoff)?;
                Ok(Self { file, id, digest, cutoff })
            }
        }

        /// This observation has no public constructor, serialization or conversion
        /// to the private loader arm, transport admission, or Ready.
        pub(crate) struct MatchedExecutable(());

        fn before(cutoff: Instant) -> Result<(), ImageError> {
            if Instant::now() >= cutoff { Err(ImageError::Deadline) } else { Ok(()) }
        }

        fn verify_digest(file: &File, id: &Identity, expected: &[u8; 32], cutoff: Instant) -> Result<(), ImageError> {
            verify_regular_digest(file, id, expected, cutoff, true)
        }

        fn verify_regular_digest(
            file: &File, id: &Identity, expected: &[u8; 32], cutoff: Instant, require_executable_bit: bool,
        ) -> Result<(), ImageError> {
            let mut sha = Sha256::new();
            let mut offset = 0_u64;
            let mut buffer = [0_u8; 32 * 1024];
            while offset < id.size {
                before(cutoff)?;
                let want = (id.size - offset).min(buffer.len() as u64) as usize;
                let n = file.read_at(&mut buffer[..want], offset).map_err(|_| ImageError::Io)?;
                if n == 0 { return Err(ImageError::Mismatch); }
                sha.update(&buffer[..n]);
                offset += n as u64;
            }
            let got: [u8; 32] = sha.finalize().into();
            if &got != expected || &regular_identity(file, require_executable_bit)? != id { return Err(ImageError::Mismatch); }
            before(cutoff)
        }

        fn proc_root() -> Result<File, ImageError> {
            let dir = File::open("/proc").map_err(|_| ImageError::Io)?;
            // SAFETY: valid borrowed directory and correctly sized statfs storage.
            let mut stats: libc::statfs = unsafe { std::mem::zeroed() };
            if unsafe { libc::fstatfs(dir.as_raw_fd(), &mut stats) } != 0 || stats.f_type != PROC_SUPER_MAGIC {
                return Err(ImageError::Io);
            }
            Ok(dir)
        }

        fn open_proc(root: &File, name: String) -> Result<File, ImageError> {
            let path = CString::new(name).map_err(|_| ImageError::Io)?;
            // SAFETY: all names are composed solely of fixed proc suffixes and
            // kernel identities. The scoped proc root and name live through openat.
            let raw = unsafe { libc::openat(root.as_raw_fd(), path.as_ptr(),
                                          libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC) };
            if raw < 0 { return Err(ImageError::Liveness); }
            // SAFETY: successful openat transfers a fresh owned descriptor.
            Ok(unsafe { File::from_raw_fd(raw) })
        }

        fn mapped_pid(root: &File, pidfd: &OwnedFd, child_pid: u32) -> Result<u32, ImageError> {
            let mut info = String::new();
            open_proc(root, format!("self/fdinfo/{}", pidfd.as_raw_fd()))?.take(4096)
                .read_to_string(&mut info).map_err(|_| ImageError::Io)?;
            let pid = info.lines().find_map(|s| s.strip_prefix("Pid:"))
                .and_then(|s| s.trim().parse::<u32>().ok()).filter(|p| *p > 0)
                .ok_or(ImageError::Liveness)?;
            let namespace = info.lines().find_map(|s| s.strip_prefix("NSpid:")).ok_or(ImageError::Liveness)?;
            let mut ids = namespace.split_whitespace().peekable();
            if ids.peek().and_then(|s| s.parse::<u32>().ok()) != Some(pid)
                || ids.last().and_then(|s| s.parse::<u32>().ok()) != Some(child_pid)
            {
                return Err(ImageError::Liveness);
            }
            Ok(pid)
        }

        fn live(pidfd: &OwnedFd) -> Result<(), ImageError> {
            let mut poll = libc::pollfd { fd: pidfd.as_raw_fd(), events: libc::POLLIN, revents: 0 };
            // SAFETY: retained owned FD and properly sized pollfd for a zero-wait poll.
            match unsafe { libc::poll(&mut poll, 1, 0) } {
                0 => Ok(()),
                n if n > 0 => Err(ImageError::Liveness),
                _ => Err(ImageError::Io),
            }
        }

        /// This must be called with the existing native-retained pidfd and Child PID,
        /// not identifiers supplied by a peer. The earlier cutoff always wins.
        /// Reads check the cutoff between operations, not a guarantee of interrupting
        /// a blocked filesystem syscall.
        // Neither a parsed map nor a caller's filename/PID can create this. The
        // installer authority must open and retain the approved immutable runtime
        // members (including the system ELF loader) in their protected mount/root,
        // and bind those handles/digests to this launch before the sole FD transfer.
        // This module does not issue that authority or change the filesystem.
        pub(super) struct ProtectedFrozenRuntime {
            interpreter: RuntimeMember,
            libraries: Vec<RuntimeMember>,
            cutoff: Instant,
        }

        struct RuntimeMember {
            file: File,
            original: Identity,
            sha256: [u8; 32],
        }

        impl ProtectedFrozenRuntime {
            pub(super) fn cutoff(&self) -> Instant { self.cutoff }

            fn expected_files(&self, main: &PinnedExecutable, cutoff: Instant)
                -> Result<BTreeSet<MapFile>, ImageError>
            {
                if self.libraries.len() >= MAX_LIBRARY_COUNT {
                    return Err(ImageError::Mismatch);
                }
                before(cutoff)?;
                require_protected_read_fd(&main.file, &main.id)?;
                let mut files = BTreeSet::from([map_file(&main.id)]);
                let mut bytes = 0_u64;
                for lib in std::iter::once(&self.interpreter).chain(self.libraries.iter()) {
                    before(cutoff)?;
                    bytes = bytes.checked_add(lib.original.size).filter(|&n| n <= MAX_IMAGE_BYTES)
                        .ok_or(ImageError::Mismatch)?;
                    require_protected_read_fd(&lib.file, &lib.original)?;
                    if regular_identity(&lib.file, false)? != lib.original || !files.insert(map_file(&lib.original)) {
                        return Err(ImageError::Mismatch);
                    }
                    // The proc map gives inode/dev, not verified content. Check the
                    // original digest positionally on exactly the retained library.
                    verify_regular_digest(&lib.file, &lib.original, &lib.sha256, cutoff, false)?;
                }
                before(cutoff)?;
                Ok(files)
            }

            fn unchanged(&self, cutoff: Instant) -> Result<(), ImageError> {
                for lib in std::iter::once(&self.interpreter).chain(self.libraries.iter()) {
                    before(cutoff)?;
                    if regular_identity(&lib.file, false)? != lib.original {
                        return Err(ImageError::Mismatch);
                    }
                }
                before(cutoff)
            }
        }

        fn require_protected_read_fd(file: &File, original: &Identity) -> Result<(), ImageError> {
            // This narrows the Linux pilot to root-owned, non-group/world-writable
            // single-link executable objects. Mode flags alone do not approve a
            // file, parent directory, mount namespace, or loader policy.
            if original.uid != 0 || original.links != 1 || original.mode & 0o7022 != 0 {
                return Err(ImageError::Mismatch);
            }
            // SAFETY: these are read-only flag queries on the borrowed live FD.
            let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
            let fd_flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) };
            if flags < 0 || fd_flags < 0 || flags & libc::O_PATH != 0
                || flags & libc::O_ACCMODE != libc::O_RDONLY || fd_flags & libc::FD_CLOEXEC == 0
            {
                return Err(ImageError::Mismatch);
            }
            Ok(())
        }

        const MAX_LIBRARY_COUNT: usize = 128;
        const MAX_MAPS_BYTES: usize = 1 << 20;
        const MAX_MAPS_LINES: usize = 8192;
        type MapFile = (u32, u32, u64);

        fn map_file(id: &Identity) -> MapFile {
            (libc::major(id.device), libc::minor(id.device), id.inode)
        }

        fn read_executable_maps(root: &File, pid: u32, cutoff: Instant) -> Result<BTreeSet<MapFile>, ImageError> {
            before(cutoff)?;
            let mut maps = String::new();
            open_proc(root, format!("{pid}/maps"))?.take((MAX_MAPS_BYTES + 1) as u64)
                .read_to_string(&mut maps).map_err(|_| ImageError::Io)?;
            before(cutoff)?;
            let observed = executable_maps(&maps)?;
            before(cutoff)?;
            Ok(observed)
        }

        fn executable_maps(maps: &str) -> Result<BTreeSet<MapFile>, ImageError> {
            if maps.len() > MAX_MAPS_BYTES || !maps.ends_with('\n') {
                return Err(ImageError::Mismatch);
            }
            let mut observed = BTreeSet::new();
            for (i, line) in maps.lines().enumerate() {
                if i >= MAX_MAPS_LINES { return Err(ImageError::Mismatch); }
                let mut fields = line.split_ascii_whitespace();
                fields.next().ok_or(ImageError::Mismatch)?; // address range not authority
                let perms = fields.next().ok_or(ImageError::Mismatch)?.as_bytes();
                let &[(b'r' | b'-'), w @ (b'w' | b'-'), x @ (b'x' | b'-'), share @ (b's' | b'p')] = perms
                    else { return Err(ImageError::Mismatch); };
                if x != b'x' { continue; }
                if w != b'-' || share != b'p' { return Err(ImageError::Mismatch); }
                let offset = fields.next().and_then(|s| u64::from_str_radix(s, 16).ok())
                    .ok_or(ImageError::Mismatch)?;
                let (major, minor) = fields.next().and_then(|s| s.split_once(':'))
                    .ok_or(ImageError::Mismatch)?;
                let major = u32::from_str_radix(major, 16).map_err(|_| ImageError::Mismatch)?;
                let minor = u32::from_str_radix(minor, 16).map_err(|_| ImageError::Mismatch)?;
                let ino = fields.next().and_then(|s| s.parse::<u64>().ok()).ok_or(ImageError::Mismatch)?;
                let label = fields.next();
                if ino == 0 {
                    // Only exact Linux kernel-provided stubs, not unnamed/JIT maps.
                    if (major, minor, offset) != (0, 0, 0)
                        || !matches!(label, Some("[vdso]" | "[vsyscall]")) || fields.next().is_some()
                    {
                        return Err(ImageError::Mismatch);
                    }
                } else {
                    observed.insert((major, minor, ino));
                    if observed.len() > MAX_LIBRARY_COUNT + 1 {
                        return Err(ImageError::Mismatch);
                    }
                }
            }
            if observed.is_empty() { return Err(ImageError::Mismatch); }
            Ok(observed)
        }

        pub(super) fn observe(
            expected: PinnedExecutable, pidfd: &OwnedFd, child_pid: u32, cutoff: Instant,
        ) -> Result<MatchedExecutable, ImageError> {
            observe_impl(expected, pidfd, child_pid, cutoff, None)
        }

        pub(super) fn observe_frozen_runtime(
            expected: PinnedExecutable, pidfd: &OwnedFd, child_pid: u32, cutoff: Instant,
            approved: &ProtectedFrozenRuntime,
        ) -> Result<MatchedExecutable, ImageError> {
            observe_impl(expected, pidfd, child_pid, cutoff.min(approved.cutoff), Some(approved))
        }

        fn observe_impl(
            expected: PinnedExecutable, pidfd: &OwnedFd, child_pid: u32, cutoff: Instant,
            runtime: Option<&ProtectedFrozenRuntime>,
        ) -> Result<MatchedExecutable, ImageError> {
            let cutoff = cutoff.min(expected.cutoff);
            before(cutoff)?;
            live(pidfd)?;
            let root = proc_root()?;
            let pid = mapped_pid(&root, pidfd, child_pid)?;
            let running = open_proc(&root, format!("{pid}/exe"))?;
            if identity(&expected.file)? != expected.id || identity(&running)? != expected.id {
                return Err(ImageError::Mismatch);
            }
            let approved_maps = runtime.map(|policy| policy.expected_files(&expected, cutoff)).transpose()?;
            if let Some(ref approved) = approved_maps {
                if &read_executable_maps(&root, pid, cutoff)? != approved { return Err(ImageError::Mismatch); }
            }
            verify_digest(&running, &expected.id, &expected.digest, cutoff)?;
            live(pidfd)?;
            if mapped_pid(&root, pidfd, child_pid)? != pid
                || identity(&open_proc(&root, format!("{pid}/exe"))?)? != expected.id
                || identity(&expected.file)? != expected.id
            {
                return Err(ImageError::Mismatch);
            }
            if let (Some(approved), Some(runtime)) = (approved_maps, runtime) {
                if read_executable_maps(&root, pid, cutoff)? != approved { return Err(ImageError::Mismatch); }
                runtime.unchanged(cutoff)?;
                if identity(&open_proc(&root, format!("{pid}/exe"))?)? != expected.id
                    || identity(&expected.file)? != expected.id
                { return Err(ImageError::Mismatch); }
            }
            live(pidfd)?;
            before(cutoff)?;
            // Not historical executable identity at reply time, installed signature,
            // complete loaded resources or confinement of future exec transitions.
            Ok(MatchedExecutable(()))
        }

        #[cfg(test)]
        mod tests {
            use super::*;

            #[test]
            fn frozen_runtime_maps_require_exact_non_writable_file_ids_not_pathnames() {
                let entries = concat!(
                    "1000-2000 r-xp 00000000 08:02 101 /protected/frozen/dataforge-sidecar\n",
                    "2000-3000 r-xp 00000000 08:02 102 /protected/ld-linux-x86-64.so.2\n",
                    "3000-4000 rw-p 00000000 00:00 0 [stack]\n",
                    "4000-5000 r-xp 00000000 00:00 0 [vdso]\n",
                );
                let required = BTreeSet::from([(8, 2, 101), (8, 2, 102)]);
                assert_eq!(executable_maps(entries), Ok(required.clone()));
                let unlisted = format!("{entries}5000-6000 r-xp 00000000 08:02 104 /protected/foreign.so\n");
                assert_ne!(executable_maps(&unlisted), Ok(required.clone()));
                let same_name_other_inode = entries.replace("08:02 102", "08:02 103");
                assert_ne!(executable_maps(&same_name_other_inode), Ok(required));
                let writable_text = entries.replace("r-xp 00000000 08:02 102", "rwxp 00000000 08:02 102");
                assert_eq!(executable_maps(&writable_text), Err(ImageError::Mismatch));
                let anon = entries.replace("08:02 102 /protected/ld-linux-x86-64.so.2", "00:00 0 [anon:JIT]");
                assert_eq!(executable_maps(&anon), Err(ImageError::Mismatch));
                assert_eq!(executable_maps(entries.trim_end()), Err(ImageError::Mismatch));
            }

            use std::process::{Child, Command, Stdio};
            use std::time::Duration;

            struct Fixture(Child);
            impl Drop for Fixture {
                fn drop(&mut self) { let _ = self.0.kill(); let _ = self.0.wait(); }
            }

            fn direct_child() -> (Fixture, OwnedFd) {
                let child = Fixture(Command::new("/bin/sleep").arg("15").env_clear()
                    .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn().unwrap());
                // SAFETY: fixture owns the direct, still unreaped child.
                let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, child.0.id() as libc::pid_t, 0) };
                assert!(fd >= 0);
                (child, unsafe { OwnedFd::from_raw_fd(fd as libc::c_int) })
            }

            fn pin(path: &str, at: Instant) -> PinnedExecutable {
                // Test-only self-derived hash; not a packaged provenance stand-in.
                let digest: [u8; 32] = Sha256::digest(std::fs::read(path).unwrap()).into();
                PinnedExecutable::pin(File::open(path).unwrap(), digest, at).unwrap()
            }

            fn cutoff() -> Instant { Instant::now() + Duration::from_secs(5) }

            #[test]
            fn direct_live_child_matches_its_exact_pinned_image() {
                let (child, fd) = direct_child();
                let at = cutoff();
                assert!(observe(pin("/bin/sleep", at), &fd, child.0.id(), at).is_ok());
            }

            #[test]
            fn other_image_or_other_child_id_is_refused() {
                let (child, fd) = direct_child();
                let (other, _other_fd) = direct_child();
                let at = cutoff();
                assert_eq!(observe(pin("/bin/true", at), &fd, child.0.id(), at).err(), Some(ImageError::Mismatch));
                assert_eq!(observe(pin("/bin/sleep", at), &fd, other.0.id(), at).err(), Some(ImageError::Liveness));
            }

            #[test]
            fn mismatched_digest_earliest_cutoff_and_reaped_child_are_rejected() {
                let (mut child, fd) = direct_child();
                let at = cutoff();
                assert_eq!(PinnedExecutable::pin(File::open("/bin/sleep").unwrap(), [0; 32], at).err(),
                            Some(ImageError::Mismatch));
                assert_eq!(observe(pin("/bin/sleep", at), &fd, child.0.id(), Instant::now()).err(),
                            Some(ImageError::Deadline));
                let id = child.0.id();
                child.0.kill().unwrap();
                child.0.wait().unwrap();
                assert_eq!(observe(pin("/bin/sleep", at), &fd, id, at).err(), Some(ImageError::Liveness));
            }
        }
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    mod bootstrap_fd {
        //! Child-only inheritance mechanics for an independently approved installed
        //! frozen bootstrap. The reserved numeric descriptor is not authentication.
        //! No production issuer/caller and no implicit launch via ordinary stdio.
        use super::child_peer::{ChildPeer, ChildScopeTag};
        use crate::ManagedChild;
        use std::ffi::CString;
        use std::fs::File;
        use std::io;
        use std::mem::size_of;
        use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::fs::{FileExt, MetadataExt};
        use std::os::unix::net::UnixDatagram;
        use std::os::unix::process::CommandExt;
        use std::path::PathBuf;
        use std::process::{Command, Stdio};
        use std::time::Instant;

        /// Fixed locator for the separately approved, final frozen entry. The
        /// launcher does not scan descriptors, pass an FD through env/argv, or
        /// overwrite a descriptor the parent already owns.
        const BOOTSTRAP_CONTROL_FD: libc::c_int = 198;
        const CLOSE_RANGE_CLOEXEC: libc::c_uint = 1 << 2;
        const EMPTY_PATH: &[u8] = b"\0";
        const FROZEN_ROLE_SELECTOR: &[u8] = b"--stock-frozen-owner\0";

        /// No constructor from a path, caller Command, fixture, or fd number. The
        /// future installed launcher authority must build exactly the reviewed fixed
        /// packaged role, hold its verified deployment root and executable through
        /// bootloader re-exec, and bind the enrolled original Owner session. It must
        /// approve the two-stage Linux onedir executable/loader (no intervening
        /// child spawn). This capability isn't issued here.
        pub(super) struct ApprovedFrozenCommand {
            executable: File,
            _retained_install_root: File,
            installed_name: PathBuf,
            original_cutoff: Instant,
        }

        struct RetainedInstall {
            _entry: File,
            _root: File,
            cutoff: Instant,
        }

        /// Holds the exact child and approved deployment while the bootloader
        /// restarts. An abandoned result never hands the child to another reaper.
        pub(super) struct LaunchedFrozenChild {
            child: Option<ManagedChild>,
            installation: Option<RetainedInstall>,
        }

        impl Drop for LaunchedFrozenChild {
            fn drop(&mut self) {
                if let Some(mut child) = self.child.take() { child.terminate(); }
            }
        }

        pub(super) struct BoundFrozenChild {
            _peer: ChildPeer,
            _installation: RetainedInstall,
        }

        impl LaunchedFrozenChild {
            /// Future caller must be the exact prepared offer owner which already
            /// staged the tag/credentials and consumed the corresponding peer.
            /// Neither this object nor the numeric child slot vouches for Owner.
            pub(super) fn bind(
                mut self, native: UnixDatagram, tag: ChildScopeTag, arm_by: Instant,
            ) -> io::Result<BoundFrozenChild> {
                let installation = self.installation.take().ok_or_else(denied)?;
                let child = self.child.take().ok_or_else(denied)?;
                let peer = ChildPeer::bind_staged(child, native, arm_by.min(installation.cutoff), tag)
                    .map_err(|_| denied())?;
                Ok(BoundFrozenChild { _peer: peer, _installation: installation })
            }
        }

        /// Close only the offered peer on any refusal. Hold the exact retained child
        /// and runtime file/root through binding; no ACK, Owner arm or cutoff renewal.
        pub(super) fn launch_with_bootstrap_control(
            approved: Option<ApprovedFrozenCommand>, peer: OwnedFd,
        ) -> io::Result<LaunchedFrozenChild> {
            let ApprovedFrozenCommand {
                executable, _retained_install_root, installed_name, original_cutoff,
            } = approved.ok_or_else(denied)?;
            if Instant::now() >= original_cutoff || !installed_name.is_absolute() {
                return Err(denied());
            }
            let argv0 = CString::new(installed_name.as_os_str().as_bytes()).map_err(|_| denied())?;
            check_retained_elf(&executable)?;
            let locked = reserve_exact(anonymous_control(peer)?, BOOTSTRAP_CONTROL_FD)?;
            if Instant::now() >= original_cutoff { return Err(denied()); }

            // std owns the fork/error pipe/child handle. The child hook below
            // always execs the held ELF descriptor or returns an error; it never
            // falls through to this non-executable placeholder or PATH/shell.
            let mut command = Command::new("/dev/null");
            command.env_clear().stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
            command.process_group(0); // retain existing native managed-child cleanup semantics
            let fd = locked.as_raw_fd();
            let image_fd = executable.as_raw_fd();
            // SAFETY: both exact owned FDs and argv0 outlive spawn (no fd reuse).
            // The child hook uses only Linux syscalls and returns OS errors. In
            // particular, preserve the std spawn error pipe until exec by marking
            // CLOEXEC, not closing descriptors before the error can be reported.
            unsafe {
                command.pre_exec(move || {
                    mark_only_control_inheritable(fd)?;
                    exec_held_elf(image_fd, &argv0)
                });
            }
            let child = command.spawn();
            drop(command);
            drop(locked); // sole parent copy of peer, even when spawn failed
            let child = child?;
            let mut managed = ManagedChild::new(child).map_err(|_| denied())?;
            if Instant::now() >= original_cutoff {
                // Use the existing exact managed child cleanup, not a second reaper.
                managed.terminate();
                return Err(denied());
            }
            Ok(LaunchedFrozenChild {
                child: Some(managed),
                installation: Some(RetainedInstall {
                    _entry: executable, _root: _retained_install_root, cutoff: original_cutoff,
                }),
            })
        }

        fn denied() -> io::Error { io::Error::from(io::ErrorKind::PermissionDenied) }

        fn check_retained_elf(file: &File) -> io::Result<()> {
            let meta = file.metadata()?;
            // An executable format guard, not authenticity or root custody.
            if !meta.is_file() || meta.nlink() != 1 || meta.uid() != 0 || meta.mode() & 0o111 == 0
                || meta.mode() & 0o7022 != 0
            {
                return Err(denied());
            }
            // SAFETY: flag queries on the borrowed executable FD.
            let status = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
            let fd_flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) };
            if status < 0 || status & libc::O_ACCMODE != libc::O_RDONLY || fd_flags < 0
                || fd_flags & libc::FD_CLOEXEC == 0 || status & libc::O_PATH != 0
            {
                return Err(denied());
            }
            let mut hdr = [0_u8; 20];
            file.read_exact_at(&mut hdr, 0)?;
            if &hdr[..7] != b"\x7fELF\x02\x01\x01"
                || !matches!(u16::from_le_bytes([hdr[16], hdr[17]]), 2 | 3) // ET_EXEC or ET_DYN
                || u16::from_le_bytes([hdr[18], hdr[19]]) != 62 // EM_X86_64
            {
                return Err(denied());
            }
            Ok(())
        }

        fn exec_held_elf(fd: libc::c_int, argv0: &CString) -> io::Result<()> {
            // The exact installed argv0 and fixed role are selectors only; authority
            // still requires the protected deployment and authenticated peer.
            let argv = [argv0.as_ptr(), FROZEN_ROLE_SELECTOR.as_ptr().cast(), std::ptr::null()];
            let envp = [std::ptr::null::<libc::c_char>()];
            // SAFETY: owned live ELF descriptor, NUL-terminated fixed strings and
            // pointer arrays. Success replaces this process; any return rejects.
            unsafe {
                libc::syscall(libc::SYS_execveat, fd, EMPTY_PATH.as_ptr(), argv.as_ptr(),
                              envp.as_ptr(), libc::AT_EMPTY_PATH);
            }
            Err(io::Error::last_os_error())
        }

        fn anonymous_control(peer: OwnedFd) -> io::Result<OwnedFd> {
            let socket = UnixDatagram::from(peer);
            let fd = socket.as_raw_fd();
            // SAFETY: borrowed live descriptor and exactly sized output for SO_TYPE.
            let mut kind = 0 as libc::c_int;
            let expected = size_of::<libc::c_int>() as libc::socklen_t;
            let mut len = expected;
            if unsafe {
                libc::getsockopt(fd, libc::SOL_SOCKET, libc::SO_TYPE, (&mut kind as *mut libc::c_int).cast(), &mut len)
            } != 0 || len != expected || kind != libc::SOCK_DGRAM
                || !socket.local_addr()?.is_unnamed() || !socket.peer_addr()?.is_unnamed()
            {
                return Err(denied());
            }
            socket.set_nonblocking(true)?;
            Ok(socket.into())
        }

        fn reserve_exact(peer: OwnedFd, slot: libc::c_int) -> io::Result<OwnedFd> {
            let source = peer.as_raw_fd();
            // SAFETY: only inspect descriptor flags on the owned fd.
            let source_flags = unsafe { libc::fcntl(source, libc::F_GETFD) };
            if slot < 3 || source_flags < 0 || source_flags & libc::FD_CLOEXEC == 0 {
                return Err(denied());
            }
            if source == slot { return Ok(peer); }

            // SAFETY: F_DUPFD_CLOEXEC never overwrites an existing descriptor.
            // It returns the lowest free index >= slot. A reservation at any
            // other index is closed along with the original, never an incumbent.
            let reserved = unsafe { libc::fcntl(source, libc::F_DUPFD_CLOEXEC, slot) };
            if reserved < 0 { return Err(io::Error::last_os_error()); }
            // SAFETY: successful fcntl transferred the fresh descriptor.
            let reserved = unsafe { OwnedFd::from_raw_fd(reserved) };
            if reserved.as_raw_fd() != slot { return Err(denied()); }
            drop(peer);
            Ok(reserved)
        }

        /// Called only after fork in the approved command's pre-exec child. Global
        /// parent flags stay unchanged; no ambient unrelated non-stdio descriptor
        /// survives exec. Unsupported or denied close_range fails without fallback.
        /// The final authenticated frozen entry must restore CLOEXEC on this one
        /// endpoint before any further subprocesses; that entry remains unwired.
        fn mark_only_control_inheritable(fd: libc::c_int) -> io::Result<()> {
            // SAFETY: child-only flag changes; no closes and no buffer references.
            if unsafe { libc::syscall(libc::SYS_close_range, 3_u32, u32::MAX, CLOSE_RANGE_CLOEXEC) } != 0 {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: fd is the single live reserved peer in this child.
            if unsafe { libc::fcntl(fd, libc::F_SETFD, 0) } != 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        }

        #[cfg(test)]
        mod tests {
            use super::*;

            #[test]
            fn no_provider_closes_exact_socket_peer_without_invoking_a_command() {
                let (retained, offered) = UnixDatagram::pair().unwrap();
                assert!(matches!(
                    launch_with_bootstrap_control(None, offered.into()),
                    Err(error) if error.kind() == io::ErrorKind::PermissionDenied
                ));
                assert_eq!(retained.send(b"non-authoritative").unwrap_err().kind(),
                           io::ErrorKind::ConnectionRefused);
            }

            #[test]
            fn reservation_preserves_existing_slot_and_keeps_parent_cloexec() {
                let (actual, offered) = UnixDatagram::pair().unwrap();
                let kept = anonymous_control(offered.into()).unwrap();
                let slot = kept.as_raw_fd();
                let kept = reserve_exact(kept, slot).unwrap();
                let flags = unsafe { libc::fcntl(kept.as_raw_fd(), libc::F_GETFD) };
                assert!(flags >= 0 && flags & libc::FD_CLOEXEC != 0);

                let (foreign, foreign_offered) = UnixDatagram::pair().unwrap();
                assert!(matches!(reserve_exact(foreign_offered.into(), slot), Err(error)
                                 if error.kind() == io::ErrorKind::PermissionDenied));
                assert_eq!(foreign.send(b"already closed").unwrap_err().kind(),
                           io::ErrorKind::ConnectionRefused);
                let kept = UnixDatagram::from(kept);
                assert_eq!(kept.send(b"retained").unwrap(), 8);
                let mut data = [0; 8];
                assert_eq!(actual.recv(&mut data).unwrap(), 8);
                assert_eq!(&data, b"retained");
            }
        }
    }

    mod bootstrap {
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
    }

    #[path = "bootstrap.rs"]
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

    // This fixture needs a real disposable Linux display, never the default runner.
    #[cfg(all(test, target_os = "linux", target_arch = "x86_64"))]
    mod wry_qa {
        //! Opt-in Linux QA using real Wry, an inert page and no production entry point.
        //!
        //! Normal CI compiles but ignores this test. Run the exact ignored test from a
        //! matching CI-built test binary in a disposable non-root Linux x64 Xvfb/D-Bus
        //! session with fresh HOME/XDG paths, no network, and an outer 45-second timeout.
        //! Never build inside the display container or disable WebKit sandboxing.
        //! This proves pre-attach native descriptor loss, not Python/Owner or Quit.

        use super::super::{
            lifecycle, local_document, Adoption, AuthenticatedNativeSource, BindingIdentity,
            ChannelIdentity, ExactNativeSource, LoadReceiptIdentity, LoopIdentity, RegistrarIdentity,
            Registry,
        };
        use super::{begin, LeaseLoss, LossState, NativeLease, VerifiedLoaderArm};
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
    }
}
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
