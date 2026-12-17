//! Bounded observation of the complete installed sidecar tree under a
//! retained rooted directory. It never creates installation/Owner authority.

use super::{digest_bytes, safe_path, ArchiveWithIndex, Index, Member, ENTRY};
use super::super::{child_image::{PinnedExecutable, ProtectedFrozenRuntime}, child_peer::ChildPeer};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::ffi::{CStr, CString};
use std::fs::{File, Metadata};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd};
use std::os::unix::fs::{FileExt, MetadataExt};
use std::time::Instant;

const MAX_OBJECTS: usize = 8192;
const MAX_DEPTH: usize = 32;
const PROC_SUPER_MAGIC: libc::c_long = 0x9fa0;
const NO_XDEV: u64 = 0x01;
const NO_MAGICLINKS: u64 = 0x02;
const NO_SYMLINKS: u64 = 0x04;
const BENEATH: u64 = 0x08;

#[derive(Debug, PartialEq, Eq)]
pub(super) enum TreeError { NoProvider, Deadline, Unsupported, Io, Layout, Digest, Changed }

/// Retains the matched entry FD, exact original root, archive and plan.
/// Future callers must separately prove that this root is the admitted
/// artifact's runtime and that the load remains confined to it.
pub(in super::super) struct ObservedInstalledTree {
    _plan: ArchiveWithIndex,
    _root: File,
    _entry: RetainedEntry,
}

/// A future approved binding provider must supply both the matched plan
/// and its exact installed directory FD. There is no issuer in this module
/// or from a pathname, a raw caller FD, signature-only index or fixture.
pub(super) struct InstalledRootOffer {
    pub(super) plan: ArchiveWithIndex,
    pub(super) root: File,
}

pub(super) fn observe_installed_tree(offer: Option<InstalledRootOffer>) -> Result<ObservedInstalledTree, TreeError> {
    let InstalledRootOffer { plan, root } = offer.ok_or(TreeError::NoProvider)?;
    // The plan carries the original upstream cutoff. The installed-root
    // provider cannot substitute a deadline or renew it at this boundary.
    before(plan.cutoff)?;
    require_cloexec(&plan._archive)?;
    let result = observe(&plan._index, &root, plan.cutoff)?;
    before(plan.cutoff)?;
    Ok(ObservedInstalledTree { _plan: plan, _root: root, _entry: result })
}

impl ObservedInstalledTree {
    pub(in super::super) fn cutoff(&self) -> Instant { self._plan.cutoff }

    pub(in super::super) fn sample_frozen_runtime(
        &self, peer: &ChildPeer, runtime: &ProtectedFrozenRuntime, arm_by: Instant,
    ) -> Result<(), ()> {
        let cutoff = arm_by.min(self._plan.cutoff).min(runtime.cutoff());
        self._entry.unchanged(cutoff).map_err(|_| ())?;
        let file = self._entry.entry.try_clone().map_err(|_| ())?;
        require_cloexec(&file).map_err(|_| ())?;
        let pin = PinnedExecutable::pin(file, self._entry.digest, cutoff).map_err(|_| ())?;
        peer.observe_frozen_runtime(pin, runtime, cutoff).map_err(|_| ())?;
        self._entry.unchanged(cutoff).map_err(|_| ())
    }

    /// Samples the current main image of the already retained child. This
    /// does not attest its earlier image, runtime loads or receipt contents.
    pub(in super::super) fn sample_child_image(
        &self, peer: &ChildPeer, arm_by: Instant,
    ) -> Result<(), ()> {
        let cutoff = arm_by.min(self._plan.cutoff);
        self._entry.unchanged(cutoff).map_err(|_| ())?;
        // A temporary CLOEXEC alias of the same retained open file, never a
        // pathname lookup/substitution or a new caller-supplied SHA.
        let file = self._entry.entry.try_clone().map_err(|_| ())?;
        require_cloexec(&file).map_err(|_| ())?;
        before(cutoff).map_err(|_| ())?;
        let pin = PinnedExecutable::pin(file, self._entry.digest, cutoff).map_err(|_| ())?;
        peer.observe_executable(pin).map_err(|_| ())?;
        self._entry.unchanged(cutoff).map_err(|_| ())
    }
}

struct Plan<'a> {
    files: BTreeMap<&'a str, &'a Member>,
    directories: BTreeSet<&'a str>,
    digest: [u8; 32],
}

