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
