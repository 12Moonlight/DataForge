//! Default-off descriptor handoff, not a transport launcher or peer authenticator.
//! The future native bootstrap must independently authenticate the original Owner
//! loop and attest its exact, successfully armed Python reader. No production
//! issuer exists here for the verified arm; queued bytes and booleans don't count.

use super::*;
use std::os::fd::OwnedFd;
use std::sync::atomic::AtomicBool;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub(crate) mod offer_transport {
    //! Unnamed, linear transport for the outbound loader descriptor only.
    //! This does not spawn/authenticate a child or read an Owner confirmation.
    //! In particular, queued SCM_RIGHTS is not an armed reader or Ready.

    use super::super::{
        child_image::ProtectedFrozenRuntime,
        child_peer::{ChildPeer, ChildScopeTag, MatchedChildPacket, ObservedOwnerCommitPacket},
        component_inventory::installed_tree::ObservedInstalledTree,
        LeaseLoss,
    };
    use super::{LoaderChallenge, Reply, UNAVAILABLE};
    #[cfg(test)]
    use super::LoaderOffer;
    #[cfg(test)]
    use crate::ManagedChild;
    use std::mem::{size_of, zeroed};
    #[cfg(test)]
    use std::os::fd::AsFd;
    use std::num::NonZeroU64;
    use std::os::fd::{AsRawFd, BorrowedFd, OwnedFd};
    use std::os::unix::net::UnixDatagram;
    use std::sync::Weak;
    use std::time::Instant;

    const OFFER_FRAME: [u8; 5] = *b"DF-A1";

    // The module is Linux x86_64 only. cmsghdr's alignment is covered by
    // usize, and the buffer bounds are also checked against libc's CMSG_SPACE.
    #[repr(C)]
    struct Control([usize; 4]);

    /// Linux kernel socket identity, not an authorization token. Reading it
    /// borrows the FD; storing it does not retain either end of the loss stream.
    #[derive(PartialEq, Eq)]
    struct OfferedReaderIdentity(NonZeroU64);

    impl OfferedReaderIdentity {
        fn capture(fd: BorrowedFd<'_>) -> Reply<Self> {
            let mut cookie = 0_u64;
            let expected = size_of::<u64>() as libc::socklen_t;
            let mut length = expected;
            // SAFETY: both output locations are writable for the requested
            // sizes, and BorrowedFd keeps the socket valid for this call.
            let result = unsafe {
                libc::getsockopt(fd.as_raw_fd(), libc::SOL_SOCKET, libc::SO_COOKIE,
                                 (&mut cookie as *mut u64).cast(), &mut length)
            };
            if result != 0 || length != expected {
                return Err(UNAVAILABLE);
            }
            NonZeroU64::new(cookie).map(Self).ok_or(UNAVAILABLE)
        }
    }

    /// One private socket pair per offer; the peer remains close-on-exec until
    /// an independently authorized packaged bootstrap explicitly transfers it.
    pub(crate) struct PrivateOfferSender(UnixDatagram);

    /// Remembers the exact Rust-side scope and deadlines for a future receipt.
    /// A send is not a receipt: this type cannot issue VerifiedLoaderArm.
    pub(crate) struct DispatchedLoaderOffer {
        control: UnixDatagram,
        reader_identity: OfferedReaderIdentity,
        challenge: LoaderChallenge,
        loss: Weak<LeaseLoss>,
        arm_by: Instant,
        proof_by: Instant,
    }

    /// The peer is not exposed until all outbound frames have been queued and
    /// the native receive socket is collecting credentials. This enforces the
    /// causal ordering without making the anonymous datagram sender autobind.
    pub(crate) struct PreparedChildLaunch {
        dispatched: DispatchedLoaderOffer,
        peer: OwnedFd,
        tag: ChildScopeTag,
    }

    /// Exact host endpoint and original scope, consumed after one transport read.
    pub(crate) struct AwaitingChildReceipt {
        peer: ChildPeer,
        reader_identity: OfferedReaderIdentity,
        challenge: LoaderChallenge,
        loss: Weak<LeaseLoss>,
        arm_by: Instant,
        proof_by: Instant,
    }

    /// An authenticated transport observation, not an Owner arm or Ready.
    /// Hold the same child/connection through a future admission decision.
    pub(crate) struct ObservedChildTransport {
        _peer: ChildPeer,
        _matched: MatchedChildPacket,
        _reader_identity: OfferedReaderIdentity,
        challenge: LoaderChallenge,
        loss: Weak<LeaseLoss>,
        arm_by: Instant,
        proof_by: Instant,
    }

    /// Holds together the original offer scope and the same managed child with
    /// the retained inspected tree. No constructor from an FD, PID, path or
    /// bool; no conversion to loader/Owner authority or display Ready.
    pub(in super::super) struct ObservedInstalledChild {
        _transport: ObservedChildTransport,
        _tree: ObservedInstalledTree,
    }

    /// A future independently approved frozen receiver must bind the exact
    /// launch/source and runtime custody. Neither sampled installed bytes nor
    /// a live child/socket can construct this. There is no issuer yet.
    pub(in super::super) struct ApprovedFrozenReceiver {
        challenge: LoaderChallenge,
        loss: Weak<LeaseLoss>,
        tree: ObservedInstalledTree,
        protected_runtime: ProtectedFrozenRuntime,
    }

    /// Kernel-authenticated packet only, not a grant or the committed Python
    /// Owner object. There is no conversion to arm, attach, activate, or Ready.
    pub(in super::super) struct ObservedFrozenCommit {
        _installed: ObservedInstalledChild,
        _packet: ObservedOwnerCommitPacket,
        _protected_runtime: ProtectedFrozenRuntime,
    }

    impl PrivateOfferSender {
        #[cfg(test)]
        pub(super) fn pair() -> Reply<(Self, OwnedFd)> {
            let (native, peer) = UnixDatagram::pair().map_err(|_| UNAVAILABLE)?;
            Ok((Self(native), peer.into()))
        }

        /// Consumes both the private send capability and the one owned offer.
        /// Only the read end is passed. The primary loss writer is never exposed.
        #[cfg(test)]
        pub(super) fn dispatch(self, offer: LoaderOffer) -> Reply<DispatchedLoaderOffer> {
            let loss = offer.loss.clone();
            let (reader, challenge, arm_by, proof_by) = offer.into_parts()?;
            let reader_identity = OfferedReaderIdentity::capture(reader.as_fd())?;
            send_reader(&self.0, reader, &challenge, &loss, arm_by)?;
            // An offer queued during concurrent loss cannot progress. Sticky EOF
            // still belongs to the separate reader, not the datagram endpoint.
            if !pending_arm(&challenge, &loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            Ok(DispatchedLoaderOffer {
                control: self.0, reader_identity, challenge, loss, arm_by, proof_by,
            })
        }
    }

    #[cfg(test)]
    impl DispatchedLoaderOffer {
        /// Sample the actual receiver FD, not an ID supplied in a payload. A match
        /// does not establish the receiver's role, whether it armed, or readiness.
        pub(super) fn matches_received_fixture(&self, fd: BorrowedFd<'_>) -> bool {
            pending_arm(&self.challenge, &self.loss, self.arm_by)
                && OfferedReaderIdentity::capture(fd).is_ok_and(|observed| observed == self.reader_identity)
                && pending_arm(&self.challenge, &self.loss, self.arm_by)
        }
    }

    impl PreparedChildLaunch {
        #[cfg(test)]
        pub(super) fn from_fixture_offer(offer: LoaderOffer) -> Reply<Self> {
            let (sender, peer) = PrivateOfferSender::pair()?;
            let dispatched = sender.dispatch(offer)?;
            let tag = ChildScopeTag::new();
            if !pending_arm(&dispatched.challenge, &dispatched.loss, dispatched.arm_by) {
                return Err(UNAVAILABLE);
            }
            // DF-A1 and this tag are the only outbound datagrams. Enabling
            // SO_PASSCRED before a native send can autobind the anonymous socket.
            tag.stage(&dispatched.control, dispatched.arm_by).map_err(|_| UNAVAILABLE)?;
            ChildPeer::enable_credentials(&dispatched.control).map_err(|_| UNAVAILABLE)?;
            if !dispatched.control.local_addr().map_err(|_| UNAVAILABLE)?.is_unnamed()
                || !dispatched.control.peer_addr().map_err(|_| UNAVAILABLE)?.is_unnamed()
                || !pending_arm(&dispatched.challenge, &dispatched.loss, dispatched.arm_by)
            {
                return Err(UNAVAILABLE);
            }
            Ok(Self { dispatched, peer, tag })
        }

        /// Fixtures may supply their own controlled child. The production
        /// path must not expose the peer to an arbitrary launch callback.
        #[cfg(test)]
        pub(super) fn launch_fixture_with(
            self,
            launch: impl FnOnce(OwnedFd) -> Reply<ManagedChild>,
        ) -> Reply<AwaitingChildReceipt> {
            let Self { dispatched, peer, tag } = self;
            let DispatchedLoaderOffer { control, reader_identity, challenge, loss, arm_by, proof_by } =
                dispatched;
            if !pending_arm(&challenge, &loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            let child = launch(peer)?;
            // Binding now owns child cleanup even if loss won during launch.
            let peer = ChildPeer::bind_staged(child, control, arm_by, tag).map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&challenge, &loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            Ok(AwaitingChildReceipt { peer, reader_identity, challenge, loss, arm_by, proof_by })
        }
    }

    impl AwaitingChildReceipt {
        /// A separate inbound stage on the same already retained child. Missing
        /// approved installed/frozen code fails before any read or wake claim.
        /// Do not call under UI/registry locks. No outbound message or deadline
        /// renewal is permitted. The same one-use wake covers both observations.
        pub(in super::super) fn observe_frozen_commit(
            self, approved: Option<ApprovedFrozenReceiver>,
        ) -> Reply<ObservedFrozenCommit> {
            let ApprovedFrozenReceiver { challenge: allowed, loss: exact_loss, tree, protected_runtime } =
                approved.ok_or(UNAVAILABLE)?;
            let Self { mut peer, reader_identity, challenge, loss, arm_by, proof_by } = self;
            let cutoff = arm_by.min(tree.cutoff()).min(protected_runtime.cutoff());
            if !std::sync::Arc::ptr_eq(&challenge.nonce, &allowed.nonce)
                || !challenge.fence.ptr_eq(&allowed.fence) || !loss.ptr_eq(&exact_loss)
                || !pending_arm(&challenge, &loss, cutoff)
            {
                return Err(UNAVAILABLE);
            }
            let wake = {
                let source = loss.upgrade().ok_or(UNAVAILABLE)?;
                source.take_receipt_wait_end(&challenge.fence)?
            };
            let matched = peer.receive_transport(Some(wake.fd()), cutoff).map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&challenge, &loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            tree.sample_frozen_runtime(&peer, &protected_runtime, cutoff).map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&challenge, &loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            let packet = peer.receive_owner_commit(wake.fd(), cutoff, reader_identity.0)
                .map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&challenge, &loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            tree.sample_frozen_runtime(&peer, &protected_runtime, cutoff).map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&challenge, &loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            let transport = ObservedChildTransport {
                _peer: peer, _matched: matched, _reader_identity: reader_identity,
                challenge, loss, arm_by, proof_by,
            };
            let installed = ObservedInstalledChild { _transport: transport, _tree: tree };
            Ok(ObservedFrozenCommit {
                _installed: installed, _packet: packet, _protected_runtime: protected_runtime,
            })
        }

        /// Run off the UI thread and outside registry/owner locks. The timed
        /// peer read consumes this state; it cannot release a worker or admit UI.
        pub(crate) fn observe(self) -> Reply<ObservedChildTransport> {
            let Self { mut peer, reader_identity, challenge, loss, arm_by, proof_by } = self;
            if !pending_arm(&challenge, &loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            // Register with the exact lease before waiting, then drop the strong
            // reference. The wake owns no writer or transferred loss reader.
            let wake = {
                let source = loss.upgrade().ok_or(UNAVAILABLE)?;
                source.take_receipt_wait_end(&challenge.fence)?
            };
            let matched = peer.receive_with_source_loss(wake.fd()).map_err(|_| UNAVAILABLE)?;
            drop(wake);
            if !pending_arm(&challenge, &loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            Ok(ObservedChildTransport {
                _peer: peer, _matched: matched, _reader_identity: reader_identity,
                challenge, loss, arm_by, proof_by,
            })
        }
    }

    impl ObservedChildTransport {
        /// Point-in-time composition only. This stage does not launch a child,
        /// receive another datagram, vouch for the child's execution root, or
        /// establish that original Python Owner armed the exact offered reader.
        pub(in super::super) fn sample_installed_child(
            self, installed: Option<ObservedInstalledTree>,
        ) -> Reply<ObservedInstalledChild> {
            // There is no real provider of a verified installed tree. With no
            // observation, refuse before sampling or opening any executable.
            let tree = installed.ok_or(UNAVAILABLE)?;
            let cutoff = self.arm_by.min(tree.cutoff());
            if !pending_arm(&self.challenge, &self.loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            tree.sample_child_image(&self._peer, cutoff).map_err(|_| UNAVAILABLE)?;
            if !pending_arm(&self.challenge, &self.loss, cutoff) {
                return Err(UNAVAILABLE);
            }
            Ok(ObservedInstalledChild { _transport: self, _tree: tree })
        }
    }

    #[cfg(test)]
    impl ObservedChildTransport {
        pub(super) fn exact(&self, challenge: &LoaderChallenge, arm_by: Instant, proof_by: Instant) -> bool {
            std::sync::Arc::ptr_eq(&self.challenge.nonce, &challenge.nonce)
                && self.challenge.fence.ptr_eq(&challenge.fence)
                && pending_arm(&self.challenge, &self.loss, self.arm_by)
                && (self.arm_by, self.proof_by) == (arm_by, proof_by)
        }
    }

    fn pending_arm(challenge: &LoaderChallenge, loss: &Weak<LeaseLoss>, arm_by: Instant) -> bool {
        Instant::now() < arm_by && loss.strong_count() != 0
            && challenge.fence.upgrade().is_some_and(|fence| fence.live())
    }

    fn send_reader(
        socket: &UnixDatagram,
        reader: OwnedFd,
        challenge: &LoaderChallenge,
        loss: &Weak<LeaseLoss>,
        arm_by: Instant,
    ) -> Reply<()> {
        let mut frame = OFFER_FRAME;
        let mut iov = libc::iovec {
            iov_base: frame.as_mut_ptr().cast(),
            iov_len: frame.len(),
        };
        let fd_len = size_of::<libc::c_int>() as libc::c_uint;
        let mut control = Control([0; 4]);
        // SAFETY: msghdr permits zero-initialized fields. All buffers supplied to
        // sendmsg remain live, the control buffer has cmsghdr alignment and enough
        // space for one c_int, and the OwnedFd stays open throughout the call.
        let sent = unsafe {
            let bytes = libc::CMSG_SPACE(fd_len) as usize;
            if bytes > size_of::<Control>() {
                return Err(UNAVAILABLE);
            }
            let mut msg: libc::msghdr = zeroed();
            msg.msg_iov = &mut iov;
            msg.msg_iovlen = 1;
            msg.msg_control = control.0.as_mut_ptr().cast();
            msg.msg_controllen = bytes;
            let header = libc::CMSG_FIRSTHDR(&msg);
            if header.is_null() {
                return Err(UNAVAILABLE);
            }
            (*header).cmsg_len = libc::CMSG_LEN(fd_len) as _;
            (*header).cmsg_level = libc::SOL_SOCKET;
            (*header).cmsg_type = libc::SCM_RIGHTS;
            libc::CMSG_DATA(header).cast::<libc::c_int>()
                .write_unaligned(reader.as_raw_fd());
            if !pending_arm(challenge, loss, arm_by) {
                return Err(UNAVAILABLE);
            }
            libc::sendmsg(socket.as_raw_fd(), &msg, libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL)
        };
        // RAII closes the only native read handle on either success or failure;
        // on success the one kernel-retained copy belongs to the socket message.
        if sent == OFFER_FRAME.len() as libc::ssize_t {
            Ok(())
        } else {
            Err(UNAVAILABLE)
        }
    }

    #[cfg(test)]
    pub(super) fn receive_fixture(peer: &UnixDatagram) -> OwnedFd {
        use std::os::fd::FromRawFd;
        let mut frame = [0; OFFER_FRAME.len()];
        let mut iov = libc::iovec {
            iov_base: frame.as_mut_ptr().cast(),
            iov_len: frame.len(),
        };
        let mut control = Control([0; 4]);
        // This test-only reader consumes the single fixed frame from send_reader.
        // No production peer receive path or credential checks are defined here.
        let received = unsafe {
            let mut msg: libc::msghdr = zeroed();
            msg.msg_iov = &mut iov;
            msg.msg_iovlen = 1;
            msg.msg_control = control.0.as_mut_ptr().cast();
            msg.msg_controllen = size_of::<Control>();
            let got = libc::recvmsg(peer.as_raw_fd(), &mut msg,
                                    libc::MSG_DONTWAIT | libc::MSG_CMSG_CLOEXEC);
            assert!(got >= 0);
            // Adopt every complete received descriptor before testing payload or
            // truncation flags so a fixture assertion can't leak installed FDs.
            let mut rights = Vec::new();
            let mut headers = 0;
            let minimum = libc::CMSG_LEN(0) as usize;
            let mut header = libc::CMSG_FIRSTHDR(&msg);
            while !header.is_null() {
                headers += 1;
                let available = msg.msg_controllen - header.cast::<u8>()
                    .offset_from(control.0.as_ptr().cast::<u8>()) as usize;
                let span = (*header).cmsg_len.min(available);
                if (*header).cmsg_level == libc::SOL_SOCKET && (*header).cmsg_type == libc::SCM_RIGHTS {
                    let count = span.saturating_sub(minimum) / size_of::<libc::c_int>();
                    let data = libc::CMSG_DATA(header).cast::<libc::c_int>();
                    for i in 0..count {
                        rights.push(OwnedFd::from_raw_fd(data.add(i).read_unaligned()));
                    }
                }
                header = libc::CMSG_NXTHDR(&msg, header);
            }
            assert_eq!(got, OFFER_FRAME.len() as libc::ssize_t);
            assert_eq!(msg.msg_flags & (libc::MSG_TRUNC | libc::MSG_CTRUNC), 0);
            assert_eq!(headers, 1);
            assert_eq!(rights.len(), 1);
            let fd = rights.pop().unwrap();
            let flags = libc::fcntl(fd.as_raw_fd(), libc::F_GETFD);
            assert!(flags >= 0 && flags & libc::FD_CLOEXEC != 0);
            fd
        };
        assert_eq!(frame, OFFER_FRAME);
        received
    }
}
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub(super) mod hook_clock {
    //! Conservative Linux monotonic time data for the original native offer.
    //! Neither a clock match nor a nanosecond value can authenticate a peer,
    //! renew the native deadline, release the Owner hold or publish Ready.
    use super::{LoaderOffer, Reply, UNAVAILABLE};
    use super::super::LeaseLoss;
    use super::super::super::LeaseFence;
    use std::fs::File;
    use std::mem::MaybeUninit;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::MetadataExt;
    use std::sync::{atomic::{AtomicBool, Ordering}, Arc, Weak};
    use std::time::{Duration, Instant};

    const NSFS_MAGIC: libc::c_long = 0x6e73_6673;
    const NANOSECONDS_PER_SECOND: u64 = 1_000_000_000;

    /// Opaque host-local clock observation; the future authenticated handoff
    /// must bind these time data to its own exact session and nonce.
    pub(in super::super) struct HookDeadline {
        clock: ClockProjection,
        source: ExactClockOffer,
    }

    struct ClockProjection {
        original_cap: Instant,
        absolute_ns: u64,
        namespace: File,
        namespace_id: (u64, u64),
    }

    struct ExactClockOffer {
        loss: Weak<LeaseLoss>,
        fence: Weak<LeaseFence>,
        taken: Arc<AtomicBool>,
    }

    impl ExactClockOffer {
        fn current(&self, cutoff: Instant, require_transferred: bool) -> Reply<()> {
            if self.taken.load(Ordering::SeqCst) != require_transferred || Instant::now() >= cutoff {
                return Err(UNAVAILABLE);
            }
            let source = self.loss.upgrade().ok_or(UNAVAILABLE)?;
            let state = source.0.try_lock().map_err(|_| UNAVAILABLE)?;
            if state.lost || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(&self.fence)) {
                return Err(UNAVAILABLE);
            }
            drop(state);
            drop(source);
            if self.loss.strong_count() == 0 || !self.fence.upgrade().is_some_and(|f| f.live())
                || self.taken.load(Ordering::SeqCst) != require_transferred || Instant::now() >= cutoff
            {
                return Err(UNAVAILABLE);
            }
            Ok(())
        }
    }

    impl HookDeadline {
        /// Use only after a separate approved creator attestation has bound the
        /// actual peer and yielded its owned time-namespace descriptor. Equality
        /// here is a clock-domain predicate, never peer or Owner authority.
        pub(in super::super) fn for_observed_peer_clock(&self, peer_time_namespace: &File) -> Reply<u64> {
            // "taken" only means this offer's exact reader moved; it is not ACK
            // or proof of peer identity. The independently approved peer and
            // the original non-lost source must still both be current.
            self.source.current(self.clock.original_cap, true)?;
            let available = self.clock.for_namespace(peer_time_namespace)?;
            self.source.current(self.clock.original_cap, true)?;
            Ok(available)
        }
    }

    impl ClockProjection {
        fn for_namespace(&self, peer_time_namespace: &File) -> Reply<u64> {
            if Instant::now() >= self.original_cap
                || namespace_id(&self.namespace)? != self.namespace_id
                || namespace_id(peer_time_namespace)? != self.namespace_id
                || namespace_id(&own_time_namespace()?)? != self.namespace_id
                || monotonic_ns()? >= self.absolute_ns
                || Instant::now() >= self.original_cap
            {
                return Err(UNAVAILABLE);
            }
            Ok(self.absolute_ns)
        }
    }

    pub(super) fn capture(offer: &LoaderOffer, original_cap: Instant) -> Reply<HookDeadline> {
        let source = ExactClockOffer {
            loss: offer.loss.clone(), fence: offer.challenge.fence.clone(), taken: Arc::clone(&offer.taken),
        };
        source.current(original_cap, false)?;
        let clock = capture_clock(original_cap)?;
        source.current(original_cap, false)?;
        Ok(HookDeadline { clock, source })
    }

    fn capture_clock(original_cap: Instant) -> Reply<ClockProjection> {
        if Instant::now() >= original_cap { return Err(UNAVAILABLE); }
        let namespace = own_time_namespace()?;
        let pinned = namespace_id(&namespace)?;
        // Rust Instant uses Linux CLOCK_MONOTONIC here. Reading the kernel
        // clock first and adding only the remaining duration after Instant::now
        // charges the inter-sample delay to the caller, never adding grace.
        let earliest = monotonic_ns()?;
        let now = Instant::now();
        let latest = monotonic_ns()?;
        let remaining = original_cap.checked_duration_since(now).ok_or(UNAVAILABLE)?;
        let absolute_ns = project(earliest, latest, remaining)?;
        if namespace_id(&own_time_namespace()?)? != pinned || monotonic_ns()? >= absolute_ns
            || Instant::now() >= original_cap
        {
            return Err(UNAVAILABLE);
        }
        Ok(ClockProjection { original_cap, absolute_ns, namespace, namespace_id: pinned })
    }

    fn project(earliest: u64, latest: u64, remaining: Duration) -> Reply<u64> {
        let nanos = u64::try_from(remaining.as_nanos()).map_err(|_| UNAVAILABLE)?;
        if latest < earliest || nanos == 0 { return Err(UNAVAILABLE); }
        let absolute = earliest.checked_add(nanos).ok_or(UNAVAILABLE)?;
        if latest >= absolute { return Err(UNAVAILABLE); }
        Ok(absolute)
    }

    fn own_time_namespace() -> Reply<File> {
        // No fallback clock when CONFIG_TIME_NS or a visible proc namespace is
        // absent, and never substitute an environment/argv boot or time label.
        File::open("/proc/self/ns/time").map_err(|_| UNAVAILABLE)
    }

    fn namespace_id(file: &File) -> Reply<(u64, u64)> {
        let mut info = MaybeUninit::<libc::statfs>::uninit();
        // SAFETY: fstatfs initializes the provided result on success.
        if unsafe { libc::fstatfs(file.as_raw_fd(), info.as_mut_ptr()) } != 0
            || unsafe { info.assume_init() }.f_type != NSFS_MAGIC
        {
            return Err(UNAVAILABLE);
        }
        let stat = file.metadata().map_err(|_| UNAVAILABLE)?;
        Ok((stat.dev(), stat.ino()))
    }

    fn monotonic_ns() -> Reply<u64> {
        let mut out = MaybeUninit::<libc::timespec>::uninit();
        // SAFETY: a correctly sized writable timespec is used on success only.
        if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, out.as_mut_ptr()) } != 0 {
            return Err(UNAVAILABLE);
        }
        let out = unsafe { out.assume_init() };
        let seconds = u64::try_from(out.tv_sec).map_err(|_| UNAVAILABLE)?;
        let nanos = u64::try_from(out.tv_nsec).map_err(|_| UNAVAILABLE)?;
        if nanos >= NANOSECONDS_PER_SECOND { return Err(UNAVAILABLE); }
        seconds.checked_mul(NANOSECONDS_PER_SECOND).and_then(|n| n.checked_add(nanos))
            .ok_or(UNAVAILABLE)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn earlier_kernel_sample_charges_pairing_delay_and_refuses_exact_cutoff() {
            assert_eq!(project(1000, 1030, Duration::from_nanos(100)), Ok(1100));
            assert_eq!(project(1000, 1100, Duration::from_nanos(100)), Err(UNAVAILABLE));
            assert_eq!(project(1000, 1101, Duration::from_nanos(100)), Err(UNAVAILABLE));
            assert_eq!(project(1000, 999, Duration::from_nanos(100)), Err(UNAVAILABLE));
            assert_eq!(project(1000, 1000, Duration::ZERO), Err(UNAVAILABLE));
            assert_eq!(project(u64::MAX, u64::MAX, Duration::from_nanos(1)), Err(UNAVAILABLE));
        }

        #[test]
        fn foreign_namespace_type_cannot_match_and_no_namespace_is_fail_closed() {
            let cap = Instant::now() + Duration::from_secs(30);
            let ordinary = File::open("/dev/null").unwrap();
            assert_eq!(namespace_id(&ordinary), Err(UNAVAILABLE));
            if let Ok(this_clock) = own_time_namespace() {
                let sample = capture_clock(cap).ok().expect("visible Linux time namespace and live native cap");
                assert_eq!(sample.for_namespace(&ordinary), Err(UNAVAILABLE));
                assert!(sample.for_namespace(&this_clock).is_ok());
                assert!(sample.absolute_ns > monotonic_ns().unwrap());
            } else {
                assert!(matches!(capture_clock(cap), Err(UNAVAILABLE)));
                eprintln!("Required Linux time namespace unavailable: refusal only");
            }
            assert!(matches!(capture_clock(Instant::now()), Err(UNAVAILABLE)));
        }
    }
}

struct LoaderNonce;

/// Native-local scope paired with the offered descriptor. It is not a receipt
/// from the original Owner loop and does not authorize attach or Ready.
#[derive(Clone)]
pub(crate) struct LoaderChallenge {
    nonce: Arc<LoaderNonce>,
    fence: Weak<LeaseFence>,
}

impl LoaderChallenge {
    /// Native-local callback for the original reader's retirement. Close the
    /// fence and purge its bounded mailbox before the caller wakes its
    /// supervisor; the internal mailbox lock is independent of presentation.
    /// No Registry, UI, writer, worker or Python call. The authentic bootstrap
    /// must still schedule full loss cleanup. This does not claim EOF or Stop.
    pub(crate) fn seal_retired(&self) {
        if let Some(fence) = self.fence.upgrade() {
            fence.close();
        }
    }
}

/// An opaque result from a trusted host that has already correlated and armed
/// the exact received reader on its original Owner loop. No public mint or wire
/// deserialization. Only the fixture below issues a test witness.
pub(crate) struct VerifiedLoaderArm(LoaderChallenge);

/// Linear native handoff to the trusted host adapter. Only LoaderGate can
/// create this, after obtaining the exact one-time read descriptor. This
/// moves no writer and grants no way to mint VerifiedLoaderArm.
pub(crate) struct LoaderOffer {
    reader: OwnedFd,
    challenge: LoaderChallenge,
    loss: Weak<LeaseLoss>,
    arm_by: Instant,
    proof_by: Instant,
    taken: Arc<AtomicBool>,
}

impl LoaderOffer {
    /// Capture only a conservative clock projection for this exact live offer.
    /// The installed admission may shorten, but cannot replace, its original
    /// native arm/proof bounds. No reader, source authority or Ready is issued.
    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    pub(super) fn capture_frozen_hook_clock(
        &self, installed_bound: Instant,
    ) -> Reply<hook_clock::HookDeadline> {
        let cutoff = self.arm_by.min(self.proof_by).min(installed_bound);
        hook_clock::capture(self, cutoff)
    }

    /// A transport must move this exact reader to the original Owner loop.
    /// These are the immutable native cutoffs, not relative time allowances.
    /// Consuming the offer says nothing about delivery, peer identity, or arm.
    pub(crate) fn into_parts(self) -> Reply<(OwnedFd, LoaderChallenge, Instant, Instant)> {
        if Instant::now() >= self.arm_by || self.loss.strong_count() == 0
            || !self.challenge.fence.upgrade().is_some_and(|fence| fence.live())
        {
            return Err(UNAVAILABLE);
        }
        self.taken.store(true, Ordering::SeqCst);
        Ok((self.reader, self.challenge, self.arm_by, self.proof_by))
    }
}

pub(super) struct LoaderGate {
    source: Arc<ExactNativeSource>,
    fence: Arc<LeaseFence>,
    loss: Weak<LeaseLoss>,
    challenge: LoaderChallenge,
    accepted: AtomicBool,
}

struct FailedHandoff<'a>(Option<&'a LoaderGate>);

impl Drop for FailedHandoff<'_> {
    fn drop(&mut self) {
        if let Some(gate) = self.0.take() {
            gate.revoke();
        }
    }
}