impl<'a> Plan<'a> {
    fn from_index(index: &'a Index) -> Result<Self, TreeError> {
        let mut directories = BTreeSet::from([""]);
        let mut files = BTreeMap::new();
        for item in &index.files {
            let path = item.path.as_str();
            if !safe_path(path) || path.split('/').count() > MAX_DEPTH
                || files.insert(path, item).is_some()
            {
                return Err(TreeError::Layout);
            }
            for (offset, _) in path.match_indices('/') { directories.insert(&path[..offset]); }
        }
        if files.len() + directories.len() > MAX_OBJECTS
            || directories.iter().any(|dir| files.contains_key(dir))
        {
            return Err(TreeError::Layout);
        }
        let entry = files.get(ENTRY).ok_or(TreeError::Layout)?;
        let digest = digest_bytes(&entry.sha256).map_err(|_| TreeError::Layout)?;
        Ok(Self { files, directories, digest })
    }
}

#[derive(Debug, PartialEq, Eq)]
struct Stamp {
    dev: u64, ino: u64, mode: u32, uid: u32, gid: u32, links: u64, size: u64,
    changed: (i64, i64), modified: (i64, i64),
}

impl Stamp {
    fn from(m: &Metadata) -> Self {
        Self { dev: m.dev(), ino: m.ino(), mode: m.mode(), uid: m.uid(), gid: m.gid(),
            links: m.nlink(), size: m.size(), changed: (m.ctime(), m.ctime_nsec()),
            modified: (m.mtime(), m.mtime_nsec()) }
    }
}

fn metadata(file: &File) -> Result<Metadata, TreeError> {
    file.metadata().map_err(|_| TreeError::Io)
}
fn stamp(file: &File) -> Result<Stamp, TreeError> { Ok(Stamp::from(&metadata(file)?)) }

fn require_cloexec(file: &File) -> Result<(), TreeError> {
    // SAFETY: borrowed live descriptor and read-only descriptor flag query.
    let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) };
    if flags < 0 { return Err(TreeError::Io); }
    if flags & libc::FD_CLOEXEC == 0 { return Err(TreeError::Layout); }
    Ok(())
}

fn refuse_file_capability(file: &File) -> Result<(), TreeError> {
    const KEY: &[u8] = b"security.capability\0";
    // SAFETY: borrowed live regular FD, NUL-terminated constant attribute
    // name, and size-only query that never copies out capability contents.
    let found = unsafe { libc::fgetxattr(file.as_raw_fd(), KEY.as_ptr().cast(),
                                        std::ptr::null_mut(), 0) };
    if found >= 0 { return Err(TreeError::Layout); }
    if io::Error::last_os_error().raw_os_error() == Some(libc::ENODATA) { return Ok(()); }
    // Do not infer absence if the exact filesystem can't answer.
    Err(TreeError::Unsupported)
}

fn safe_mode(meta: &Metadata) -> bool {
    // No set-id, sticky, group-write or other-write in this verifier's v1
    // policy. An owner-writable file is not continuously immutable.
    meta.mode() & 0o7022 == 0
}

fn before(cutoff: Instant) -> Result<(), TreeError> {
    if Instant::now() >= cutoff { Err(TreeError::Deadline) } else { Ok(()) }
}

#[repr(C)]
struct OpenHow { flags: u64, mode: u64, resolve: u64 }

fn rooted_open(dir: &File, component: &str, flags: libc::c_int) -> Result<File, TreeError> {
    // Callers pass only a verified single component or "." to re-open an
    // already retained directory. BENEATH rejects escapes independently.
    let name = CString::new(component).map_err(|_| TreeError::Layout)?;
    let how = OpenHow { flags: flags as u64, mode: 0,
        resolve: NO_XDEV | NO_MAGICLINKS | NO_SYMLINKS | BENEATH };
    // SAFETY: valid Linux openat2 structure, borrowed descriptor and name.
    let raw = unsafe { libc::syscall(libc::SYS_openat2, dir.as_raw_fd(), name.as_ptr(),
                                    &how, std::mem::size_of::<OpenHow>()) };
    if raw < 0 {
        return Err(openat2_error(io::Error::last_os_error().raw_os_error()));
    }
    // SAFETY: openat2 success transfers a fresh descriptor.
    Ok(unsafe { File::from_raw_fd(raw as libc::c_int) })
}

