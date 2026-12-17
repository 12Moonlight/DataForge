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
