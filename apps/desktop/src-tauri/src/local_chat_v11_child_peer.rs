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