fn openat2_error(code: Option<libc::c_int>) -> TreeError {
    match code {
        Some(libc::ENOSYS | libc::EINVAL | libc::EPERM) => TreeError::Unsupported,
        _ => TreeError::Layout,
    }
}

fn proc_fd_dir() -> Result<File, TreeError> {
    let dir = File::open("/proc/self/fd").map_err(|_| TreeError::Unsupported)?;
    // SAFETY: borrowed directory, valid statfs result storage.
    let mut fs: libc::statfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstatfs(dir.as_raw_fd(), &mut fs) } != 0 || fs.f_type != PROC_SUPER_MAGIC {
        return Err(TreeError::Unsupported);
    }
    Ok(dir)
}

/// Reopen the exact object already type-checked through O_PATH. No second
/// package pathname open that could swap in a device, FIFO or different file.
fn read_regular(proc: &File, pinned: &File, expected: &Stamp) -> Result<File, TreeError> {
    let fd_name = CString::new(pinned.as_raw_fd().to_string()).map_err(|_| TreeError::Io)?;
    // SAFETY: self/fd is confirmed procfs, name is the still-retained
    // internal O_PATH FD. Follow that one kernel magic link deliberately.
    let raw = unsafe { libc::openat(proc.as_raw_fd(), fd_name.as_ptr(),
                                    libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NONBLOCK) };
    if raw < 0 { return Err(TreeError::Io); }
    // SAFETY: successful openat returns a fresh owned descriptor.
    let opened = unsafe { File::from_raw_fd(raw) };
    if &stamp(&opened)? != expected { return Err(TreeError::Changed); }
    require_cloexec(&opened)?;
    Ok(opened)
}

struct DirStream(*mut libc::DIR);
impl Drop for DirStream {
    fn drop(&mut self) {
        // SAFETY: the stream uniquely owns its opened directory FD.
        unsafe { libc::closedir(self.0); }
    }
}

fn names(dir: &File, cutoff: Instant) -> Result<BTreeSet<String>, TreeError> {
    let reopened = rooted_open(dir, ".", libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC)?;
    if stamp(&reopened)? != stamp(dir)? { return Err(TreeError::Changed); }
    let raw = reopened.into_raw_fd();
    // SAFETY: raw is a fresh directory FD, transferred on fdopendir success.
    let stream = unsafe { libc::fdopendir(raw) };
    if stream.is_null() {
        // SAFETY: fdopendir failed and did not consume the FD.
        drop(unsafe { File::from_raw_fd(raw) });
        return Err(TreeError::Io);
    }
    let stream = DirStream(stream);
    let mut names = BTreeSet::new();
    loop {
        before(cutoff)?;
        // SAFETY: private live DIR stream, only read by this function.
        let entry = unsafe {
            *libc::__errno_location() = 0;
            let entry = libc::readdir(stream.0);
            if entry.is_null() {
                if *libc::__errno_location() != 0 { return Err(TreeError::Io); }
                break;
            }
            CStr::from_ptr((*entry).d_name.as_ptr()).to_str().map_err(|_| TreeError::Layout)?
        };
        if matches!(entry, "." | "..") { continue; }
        if names.len() >= MAX_OBJECTS || entry.contains('/') || !safe_path(entry)
            || !names.insert(entry.to_owned())
        {
            return Err(TreeError::Layout);
        }
    }
    Ok(names)
}

fn verify_digest(file: &File, member: &Member, cutoff: Instant) -> Result<(), TreeError> {
    let expected = digest_bytes(&member.sha256).map_err(|_| TreeError::Layout)?;
    let mut hash = Sha256::new();
    let mut pos = 0_u64;
    let mut block = [0; 32 * 1024];
    while pos < member.size {
        before(cutoff)?;
        let want = (member.size - pos).min(block.len() as u64) as usize;
        let n = file.read_at(&mut block[..want], pos).map_err(|_| TreeError::Io)?;
        if n == 0 { return Err(TreeError::Changed); }
        hash.update(&block[..n]);
        pos += n as u64;
    }
    before(cutoff)?;
    let actual: [u8; 32] = hash.finalize().into();
    if actual == expected { Ok(()) } else { Err(TreeError::Digest) }
}

struct Pass<'a> {
    plan: &'a Plan<'a>, proc: &'a File, cutoff: Instant, hash: bool,
    objects: BTreeMap<String, Stamp>, entry: Option<File>,
}

