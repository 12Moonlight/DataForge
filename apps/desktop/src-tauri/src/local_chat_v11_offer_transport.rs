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