impl LoaderGate {
    pub(super) fn new(
        source: Arc<ExactNativeSource>, fence: Arc<LeaseFence>, loss: Weak<LeaseLoss>,
    ) -> Self {
        let challenge = LoaderChallenge {
            nonce: Arc::new(LoaderNonce),
            fence: Arc::downgrade(&fence),
        };
        Self { source, fence, loss, challenge, accepted: AtomicBool::new(false) }
    }

    #[cfg(test)]
    fn challenge(&self) -> LoaderChallenge {
        self.challenge.clone()
    }

    pub(super) fn revoke(&self) {
        if let Some(loss) = self.loss.upgrade() {
            loss.invalidate();
        }
    }

    fn can_handoff(&self) -> bool {
        self.loss.strong_count() != 0 && self.fence.live()
    }

    pub(super) fn eligible(&self) -> bool {
        self.accepted.load(Ordering::SeqCst) && self.can_handoff()
    }

    /// Both cutoffs come from the same trusted caller, before the reader moves.
    /// Start the outer watch first so arm cannot leave an unguarded gap.
    pub(super) fn handoff_to_host(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<bootstrap::StageDeadline> {
        if proof_by <= arm_by {
            return Err(UNAVAILABLE);
        }
        let proof = bootstrap::StageDeadline::start(proof_by, self.loss.clone())?;
        self.invoke_offer(arm_by, proof_by, loader)?;
        Ok(proof)
    }

    // Keep preexisting test fixtures on the same production gate without
    // making the detached descriptor callback available to production code.
    #[cfg(test)]
    pub(super) fn handoff(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<bootstrap::StageDeadline> {
        self.handoff_to_host(arm_by, proof_by, loader.map(Self::adapt_fixture))
    }

    #[cfg(test)]
    fn invoke(
        &self,
        arm_by: Instant,
        loader: Option<impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<()> {
        self.invoke_offer(arm_by, arm_by, loader.map(Self::adapt_fixture))
    }

    #[cfg(test)]
    fn adapt_fixture(
        loader: impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>,
    ) -> impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()> {
        move |offer| {
            let (reader, _, _, _) = offer.into_parts().map_err(|_| ())?;
            loader(reader)
        }
    }

    fn invoke_offer(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<()> {
        // In addition to explicit refusal, an unwinding callback revokes the
        // exact lease while any moved read end may still be retained by it.
        let mut abort = FailedHandoff(Some(self));
        let attempt = || {
            let loader = loader.ok_or(UNAVAILABLE)?;
            if !self.can_handoff() || self.accepted.load(Ordering::SeqCst) {
                return Err(UNAVAILABLE);
            }
            let deadline = bootstrap::StageDeadline::start(arm_by, self.loss.clone())?;
            let read = {
                let loss = self.loss.upgrade().ok_or(UNAVAILABLE)?;
                loss.take_native_read_end(&self.source, &self.fence)?
            };
            let reader = read.into_exact_fd(&self.source, &self.fence, &self.loss)?;
            if !self.can_handoff() || Instant::now() >= arm_by {
                return Err(UNAVAILABLE);
            }
            // No LeaseLoss or Registry lock crosses the trusted loader call.
            let taken = Arc::new(AtomicBool::new(false));
            let offer = LoaderOffer {
                reader,
                challenge: self.challenge.clone(),
                loss: self.loss.clone(),
                arm_by,
                proof_by,
                taken: Arc::clone(&taken),
            };
            let VerifiedLoaderArm(observed) = loader(offer).map_err(|()| UNAVAILABLE)?;
            if !taken.load(Ordering::SeqCst)
                || !Arc::ptr_eq(&self.challenge.nonce, &observed.nonce)
                || !self.challenge.fence.ptr_eq(&observed.fence) || !self.can_handoff()
                || !deadline.accept()
            {
                return Err(UNAVAILABLE);
            }
            self.accepted.store(true, Ordering::SeqCst);
            if !self.eligible() {
                return Err(UNAVAILABLE);
            }
            Ok(())
        };
        let result = attempt();
        if result.is_ok() {
            abort.0 = None;
        }
        result
    }
}

impl Drop for LoaderGate {
    fn drop(&mut self) {
        self.revoke();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{ErrorKind, Read};
    use std::os::unix::net::UnixStream;

    fn test_deadline() -> Instant {
        Instant::now() + Duration::from_secs(5)
    }

    fn fixture() -> (Arc<Registry>, Arc<LeaseLoss>, LoaderGate) {
        let registry = Arc::new(Registry::default());
        let (loss, gate) = stage(&registry);
        (registry, loss, gate)
    }

    fn stage(registry: &Arc<Registry>) -> (Arc<LeaseLoss>, LoaderGate) {
        let permit = Arc::new(PermitId::default());
        let epoch = {
            let mut core = registry.0.lock().unwrap();
            assert!(core.pending.is_none() && core.active.is_none());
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
        let gate = LoaderGate::new(source, Arc::clone(&permit.fence), Arc::downgrade(&loss));
        (loss, gate)
    }

    fn read(reader: &mut UnixStream) -> Result<usize, ErrorKind> {
        reader.set_nonblocking(true).unwrap();
        reader.read(&mut [0]).map_err(|error| error.kind())
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn clock_projection_requires_original_armed_source_and_does_not_take_reader() {
        let (reader, mut witness) = UnixStream::pair().unwrap();
        let taken = Arc::new(AtomicBool::new(false));
        let arm_by = test_deadline();
        let offer = LoaderOffer {
            reader: reader.into(),
            challenge: LoaderChallenge { nonce: Arc::new(LoaderNonce), fence: Weak::new() },
            loss: Weak::new(),
            arm_by,
            proof_by: arm_by + Duration::from_secs(1),
            taken: Arc::clone(&taken),
        };
        assert!(matches!(offer.capture_frozen_hook_clock(arm_by), Err(UNAVAILABLE)));
        assert!(!taken.load(Ordering::SeqCst));
        assert_eq!(read(&mut witness), Err(ErrorKind::WouldBlock));
        drop(offer);
        assert_eq!(read(&mut witness), Ok(0));
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn outbound_transport_moves_one_exact_loss_reader_without_arm_evidence() {
        use super::offer_transport::{receive_fixture, PrivateOfferSender};
        use std::os::fd::AsFd;
        use std::os::unix::net::UnixDatagram;

        let (registry, _loss, gate) = fixture();
        let (sender, peer) = PrivateOfferSender::pair().unwrap();
        let peer = UnixDatagram::from(peer);
        assert!(peer.local_addr().unwrap().is_unnamed());
        assert!(peer.peer_addr().unwrap().is_unnamed());
        let mut received = None;
        let arm_by = test_deadline();
        let result = gate.handoff_to_host(
            arm_by,
            arm_by + Duration::from_secs(15),
            Some(|offer| {
                let dispatched = sender.dispatch(offer).unwrap();
                let mut reader = UnixStream::from(receive_fixture(&peer));
                let (foreign_reader, _foreign_writer) = UnixStream::pair().unwrap();
                assert!(dispatched.matches_received_fixture(reader.as_fd()));
                assert!(!dispatched.matches_received_fixture(foreign_reader.as_fd()));
                assert!(!dispatched.matches_received_fixture(peer.as_fd()));
                assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
                assert!(!gate.eligible());
                peer.set_nonblocking(true).unwrap();
                assert_eq!(peer.recv(&mut [0]).unwrap_err().kind(), ErrorKind::WouldBlock);
                gate.revoke();
                assert!(!dispatched.matches_received_fixture(reader.as_fd()));
                received = Some(reader);
                // A successful send and receipt of a descriptor are not arm.
                Err(())
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        assert_eq!(read(&mut received.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn same_channel_child_receipt_fixture() {
        use super::offer_transport::receive_fixture;
        use std::os::fd::FromRawFd;
        use std::os::unix::net::UnixDatagram;
        if std::env::var_os("DATAFORGE_TEST_SAME_CHANNEL_RECEIPT").is_none() {
            return;
        }
        // SAFETY: this fixture gets one owned anonymous control socket as stdin.
        // Never use the stdio wrapper for that descriptor.
        let peer = unsafe { UnixDatagram::from_raw_fd(0) };
        assert!(peer.local_addr().unwrap().is_unnamed());
        assert!(peer.peer_addr().unwrap().is_unnamed());
        let mut ready = libc::pollfd {
            fd: 0,
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: pending poll is on the exact fixture-only stdin FD.
        assert_eq!(unsafe { libc::poll(&mut ready, 1, 15_000) }, 1);
        let reader = receive_fixture(&peer);
        let mut reader = UnixStream::from(reader);
        assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
        peer.set_read_timeout(Some(Duration::from_secs(15))).unwrap();
        let mut scope = [0; 21];
        assert_eq!(peer.recv(&mut scope).unwrap(), scope.len());
        assert_eq!(&scope[..5], b"DF-C1");
        scope[..5].copy_from_slice(b"DF-R1");
        assert_eq!(peer.send(&scope).unwrap(), scope.len());
        let _ = peer.recv(&mut [0]);
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    fn spawn_same_channel_receiver(peer: OwnedFd) -> crate::ManagedChild {
        use std::os::unix::process::CommandExt;
        use std::process::{Command, Stdio};
        let (_, test_module) = module_path!().split_once("::").unwrap();
        let fixture = format!("{test_module}::same_channel_child_receipt_fixture");
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args(["--exact", fixture.as_str()]).env_clear()
            .env("DATAFORGE_TEST_SAME_CHANNEL_RECEIPT", "1")
            .process_group(0).stdin(Stdio::from(peer))
            .stdout(Stdio::null()).stderr(Stdio::null());
        let child = cmd.spawn().unwrap();
        drop(cmd);
        crate::ManagedChild::new(child).unwrap()
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn child_receipt_reuses_dispatched_socket_scope_and_original_cutoffs_without_arming() {
        use super::offer_transport::PreparedChildLaunch;
        let (_registry, _loss, gate) = fixture();
        let arm_by = Instant::now() + Duration::from_secs(15);
        let proof_by = arm_by + Duration::from_secs(15);
        let result = gate.handoff_to_host(arm_by, proof_by, Some(|offer| {
            let ready = PreparedChildLaunch::from_fixture_offer(offer).unwrap();
            let receipt = ready.launch_fixture_with(|peer| Ok(spawn_same_channel_receiver(peer)))
                .unwrap().observe().unwrap();
            assert!(receipt.exact(&gate.challenge(), arm_by, proof_by));
            assert!(receipt.sample_installed_child(None).is_err());
            assert!(!gate.eligible());
            // Receiver observed real transport; no installed provider or
            // Python Owner is in the fixture.
            Err(())
        }));
        assert!(result.is_err() && !gate.eligible());
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn retired_prepared_transport_does_not_release_its_child_endpoint() {
        use super::offer_transport::PreparedChildLaunch;
        let (_registry, loss, gate) = fixture();
        let mut launched = false;
        let arm_by = Instant::now() + Duration::from_secs(15);
        let result = gate.handoff_to_host(arm_by, arm_by + Duration::from_secs(15), Some(|offer| {
            let ready = PreparedChildLaunch::from_fixture_offer(offer).unwrap();
            loss.invalidate();
            let attempt = ready.launch_fixture_with(|_| {
                launched = true;
                Err(UNAVAILABLE)
            });
            assert!(attempt.is_err());
            Err(())
        }));
        assert!(result.is_err() && !gate.eligible() && !launched);
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn lost_offer_is_refused_without_sending_a_descriptor() {
        use super::offer_transport::PrivateOfferSender;
        use std::os::unix::net::UnixDatagram;

        let (_registry, loss, gate) = fixture();
        let (sender, peer) = PrivateOfferSender::pair().unwrap();
        let peer = UnixDatagram::from(peer);
        peer.set_nonblocking(true).unwrap();
        let arm_by = test_deadline();
        let result = gate.handoff_to_host(
            arm_by,
            arm_by + Duration::from_secs(15),
            Some(|offer| {
                loss.invalidate();
                assert!(sender.dispatch(offer).is_err());
                Err(())
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        assert!(peer.recv(&mut [0]).is_err());
    }

    #[test]
    fn host_offer_binds_the_exact_reader_and_existing_stage_cutoffs() {
        let (registry, _loss, gate) = fixture();
        let arm_by = test_deadline();
        let proof_by = arm_by + Duration::from_secs(15);
        let mut held = None;
        let proof = gate.handoff_to_host(arm_by, proof_by, Some(|offer: LoaderOffer| {
            let (fd, challenge, original_arm, original_proof) = offer.into_parts().unwrap();
            assert_eq!((original_arm, original_proof), (arm_by, proof_by));
            let mut reader = UnixStream::from(fd);
            assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
            held = Some(reader);
            // Fixture-only witness; descriptor consumption is not a real arm.
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert_eq!(proof.cutoff(), proof_by);
        assert!(proof.accept() && gate.eligible());
        drop(gate);
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn unused_offer_or_loss_before_consumption_cannot_arm() {
        let (unused_registry, _unused_loss, unused) = fixture();
        let arm_by = test_deadline();
        let proof_by = arm_by + Duration::from_secs(15);
        let unused_result = unused.handoff_to_host(arm_by, proof_by, Some(|_: LoaderOffer| {
            Ok(VerifiedLoaderArm(unused.challenge()))
        }));
        assert!(unused_result.is_err() && !unused.eligible());
        assert!(unused_registry.0.lock().unwrap().pending.is_none());

        let (registry, loss, gate) = fixture();
        let result = gate.handoff_to_host(arm_by, proof_by, Some(|offer: LoaderOffer| {
            loss.invalidate();
            assert!(offer.into_parts().is_err());
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !gate.eligible());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn only_typed_exact_arm_is_eligible_and_drop_closes_retained_reader() {
        let (registry, _loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        assert!(!gate.eligible());
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        let mut held = held.unwrap();
        assert_eq!(read(&mut held), Err(ErrorKind::WouldBlock));
        drop(gate);
        assert_eq!(read(&mut held), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn loader_missing_and_foreign_witness_retire_only_submitted_scope() {
        let (missing_registry, _missing_loss, missing) = fixture();
        assert!(missing.invoke(test_deadline(), None::<fn(OwnedFd) -> Result<VerifiedLoaderArm, ()>>).is_err());
        assert!(!missing.eligible());
        assert!(missing_registry.0.lock().unwrap().pending.is_none());

        let (registry, _loss, gate) = fixture();
        let (other_registry, _other_loss, other) = fixture();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(other.challenge()))
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(!gate.eligible());
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert!(other.fence.live() && other_registry.0.lock().unwrap().pending.is_some());
    }

    #[test]
    fn callback_refusal_and_loss_during_exact_typed_return_never_arm() {
        let (registry, _loss, gate) = fixture();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Err(())
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());

        let (_registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            loss.invalidate();
            Ok(VerifiedLoaderArm(challenge))
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(!gate.eligible());
    }

    #[test]
    fn document_rotation_during_handoff_denies_late_arm_and_preserves_successor() {
        let (registry, original, gate) = fixture();
        let epoch = Arc::clone(&registry.0.lock().unwrap().epoch);
        let deadline = Instant::now() + Duration::from_secs(60);
        let mut successor = None;
        let result = gate.handoff(
            deadline,
            deadline + Duration::from_secs(5),
            Some(|reader| {
                let mut reader = UnixStream::from(reader);
                assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));

                // Simulate the Registry callback, not a Wry navigation. The
                // writer must close before the still-live loader returns.
                registry.invalidate_document();
                assert!(!epoch.live() && !gate.fence.live());
                assert_eq!(read(&mut reader), Ok(0));

                // Replace the lease in the SAME registry before the old
                // callback's otherwise exact response can reach the gate.
                let (next_loss, next) = stage(&registry);
                let mut next_reader = None;
                next.invoke(
                    deadline,
                    Some(|fd| {
                        next_reader = Some(UnixStream::from(fd));
                        Ok(VerifiedLoaderArm(next.challenge()))
                    }),
                )
                .unwrap();
                successor = Some((next_loss, next, next_reader.unwrap()));
                Ok(VerifiedLoaderArm(gate.challenge()))
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        let (next_loss, next, mut reader) = successor.expect("replacement was armed");
        drop(gate);
        original.invalidate();
        assert!(next.eligible());
        assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
        {
            let core = registry.0.lock().unwrap();
            assert!(!Arc::ptr_eq(&epoch, &core.epoch) && core.epoch.live());
            assert!(Arc::ptr_eq(&core.pending.as_ref().unwrap().fence, &next.fence));
        }
        registry.invalidate_document();
        assert!(next_loss.0.lock().unwrap().lost && !next.eligible());
        assert_eq!(read(&mut reader), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert!(Instant::now() < deadline);
    }

    #[test]
    fn unwinding_loader_closes_moved_reader_before_return_to_caller() {
        let (registry, _loss, gate) = fixture();
        let mut held = None;
        let unwind = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _ = gate.invoke(test_deadline(), Some(|reader| {
                held = Some(UnixStream::from(reader));
                panic!("synthetic loader unwind");
            }));
        }));
        assert!(unwind.is_err());
        assert!(!gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn reader_retirement_purges_without_registry_and_is_not_eof_or_slot_retire() {
        let (registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let retire_reader = challenge.clone();
        let mut held = None;
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        let mut held = held.unwrap();
        let epoch = Arc::clone(&registry.0.lock().unwrap().epoch);
        let (port, mailbox) = bridge::pair_fenced(epoch, Arc::clone(&gate.fence));
        gate.fence.track(&port).unwrap();
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().expect("fixture demand");

        let registry_lock = registry.0.lock().unwrap();
        let (signal, seen) = std::sync::mpsc::channel();
        let retire = std::thread::spawn(move || {
            retire_reader.seal_retired();
            let _ = signal.send(());
        });
        let returned = seen.recv_timeout(Duration::from_secs(3));
        let denied = !gate.eligible();
        let purged = port.closed_and_empty();
        let stale = mailbox.complete(&ticket, &Ok(None));
        let still_open = read(&mut held);
        let still_pending = registry_lock.pending.is_some();
        drop(registry_lock);
        retire.join().unwrap();
        assert!(returned.is_ok() && denied && purged && still_pending);
        assert_eq!(stale, Offer::Stale);
        assert_eq!(still_open, Err(ErrorKind::WouldBlock));
        loss.invalidate();
        assert_eq!(read(&mut held), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn later_exact_source_loss_rechecks_eligibility_before_next_stage() {
        let (_registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        loss.invalidate();
        assert!(!gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
    }

    #[test]
    fn expired_before_offer_never_moves_a_reader_or_retires_another_lane() {
        let (registry, _loss, gate) = fixture();
        let (_other_registry, _other_loss, other) = fixture();
        let mut called = false;
        let result = gate.invoke(Instant::now(), Some(|_| {
            called = true;
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !called && !gate.eligible());
        assert!(!gate.fence.live() && registry.0.lock().unwrap().pending.is_none());
        assert!(other.fence.live());
    }

    #[test]
    fn deadline_closes_writer_during_stalled_callback_and_denies_late_arm() {
        let (registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let (wake, observed) = std::sync::mpsc::channel();
        loss.0.lock().unwrap().wake = Some(Box::new(move || { let _ = wake.send(()); }));
        let mut eof_before_return = false;
        let cutoff = Instant::now() + Duration::from_millis(400);
        let result = gate.invoke(cutoff, Some(|reader| {
            let mut reader = UnixStream::from(reader);
            reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
            // An authenticated but stalled adapter holds the read half. Even
            // if presentation cleanup is busy, it must see EOF before return.
            let held = registry.0.lock().unwrap();
            let eof = reader.read(&mut [0]);
            let woke = observed.recv_timeout(Duration::from_secs(2));
            eof_before_return = matches!(eof, Ok(0)) && woke.is_ok()
                && !gate.fence.live() && held.pending.is_some();
            drop(held);
            Ok(VerifiedLoaderArm(challenge))
        }));
        assert!(eof_before_return && Instant::now() >= cutoff);
        assert!(result.is_err() && !gate.eligible());
    }

    #[test]
    fn timely_arm_does_not_keep_a_timer_for_the_next_stage() {
        let (_registry, loss, gate) = fixture();
        let before = Arc::weak_count(&loss);
        let challenge = gate.challenge();
        let mut held = None;
        gate.invoke(Instant::now() + Duration::from_secs(60), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        // The watchdog's weak reference must go away without waiting for
        // the arm cutoff. No real cold load or Ready timeout is involved.
        let wait = Instant::now() + Duration::from_secs(2);
        while Arc::weak_count(&loss) > before && Instant::now() < wait {
            std::thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(Arc::weak_count(&loss), before);
        assert!(gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Err(ErrorKind::WouldBlock));
    }

    #[test]
    fn owner_proof_timeout_after_arm_closes_only_its_reader_without_polling() {
        let (registry, loss, gate) = fixture();
        let (_other_registry, _other_loss, other) = fixture();
        let challenge = gate.challenge();
        let (wake, observed) = std::sync::mpsc::channel();
        loss.0.lock().unwrap().wake = Some(Box::new(move || { let _ = wake.send(()); }));
        let mut held = None;
        let proof_by = Instant::now() + Duration::from_secs(1);
        let arm_by = proof_by - Duration::from_millis(100);
        let proof = gate.handoff(arm_by, proof_by, Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        let mut reader = held.unwrap();
        reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();

        // No attach attempt and no runtime poll. Registry cleanup is blocked.
        let locked = registry.0.lock().unwrap();
        let eof = reader.read(&mut [0]);
        let woke = observed.recv_timeout(Duration::from_secs(2));
        let pending = locked.pending.is_some();
        drop(locked);
        assert!(matches!(eof, Ok(0)) && woke.is_ok() && pending);
        assert!(Instant::now() >= proof_by && !proof.accept());
        assert!(!gate.eligible() && other.fence.live());
    }

    #[test]
    fn owner_proof_budget_must_follow_arm_and_cannot_refresh_the_cutoff() {
        let (_registry, _loss, gate) = fixture();
        let arm_by = test_deadline();
        let mut called = false;
        let result = gate.handoff(arm_by, arm_by, Some(|_| {
            called = true;
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !called && !gate.eligible());

        let (_registry, _loss, gate) = fixture();
        let mut held = None;
        let proof_by = arm_by + Duration::from_secs(30);
        let proof = gate.handoff(arm_by, proof_by, Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(gate.challenge()))
        })).unwrap();
        assert_eq!(proof.cutoff(), proof_by);
        assert!(proof.accept() && gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Err(ErrorKind::WouldBlock));
    }

    #[test]
    fn late_proof_never_publishes_even_if_its_watchdog_has_not_run() {
        let late = LeaseFence::default();
        assert!(late.ready());
        assert!(!late.publish_before(Instant::now()));
        assert!(!late.published());

        let timely = LeaseFence::default();
        assert!(timely.ready());
        assert!(timely.publish_before(test_deadline()));
        assert!(!timely.publish_before(test_deadline()));
    }
}