impl<'a> Pass<'a> {
    fn collect(plan: &'a Plan<'a>, proc: &'a File, root: &File, cutoff: Instant, hash: bool)
        -> Result<Self, TreeError>
    {
        let mut pass = Self { plan, proc, cutoff, hash, objects: BTreeMap::new(), entry: None };
        pass.walk(root, "")?;
        if pass.objects.len() != plan.files.len() + plan.directories.len() {
            return Err(TreeError::Layout);
        }
        Ok(pass)
    }

    fn walk(&mut self, dir: &File, path: &str) -> Result<(), TreeError> {
        before(self.cutoff)?;
        let meta = metadata(dir)?;
        if !meta.is_dir() || !safe_mode(&meta) || !self.plan.directories.contains(path) {
            return Err(TreeError::Layout);
        }
        require_cloexec(dir)?;
        let start = Stamp::from(&meta);
        let listed = names(dir, self.cutoff)?;
        for name in &listed {
            let path = if path.is_empty() { name.clone() } else { format!("{path}/{name}") };
            let object = rooted_open(dir, name, libc::O_PATH | libc::O_CLOEXEC | libc::O_NOFOLLOW)?;
            let meta = metadata(&object)?;
            if meta.is_dir() {
                self.walk(&object, &path)?;
            } else {
                let member = self.plan.files.get(path.as_str()).ok_or(TreeError::Layout)?;
                let before = Stamp::from(&meta);
                if !meta.is_file() || meta.nlink() != 1 || meta.len() != member.size
                    || !safe_mode(&meta) || (path == ENTRY && meta.mode() & 0o111 == 0)
                {
                    return Err(TreeError::Layout);
                }
                // Type is resolved on the retained O_PATH FD before any
                // read-capable open. Even the second pass checks capability.
                let file = read_regular(self.proc, &object, &before)?;
                refuse_file_capability(&file)?;
                if self.hash { verify_digest(&file, member, self.cutoff)?; }
                if stamp(&file)? != before { return Err(TreeError::Changed); }
                if self.hash && path == ENTRY { self.entry = Some(file); }
                if self.objects.insert(path, before).is_some() { return Err(TreeError::Changed); }
            }
        }
        if names(dir, self.cutoff)? != listed || stamp(dir)? != start {
            return Err(TreeError::Changed);
        }
        if self.objects.insert(path.to_owned(), start).is_some() { return Err(TreeError::Changed); }
        before(self.cutoff)
    }
}

struct RetainedEntry { entry: File, digest: [u8; 32], original: Stamp }

impl RetainedEntry {
    fn unchanged(&self, cutoff: Instant) -> Result<(), TreeError> {
        before(cutoff)?;
        if stamp(&self.entry)? != self.original { return Err(TreeError::Changed); }
        before(cutoff)
    }
}

fn compare(mut first: Pass<'_>, again: Pass<'_>) -> Result<(File, Stamp), TreeError> {
    if first.objects != again.objects { return Err(TreeError::Changed); }
    let file = first.entry.take().ok_or(TreeError::Layout)?;
    let original = first.objects.remove(ENTRY).ok_or(TreeError::Layout)?;
    if original != stamp(&file)? { return Err(TreeError::Changed); }
    require_cloexec(&file)?;
    Ok((file, original))
}

fn observe(index: &Index, root: &File, cutoff: Instant) -> Result<RetainedEntry, TreeError> {
    before(cutoff)?;
    require_cloexec(root)?;
    let plan = Plan::from_index(index)?;
    let proc = proc_fd_dir()?;
    let first = Pass::collect(&plan, &proc, root, cutoff, true)?;
    let again = Pass::collect(&plan, &proc, root, cutoff, false)?;
    let (entry, original) = compare(first, again)?;
    before(cutoff)?;
    // A bounded sample is not continuous immutability. A future bootstrap
    // must retain/prove the same load root across exec and runtime loads.
    Ok(RetainedEntry { entry, digest: plan.digest, original })
}

#[cfg(test)]
mod tests {
    use super::super::{Archive, Member};
    use super::*;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::path::PathBuf;
    use std::time::Duration;

    struct Temp(PathBuf);
    impl Drop for Temp { fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); } }

    fn member(path: &str, bytes: &[u8], role: &str) -> Member {
        Member { path: path.into(), role: role.into(), size: bytes.len() as u64,
            sha256: format!("{:x}", Sha256::digest(bytes)) }
    }

    fn fixture() -> (Temp, PathBuf, File, Index) {
        let directory = Temp(std::env::temp_dir().join(format!("df-tree-{}", uuid::Uuid::new_v4())));
        fs::create_dir(&directory.0).unwrap();
        let root = directory.0.join("root");
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
        fs::create_dir(root.join("_internal")).unwrap();
        fs::set_permissions(root.join("_internal"), fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(root.join(ENTRY), b"not an executable program").unwrap();
        fs::set_permissions(root.join(ENTRY), fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(root.join("_internal/lib"), b"synthetic library bytes").unwrap();
        fs::set_permissions(root.join("_internal/lib"), fs::Permissions::from_mode(0o644)).unwrap();
        let index = Index {
            archive: Archive { basename: String::new(), size: 0, sha256: String::new() },
            build_sha: String::new(), entry: ENTRY.into(), platform: String::new(),
            resource_root: String::new(), role: String::new(), version: String::new(),
            files: vec![
                member("_internal/lib", b"synthetic library bytes", "runtime-member"),
                member(ENTRY, b"not an executable program", "sidecar-executable"),
            ],
        };
        let handle = File::open(&root).unwrap();
        (directory, root, handle, index)
    }

    fn cutoff() -> Instant { Instant::now() + Duration::from_secs(8) }

    #[test]
    fn exact_synthetic_tree_retains_only_its_scanned_entry_fd() {
        let (_temp, root, handle, index) = fixture();
        let matched = observe(&index, &handle, cutoff()).unwrap();
        assert_eq!(stamp(&matched.entry).ok(), stamp(&File::open(root.join(ENTRY)).unwrap()).ok());
        assert_eq!(matched.digest, digest_bytes(&index.files[1].sha256).unwrap());
    }

    #[test]
    fn retained_entry_cannot_rebaseline_after_its_tree_observation() {
        let (_temp, root, handle, index) = fixture();
        let at = cutoff();
        let matched = observe(&index, &handle, at).unwrap();
        assert!(matched.unchanged(at).is_ok());
        let entry = root.join(ENTRY);
        assert_eq!(fs::read(&entry).unwrap().as_slice(), b"not an executable program");
        // No content or inode change. Even a safe permission change differs
        // from the original sample and must not be silently re-pinned.
        fs::set_permissions(&entry, fs::Permissions::from_mode(0o710)).unwrap();
        assert_eq!(matched.unchanged(at).err(), Some(TreeError::Changed));
        assert_eq!(matched.unchanged(Instant::now()).err(), Some(TreeError::Deadline));
    }

    #[test]
    fn omitted_extra_hardlink_or_symlink_member_is_refused() {
        let (temp, root, handle, index) = fixture();
        let library = root.join("_internal/lib");
        let link = temp.0.join("link");
        fs::hard_link(&library, &link).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        fs::remove_file(&link).unwrap();
        fs::create_dir(root.join("extra")).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        fs::remove_dir(root.join("extra")).unwrap();
        fs::rename(&library, &link).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        std::os::unix::fs::symlink(&link, &library).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
    }

    #[test]
    fn no_provider_cannot_start_any_installed_observation() {
        assert_eq!(observe_installed_tree(None).err(), Some(TreeError::NoProvider));
    }

    #[test]
    fn expired_inherited_plan_refuses_before_checking_archive_descriptor() {
        let (_temp, _root, handle, index) = fixture();
        // SAFETY: borrowed fixture root is live; the new non-CLOEXEC FD
        // belongs only to this negative fixture and is owned immediately.
        let fd = unsafe { libc::dup(handle.as_raw_fd()) };
        assert!(fd >= 0);
        let archive = unsafe { File::from_raw_fd(fd) };
        assert_eq!(require_cloexec(&archive).err(), Some(TreeError::Layout));
        let plan = ArchiveWithIndex { _archive: archive, _index: index, cutoff: Instant::now() };
        let input = InstalledRootOffer { plan, root: handle };
        assert_eq!(observe_installed_tree(Some(input)).err(), Some(TreeError::Deadline));
    }

    #[test]
    fn unsafe_mode_fifo_or_inheritable_root_is_refused() {
        use std::os::unix::ffi::OsStrExt;
        let (_temp, root, handle, index) = fixture();
        let library = root.join("_internal/lib");
        fs::set_permissions(root.join("_internal"), fs::Permissions::from_mode(0o775)).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        fs::set_permissions(root.join("_internal"), fs::Permissions::from_mode(0o755)).unwrap();
        fs::set_permissions(&library, fs::Permissions::from_mode(0o666)).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        fs::remove_file(&library).unwrap();
        let fixed = CString::new(library.as_os_str().as_bytes()).unwrap();
        // SAFETY: creating a FIFO only at this unique fixture-owned path.
        assert_eq!(unsafe { libc::mkfifo(fixed.as_ptr(), 0o600) }, 0);
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Layout));
        fs::remove_file(&library).unwrap();
        fs::write(&library, b"synthetic library bytes").unwrap();
        fs::set_permissions(&library, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(observe(&index, &handle, cutoff()).is_ok());
        // SAFETY: dup borrows the known root; the fresh non-CLOEXEC copy is
        // deliberately created only in the fixture and wrapped immediately.
        let inherited = unsafe { libc::dup(handle.as_raw_fd()) };
        assert!(inherited >= 0);
        let inherited = unsafe { File::from_raw_fd(inherited) };
        assert_eq!(observe(&index, &inherited, cutoff()).err(), Some(TreeError::Layout));
    }

    #[test]
    fn same_length_wrong_digest_and_already_expired_cutoff_refuse() {
        let (_temp, root, handle, index) = fixture();
        assert_eq!(observe(&index, &handle, Instant::now()).err(), Some(TreeError::Deadline));
        let library = root.join("_internal/lib");
        let mut wrong = fs::read(&library).unwrap();
        wrong[0] ^= 1;
        fs::write(library, wrong).unwrap();
        assert_eq!(observe(&index, &handle, cutoff()).err(), Some(TreeError::Digest));
    }

    #[test]
    fn unavailable_openat2_is_a_blocker_not_a_fallback() {
        for code in [libc::ENOSYS, libc::EINVAL, libc::EPERM] {
            assert_eq!(openat2_error(Some(code)), TreeError::Unsupported);
        }
        assert_eq!(openat2_error(Some(libc::EXDEV)), TreeError::Layout);
    }

    #[test]
    fn in_place_equal_size_write_between_passes_changes_observation() {
        use std::fs::{FileTimes, OpenOptions};
        use std::time::UNIX_EPOCH;
        let (_temp, root, handle, index) = fixture();
        let plan = Plan::from_index(&index).unwrap();
        let proc = proc_fd_dir().unwrap();
        let at = cutoff();
        let first = Pass::collect(&plan, &proc, &handle, at, true).unwrap();
        let library = root.join("_internal/lib");
        let mut changed = fs::read(&library).unwrap();
        changed[0] ^= 1;
        fs::write(&library, changed).unwrap();
        // Deliberately different mtime without timing sleeps or filesystem
        // time-resolution assumptions; the FD still refers to the old inode.
        OpenOptions::new().write(true).open(&library).unwrap()
            .set_times(FileTimes::new().set_modified(UNIX_EPOCH + Duration::from_secs(123))).unwrap();
        let again = Pass::collect(&plan, &proc, &handle, at, false).unwrap();
        let prior = first.objects.get("_internal/lib").unwrap();
        let after = again.objects.get("_internal/lib").unwrap();
        assert_eq!((prior.dev, prior.ino, prior.size), (after.dev, after.ino, after.size));
        assert_eq!(compare(first, again).err(), Some(TreeError::Changed));
    }

    #[test]
    fn same_bytes_under_replaced_parent_fail_the_rooted_recheck() {
        let (temp, root, handle, index) = fixture();
        let plan = Plan::from_index(&index).unwrap();
        let proc = proc_fd_dir().unwrap();
        let at = cutoff();
        let first = Pass::collect(&plan, &proc, &handle, at, true).unwrap();
        fs::rename(root.join("_internal"), temp.0.join("first")).unwrap();
        fs::create_dir(root.join("_internal")).unwrap();
        fs::set_permissions(root.join("_internal"), fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(root.join("_internal/lib"), b"synthetic library bytes").unwrap();
        fs::set_permissions(root.join("_internal/lib"), fs::Permissions::from_mode(0o644)).unwrap();
        let again = Pass::collect(&plan, &proc, &handle, at, false).unwrap();
        assert_eq!(compare(first, again).err(), Some(TreeError::Changed));
    }
}
