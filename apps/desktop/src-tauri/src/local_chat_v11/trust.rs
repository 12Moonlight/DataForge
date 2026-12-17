//! Private validation prerequisite for an independently signed Linux component
//! inventory. Installer metadata is not an installed file or child pin.

use crate::{app_updater, parse_strict_json};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::os::unix::fs::{FileExt, MetadataExt};
use std::time::Instant;

pub(super) mod installed_tree {
    //! Bounded observation of the complete installed sidecar tree under a
    //! retained rooted directory. It never creates installation/Owner authority.

    use super::{digest_bytes, safe_label, safe_path, ArchiveWithIndex, Index, Member, ENTRY};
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

    fn names(dir: &File, parent: &str, cutoff: Instant) -> Result<BTreeSet<String>, TreeError> {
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
        let runtime = parent == "_internal" || parent.starts_with("_internal/");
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
            if names.len() >= MAX_OBJECTS || entry.contains('/') || !safe_label(entry, runtime)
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
            let listed = names(dir, path, self.cutoff)?;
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
            if names(dir, path, self.cutoff)? != listed || stamp(dir)? != start {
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
        fn exact_tree_accepts_an_internal_runtime_filename_with_spaces() {
            let (_temp, root, handle, mut index) = fixture();
            let name = "_internal/Lorem ipsum.txt";
            fs::rename(root.join("_internal/lib"), root.join(name)).unwrap();
            index.files[0].path = name.into();
            assert!(observe(&index, &handle, cutoff()).is_ok());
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
}

#[path = "../local_chat_v11_build_release_assertion.rs"]
mod build_release_assertion;
mod private_qa {
    //! Evidence-only private Linux QA, never a public update or launch permit.
    //! An independently approved exact QA build and public verification key must
    //! be supplied out of band by a trusted provider. No issuer is installed.
    use super::{
        canonical, lower_hex, numeric_version, structure_body, verify_archive, Archive,
        ArchiveWithIndex, File, IndexError, Instant, ReleaseFields, MAX_ARCHIVE, MAX_MANIFEST, MAX_SIG,
        PLATFORM,
    };
    use crate::parse_strict_json;
    use minisign_verify::{PublicKey, Signature};
    use serde::Deserialize;
    use std::os::fd::AsRawFd;

    const QA_BUILD_DOMAIN: &[u8] = b"dataforge.desktop.private-qa.build-release.v1\0";
    const QA_INVENTORY_DOMAIN: &[u8] = b"dataforge.desktop.private-qa.installed-inventory.v1\0";
    const PRIVATE_REPO: &str = "rikkurea-boop/Data-Forge";
    const PRIVATE_REPO_ID: &str = "1413389598";
    const QA_CHANNEL: &str = "qa-private";
    const MAX_QA_BUILD: usize = 8 * 1024;

    #[derive(Debug, PartialEq, Eq)]
    pub(super) enum QaError { NoProvider, Deadline, Encoding, Scope, Key, Signature, Archive }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct QaBuildReceipt {
        archive: Archive,
        build_sha: String,
        builder_image_sha256: String,
        channel: String,
        platform: String,
        source_repository: String,
        source_repository_id: String,
        version: String,
    }

    // These are independent expected values, never parsed out of the candidate's
    // own receipt. This plain shape carries no permission to verify/launch.
    struct ApprovedQaFacts {
        archive: Archive,
        build_sha: String,
        builder_image_sha256: String,
        version: String,
    }

    /// No constructor from argv, environment, renderer, repo labels, raw
    /// artifact metadata, or signature supplied by the candidate. The future
    /// native operator provider must supply these exact pins and original cutoff.
    pub(super) struct ApprovedPrivateQaBuild {
        expected: ApprovedQaFacts,
        separate_verifier_b64: String,
        cutoff: Instant,
    }

    /// Retains evidence only, deliberately not an InstalledRootOffer, updater
    /// `ExpectedRelease`, production launcher, installed custody or Owner proof.
    pub(super) struct VerifiedPrivateQaArtifact {
        _artifact: ArchiveWithIndex,
    }

    fn before(cutoff: Instant) -> Result<(), QaError> {
        if Instant::now() >= cutoff { Err(QaError::Deadline) } else { Ok(()) }
    }

    fn scoped_body<'a>(whole: &'a [u8], domain: &[u8], max: usize) -> Result<&'a [u8], QaError> {
        if whole.len() > max { return Err(QaError::Encoding); }
        whole.strip_prefix(domain).and_then(|body| body.strip_suffix(b"\n"))
            .filter(|body| !body.is_empty()).ok_or(QaError::Encoding)
    }

    fn build_fields(body: &[u8], expected: &ApprovedQaFacts) -> Result<ReleaseFields, QaError> {
        let value = parse_strict_json(body).map_err(|_| QaError::Encoding)?;
        let mut compact = Vec::with_capacity(body.len());
        canonical(&value, &mut compact).map_err(|_| QaError::Encoding)?;
        if compact.as_slice() != body { return Err(QaError::Encoding); }
        let receipt: QaBuildReceipt = serde_json::from_value(value).map_err(|_| QaError::Encoding)?;
        if receipt.source_repository != PRIVATE_REPO || receipt.source_repository_id != PRIVATE_REPO_ID
            || receipt.platform != PLATFORM || receipt.channel != QA_CHANNEL
            || !lower_hex(&receipt.build_sha, 40) || !lower_hex(&receipt.builder_image_sha256, 64)
            || !numeric_version(&receipt.version) || receipt.archive.size == 0
            || receipt.archive.size > MAX_ARCHIVE || !lower_hex(&receipt.archive.sha256, 64)
            || receipt.archive.basename != format!("DataForge_{}_amd64.deb", receipt.version)
            || receipt.build_sha != expected.build_sha || receipt.version != expected.version
            || receipt.builder_image_sha256 != expected.builder_image_sha256
            || receipt.archive != expected.archive
        {
            return Err(QaError::Scope);
        }
        Ok(ReleaseFields { build_sha: receipt.build_sha, version: receipt.version, archive: receipt.archive })
    }

    const KEY_ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

    /// Minisign public-key wire format is 2 algorithm bytes, 8 key ID bytes,
    /// and 32 Ed25519 public-key bytes. Compare the actual verification key,
    /// not its mutable envelope/identifier. Exactly 42 bytes need no padding.
    fn public_key_identity(encoded: &str) -> Result<[u8; 32], QaError> {
        let encoded = encoded.trim().as_bytes();
        if encoded.len() != 56 { return Err(QaError::Key); }
        let digit = |byte: u8| KEY_ALPHABET.iter().position(|c| *c == byte)
            .map(|index| index as u8).ok_or(QaError::Key);
        let mut key = [0_u8; 42];
        for (part, decoded) in encoded.chunks_exact(4).zip(key.chunks_exact_mut(3)) {
            let (a, b, c, d) = (digit(part[0])?, digit(part[1])?, digit(part[2])?, digit(part[3])?);
            decoded[0] = (a << 2) | (b >> 4);
            decoded[1] = (b << 4) | (c >> 2);
            decoded[2] = (c << 6) | d;
        }
        if &key[..2] != b"Ed" && &key[..2] != b"ED" { return Err(QaError::Key); }
        key[10..].try_into().map_err(|_| QaError::Key)
    }

    fn distinct_qa_key(approved: &str, public_stable: Option<&str>) -> Result<PublicKey, QaError> {
        // Reading the same compiled public-stable anchor here is deny-only.
        // Missing or malformed baseline also closes the private QA path.
        if public_key_identity(approved)? == public_key_identity(public_stable.ok_or(QaError::Key)?)? {
            return Err(QaError::Key);
        }
        PublicKey::from_base64(approved.trim()).map_err(|_| QaError::Key)
    }

    fn verify_receipt(key: &PublicKey, bytes: &[u8], sig: &str) -> Result<(), QaError> {
        if sig.is_empty() || sig.len() > MAX_SIG { return Err(QaError::Signature); }
        let signature = Signature::decode(sig.trim()).map_err(|_| QaError::Signature)?;
        key.verify(bytes, &signature, false).map_err(|_| QaError::Signature)
    }

    /// Both original QA envelopes must be signed by the separately approved key.
    /// This never reads an app path or upgrades evidence into a runtime permit.
    pub(super) fn verify_private_qa_artifact(
        approval: Option<ApprovedPrivateQaBuild>, archive: File,
        assertion: (&[u8], &str), inventory: (&[u8], &str),
    ) -> Result<VerifiedPrivateQaArtifact, QaError> {
        let ApprovedPrivateQaBuild { expected, separate_verifier_b64, cutoff } =
            approval.ok_or(QaError::NoProvider)?;
        before(cutoff)?;
        let build_body = scoped_body(assertion.0, QA_BUILD_DOMAIN, MAX_QA_BUILD)?;
        let index_body = scoped_body(inventory.0, QA_INVENTORY_DOMAIN, MAX_MANIFEST)?;
        let key = distinct_qa_key(&separate_verifier_b64, option_env!("DATAFORGE_MINISIGN_PUBKEY"))?;
        before(cutoff)?;
        verify_receipt(&key, assertion.0, assertion.1)?;
        before(cutoff)?;
        let release = build_fields(build_body, &expected)?;
        before(cutoff)?;
        verify_receipt(&key, inventory.0, inventory.1)?;
        before(cutoff)?;
        let index = structure_body(index_body, &release).map_err(|_| QaError::Scope)?;
        before(cutoff)?;
        // SAFETY: only queries descriptor flags on the borrowed live archive.
        let flags = unsafe { libc::fcntl(archive.as_raw_fd(), libc::F_GETFD) };
        if flags < 0 || flags & libc::FD_CLOEXEC == 0 { return Err(QaError::Archive); }
        verify_archive(&archive, &index.archive, cutoff).map_err(|error| match error {
            IndexError::Deadline => QaError::Deadline,
            _ => QaError::Archive,
        })?;
        before(cutoff)?;
        Ok(VerifiedPrivateQaArtifact { _artifact: ArchiveWithIndex { _archive: archive, _index: index, cutoff } })
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use serde_json::{json, Value};
        use std::{io::Read, os::fd::OwnedFd, os::unix::net::UnixStream};

        fn facts() -> (ApprovedQaFacts, Value) {
            let build_sha = "a".repeat(40);
            let builder_image_sha256 = "b".repeat(64);
            let archive = Archive { basename: "DataForge_1.2.3_amd64.deb".into(),
                size: 34, sha256: "c".repeat(64) };
            let version = "1.2.3".to_string();
            let receipt = json!({
                "archive": {"basename": archive.basename, "size": archive.size, "sha256": archive.sha256},
                "build_sha": build_sha, "builder_image_sha256": builder_image_sha256,
                "channel": QA_CHANNEL, "platform": PLATFORM, "source_repository": PRIVATE_REPO,
                "source_repository_id": PRIVATE_REPO_ID, "version": version,
            });
            (ApprovedQaFacts { archive, build_sha, builder_image_sha256, version }, receipt)
        }

        fn compact(value: &Value) -> Vec<u8> {
            let mut bytes = Vec::new();
            canonical(value, &mut bytes).unwrap();
            bytes
        }

        #[test]
        fn private_build_shape_keeps_repo_id_build_image_and_exact_deb_pinned() {
            let (expected, good) = facts();
            assert!(build_fields(&compact(&good), &expected).is_ok()); // no signature or issuer
            for (field, value) in [
                ("source_repository", json!("rikkurea-boop/DataForge")),
                ("source_repository_id", json!("1477549279")),
                ("channel", json!("stable")),
                ("channel", json!("private-linux-x64-qa")),
                ("platform", json!("linux/arm64")),
                ("build_sha", json!("9".repeat(40))),
                ("builder_image_sha256", json!("9".repeat(64))),
            ] {
                let mut wrong = good.clone();
                wrong[field] = value;
                assert!(matches!(build_fields(&compact(&wrong), &expected), Err(QaError::Scope)));
            }
            for (field, value) in [
                ("size", json!(35)), ("sha256", json!("e".repeat(64))),
                ("basename", json!("DataForge_1.2.3_amd64.AppImage")),
            ] {
                let mut wrong = good.clone();
                wrong["archive"][field] = value;
                assert!(matches!(build_fields(&compact(&wrong), &expected), Err(QaError::Scope)));
            }
        }

        #[test]
        fn legacy_public_and_cross_qa_domains_are_not_interchangeable() {
            let old = b"dataforge.desktop.build-release.v1\0{}\n";
            let old_inventory = b"dataforge.desktop.installed-inventory.v1\0{}\n";
            let build = [QA_BUILD_DOMAIN, b"{}\n"].concat();
            let inventory = [QA_INVENTORY_DOMAIN, b"{}\n"].concat();
            assert_eq!(scoped_body(&build, QA_BUILD_DOMAIN, MAX_QA_BUILD).unwrap(), b"{}");
            assert!(scoped_body(old, QA_BUILD_DOMAIN, MAX_QA_BUILD).is_err());
            assert!(scoped_body(old_inventory, QA_INVENTORY_DOMAIN, MAX_MANIFEST).is_err());
            assert!(scoped_body(&build, QA_INVENTORY_DOMAIN, MAX_MANIFEST).is_err());
            assert!(scoped_body(&inventory, QA_BUILD_DOMAIN, MAX_QA_BUILD).is_err());
            assert!(super::super::body(&inventory).is_err()); // public parser stays fixed
        }

        #[test]
        fn absent_approval_is_closed_even_with_well_formed_private_payload() {
            let (_, draft) = facts();
            let body = compact(&draft);
            let asserted = [QA_BUILD_DOMAIN, body.as_slice(), b"\n"].concat();
            let (unapproved, mut witness) = UnixStream::pair().unwrap();
            witness.set_nonblocking(true).unwrap();
            let archive = File::from(OwnedFd::from(unapproved));
            let mut byte = [0_u8; 1];
            assert_eq!(witness.read(&mut byte).unwrap_err().kind(), std::io::ErrorKind::WouldBlock);
            assert!(matches!(
                verify_private_qa_artifact(None, archive, (&asserted, ""), (b"", "")),
                Err(QaError::NoProvider),
            ));
            assert_eq!(witness.read(&mut byte).unwrap(), 0);
        }

        #[test]
        fn changing_a_minisign_key_id_does_not_make_the_same_key_a_separate_authority() {
            // Wire-format examples only; no private key, signature or issuer.
            const ORIGINAL: &str = "RWQAAAAAAAAAABERERERERERERERERERERERERERERERERERERERERER";
            const REWRAPPED: &str = "RWQBAAAAAAAAABERERERERERERERERERERERERERERERERERERERERER";
            assert_ne!(ORIGINAL, REWRAPPED);
            assert_eq!(public_key_identity(ORIGINAL).unwrap(), public_key_identity(REWRAPPED).unwrap());
            assert!(matches!(distinct_qa_key(REWRAPPED, Some(ORIGINAL)), Err(QaError::Key)));
            let retagged = REWRAPPED.replacen("RWQ", "RUQ", 1); // Ed -> ED, key bytes unchanged
            assert_eq!(public_key_identity(&retagged).unwrap(), public_key_identity(ORIGINAL).unwrap());
            assert!(matches!(distinct_qa_key(&retagged, Some(ORIGINAL)), Err(QaError::Key)));
            assert!(matches!(distinct_qa_key(REWRAPPED, None), Err(QaError::Key)));
        }
    }
}
use build_release_assertion::{verify_build_release, ApprovedBuild, ExpectedRelease};

const DOMAIN: &[u8] = b"dataforge.desktop.installed-inventory.v1\0";
const ROLE: &str = "pyinstaller-onedir-sidecar";
const PLATFORM: &str = "linux/x86_64";
const RESOURCE_ROOT: &str = "dataforge-sidecar/dist/dataforge-sidecar";
const ENTRY: &str = "dataforge-sidecar";
const MAX_MANIFEST: usize = 1024 * 1024;
const MAX_SIG: usize = 16 * 1024;
const MAX_ARCHIVE: u64 = 512 * 1024 * 1024;
const MAX_BYTES: u64 = 250 * 1024 * 1024;
const MAX_FILES: usize = 2048;
const MAX_PATH: usize = 240;

#[derive(Debug, PartialEq, Eq)]
enum IndexError { Signature, Encoding, Shape, BuildMismatch, ArchiveMismatch, Deadline, Io }

#[derive(Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Archive { basename: String, size: u64, sha256: String }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Member { path: String, role: String, sha256: String, size: u64 }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Index {
    archive: Archive,
    build_sha: String,
    entry: String,
    files: Vec<Member>,
    platform: String,
    resource_root: String,
    role: String,
    version: String,
}

/// Metadata compared by the structure parser; not an authority or a deadline.
/// Only the sealed build assertion can supply the actual verifier's witness.
struct ReleaseFields { build_sha: String, version: String, archive: Archive }

/// Only a verified archive and an inventory plan. No PinnedExecutable,
/// installed-tree observation, package launch or Owner issuance follows.
struct ArchiveWithIndex { _archive: File, _index: Index, cutoff: Instant }

fn scoped_archive_basename(name: &str, version: &str) -> bool {
    ["amd64", "x86_64"].iter().any(|arch| {
        [".AppImage", ".deb"].iter().any(|ext| name == format!("DataForge_{version}_{arch}{ext}"))
    })
}

fn lower_hex(s: &str, length: usize) -> bool {
    s.len() == length && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn digest_bytes(s: &str) -> Result<[u8; 32], IndexError> {
    if !lower_hex(s, 64) { return Err(IndexError::Shape); }
    let mut bytes = [0; 32];
    for (i, chunk) in s.as_bytes().chunks_exact(2).enumerate() {
        let number = |b| match b { b'0'..=b'9' => b - b'0', _ => b - b'a' + 10 };
        bytes[i] = number(chunk[0]) * 16 + number(chunk[1]);
    }
    Ok(bytes)
}

fn numeric_version(s: &str) -> bool {
    let mut parts = s.split('.');
    (0..3).all(|_| parts.next().is_some_and(|part| part.parse::<u32>().ok()
        .is_some_and(|n| n.to_string() == part))) && parts.next().is_none()
}

fn safe_label(part: &str, runtime: bool) -> bool {
    !matches!(part, "" | "." | "..")
        && part.len() <= MAX_PATH
        && (runtime || !part.contains(' '))
        && part.split(' ').all(|word| !word.is_empty() && word.bytes().all(|b|
            b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'+')))
}

fn safe_path(s: &str) -> bool {
    s.len() <= MAX_PATH && s.split('/').all(|part| safe_label(part, s.starts_with("_internal/")))
}

#[test]
fn spaces_are_only_allowed_between_runtime_words() {
    assert!(safe_path("_internal/setuptools/Lorem ipsum.txt"));
    for bad in ["dataforge sidecar", "other/a b", "_internal/ a", "_internal/a ",
                "_internal/a  b", "_internal/a\tb", "_internal/../a b"] {
        assert!(!safe_path(bad));
    }
}

// Serialize a lexical key order without depending on serde_json's optional
// preserve_order feature. Validated schema strings are ASCII-only.
fn canonical(value: &Value, out: &mut Vec<u8>) -> Result<(), IndexError> {
    match value {
        Value::Object(fields) => {
            out.push(b'{');
            let mut keys: Vec<_> = fields.keys().collect();
            keys.sort_unstable();
            for (i, key) in keys.into_iter().enumerate() {
                if i > 0 { out.push(b','); }
                serde_json::to_writer(&mut *out, key).map_err(|_| IndexError::Encoding)?;
                out.push(b':');
                canonical(fields.get(key).ok_or(IndexError::Encoding)?, out)?;
            }
            out.push(b'}');
        }
        Value::Array(values) => {
            out.push(b'[');
            for (i, member) in values.iter().enumerate() {
                if i > 0 { out.push(b','); }
                canonical(member, out)?;
            }
            out.push(b']');
        }
        other => serde_json::to_writer(&mut *out, other).map_err(|_| IndexError::Encoding)?,
    }
    Ok(())
}

fn body(payload: &[u8]) -> Result<&[u8], IndexError> {
    if payload.len() > MAX_MANIFEST { return Err(IndexError::Encoding); }
    payload.strip_prefix(DOMAIN).and_then(|p| p.strip_suffix(b"\n"))
        .filter(|p| !p.is_empty()).ok_or(IndexError::Encoding)
}

fn structure(payload: &[u8], expected: &ReleaseFields) -> Result<Index, IndexError> {
    structure_body(body(payload)?, expected)
}

fn structure_body(body: &[u8], expected: &ReleaseFields) -> Result<Index, IndexError> {
    let value = parse_strict_json(body).map_err(|_| IndexError::Encoding)?;
    let index: Index = serde_json::from_value(value.clone()).map_err(|_| IndexError::Shape)?;
    let mut compact = Vec::with_capacity(body.len());
    canonical(&value, &mut compact)?;
    if compact.as_slice() != body { return Err(IndexError::Encoding); }
    if index.role != ROLE || index.platform != PLATFORM || index.resource_root != RESOURCE_ROOT
        || index.entry != ENTRY || !numeric_version(&index.version)
        || !lower_hex(&index.build_sha, 40) || index.archive.size == 0
        || index.archive.size > MAX_ARCHIVE || !lower_hex(&index.archive.sha256, 64)
        || !scoped_archive_basename(&index.archive.basename, &index.version)
        || index.files.is_empty() || index.files.len() > MAX_FILES
    {
        return Err(IndexError::Shape);
    }
    if index.version != expected.version || index.build_sha != expected.build_sha
        || index.archive != expected.archive
    {
        return Err(IndexError::BuildMismatch);
    }
    let mut total = 0_u64;
    let mut previous = None;
    let mut entry = false;
    let mut names = BTreeSet::new();
    let mut dirs = BTreeMap::new();
    for item in &index.files {
        let path = item.path.as_str();
        if !safe_path(path) || previous.is_some_and(|prior| prior >= path)
            || !names.insert(path.to_ascii_lowercase()) || !lower_hex(&item.sha256, 64)
        {
            return Err(IndexError::Shape);
        }
        for (i, _) in path.match_indices('/') {
            let prefix = &path[..i];
            if let Some(old) = dirs.insert(prefix.to_ascii_lowercase(), prefix) {
                if old != prefix { return Err(IndexError::Shape); }
            }
        }
        let is_entry = path == ENTRY;
        let expected_role = if is_entry { "sidecar-executable" } else { "runtime-member" };
        if item.role != expected_role || (is_entry && item.size == 0)
        {
            return Err(IndexError::Shape);
        }
        total = total.checked_add(item.size).filter(|bytes| *bytes <= MAX_BYTES)
            .ok_or(IndexError::Shape)?;
        entry |= is_entry;
        previous = Some(path);
    }
    if !entry || dirs.keys().any(|p| names.contains(p)) { return Err(IndexError::Shape); }
    Ok(index)
}

fn verify_archive(file: &File, archive: &Archive, cutoff: Instant) -> Result<(), IndexError> {
    let before = file.metadata().map_err(|_| IndexError::Io)?;
    if !before.is_file() || before.len() != archive.size || before.nlink() == 0 {
        return Err(IndexError::ArchiveMismatch);
    }
    let expected = digest_bytes(&archive.sha256)?;
    let mut sha = Sha256::new();
    let mut position = 0;
    let mut buffer = [0; 32 * 1024];
    while position < archive.size {
        if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
        let width = (archive.size - position).min(buffer.len() as u64) as usize;
        let n = file.read_at(&mut buffer[..width], position).map_err(|_| IndexError::Io)?;
        if n == 0 { return Err(IndexError::ArchiveMismatch); }
        sha.update(&buffer[..n]);
        position += n as u64;
    }
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    let after = file.metadata().map_err(|_| IndexError::Io)?;
    let digest: [u8; 32] = sha.finalize().into();
    if digest != expected || before.len() != after.len() || before.dev() != after.dev()
        || before.ino() != after.ino() || before.ctime() != after.ctime()
        || before.ctime_nsec() != after.ctime_nsec() || before.mtime() != after.mtime()
        || before.mtime_nsec() != after.mtime_nsec() || before.nlink() != after.nlink()
    {
        return Err(IndexError::ArchiveMismatch);
    }
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    Ok(())
}

/// This has no production caller or trusted installed release-pin issuer.
/// Existing RELEASE.json is not accepted by this domain. Even success is
/// not permission to open paths, promote a child or call Owner.
fn verified_index(
    expected: ExpectedRelease, archive: File, payload: &[u8], sig: &str,
) -> Result<ArchiveWithIndex, IndexError> {
    let (fields, cutoff) = expected.fields_and_cutoff();
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    body(payload)?;
    if sig.is_empty() || sig.len() > MAX_SIG { return Err(IndexError::Signature); }
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    app_updater::verify_installed_inventory_signature(payload, sig).map_err(|_| IndexError::Signature)?;
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    let index = structure(payload, fields)?;
    if Instant::now() >= cutoff { return Err(IndexError::Deadline); }
    verify_archive(&archive, &index.archive, cutoff)?;
    // Move the result forward with the assertion's original absolute cutoff;
    // the earlier witness is consumed even when verification refuses.
    Ok(ArchiveWithIndex { _archive: archive, _index: index, cutoff })
}

/// The independently approved build and its custodied installed root must
/// come from the same trusted provider. No path, raw caller FD, updater
/// receipt, renderer value or observation can construct this in production.
pub(super) struct ApprovedInstalledRelease {
    build: ApprovedBuild,
    root: File,
}

#[derive(Debug, PartialEq, Eq)]
pub(super) enum InstalledPreflightError { NoProvider, Build, Index, Tree }

/// Verification only; no launch permit, child assertion or Owner receipt.
/// The caller must obtain the approved input before opening a child control
/// channel or transferring the one-use loader offer. Both bound signatures
/// and the held archive are checked before inspecting installed member bytes.
pub(super) fn observe_signed_installation(
    approved: Option<ApprovedInstalledRelease>,
    archive: File,
    assertion: (&[u8], &str),
    inventory: (&[u8], &str),
) -> Result<installed_tree::ObservedInstalledTree, InstalledPreflightError> {
    let ApprovedInstalledRelease { build, root } =
        approved.ok_or(InstalledPreflightError::NoProvider)?;
    let expected = verify_build_release(Some(build), assertion.0, assertion.1)
        .map_err(|_| InstalledPreflightError::Build)?;
    let plan = verified_index(expected, archive, inventory.0, inventory.1)
        .map_err(|_| InstalledPreflightError::Index)?;
    installed_tree::observe_installed_tree(Some(installed_tree::InstalledRootOffer { plan, root }))
        .map_err(|_| InstalledPreflightError::Tree)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unsigned_input_without_an_installed_provider_is_rejected_and_closed() {
        use std::io::Read;
        use std::os::fd::OwnedFd;
        use std::os::unix::net::UnixStream;

        let (unapproved, mut incoming) = UnixStream::pair().unwrap();
        incoming.set_nonblocking(true).unwrap();
        let archive = File::from(OwnedFd::from(unapproved));
        let mut probe = [0_u8; 1];
        assert_eq!(incoming.read(&mut probe).unwrap_err().kind(), std::io::ErrorKind::WouldBlock);
        let result = observe_signed_installation(
            None, archive, (b"not a signed build assertion", ""),
            (b"not an installed inventory", ""),
        );
        assert!(matches!(result, Err(InstalledPreflightError::NoProvider)));
        assert_eq!(incoming.read(&mut probe).unwrap(), 0);
    }
    use serde_json::json;

    fn fixture() -> (ReleaseFields, Value) {
        let archive = Archive { basename: "DataForge_1.1.0_amd64.AppImage".into(),
            size: 10, sha256: "a".repeat(64) };
        let expected = ReleaseFields { build_sha: "1".repeat(40), version: "1.1.0".into(), archive };
        let value = json!({
            "archive": {"basename": expected.archive.basename, "size": expected.archive.size,
                        "sha256": expected.archive.sha256},
            "build_sha": expected.build_sha, "entry": ENTRY, "platform": PLATFORM,
            "resource_root": RESOURCE_ROOT, "role": ROLE, "version": expected.version,
            "files": [
                {"path": "_internal/lib.so", "role": "runtime-member", "sha256": "3".repeat(64), "size": 5},
                {"path": ENTRY, "role": "sidecar-executable", "sha256": "4".repeat(64), "size": 5}
            ],
        });
        (expected, value)
    }

    fn bytes(value: &Value) -> Vec<u8> {
        let mut bytes = DOMAIN.to_vec();
        canonical(value, &mut bytes).unwrap();
        bytes.push(b'\n');
        bytes
    }

    #[test]
    fn structural_fixture_does_not_supply_installed_trust() {
        let (expected, value) = fixture();
        let plan = bytes(&value);
        assert!(structure(&plan, &expected).is_ok()); // syntax only
        assert_eq!(structure(br#"{"version":"1.1.0","assets":[]}"#, &expected).err(),
                   Some(IndexError::Encoding));
        let archive = File::open("/dev/null").unwrap(); // never read on bad signature
        let witness = ExpectedRelease::fixture_only(expected, Instant::now()
            + std::time::Duration::from_secs(5));
        assert_eq!(verified_index(witness, archive, &plan, "invalid").err(), Some(IndexError::Signature));
    }

    #[test]
    fn original_build_cutoff_beats_inventory_bytes_and_signature() {
        let (fields, _value) = fixture();
        let witness = ExpectedRelease::fixture_only(fields, Instant::now());
        let archive = File::open("/dev/null").unwrap(); // never read on expiry
        assert_eq!(verified_index(witness, archive, b"", "invalid").err(), Some(IndexError::Deadline));
    }

    #[test]
    fn wrong_immutable_build_and_artifact_fail_despite_same_version() {
        let (expected, mut value) = fixture();
        value["build_sha"] = json!("2".repeat(40));
        assert_eq!(structure(&bytes(&value), &expected).err(), Some(IndexError::BuildMismatch));
        value["build_sha"] = json!(expected.build_sha);
        value["archive"]["sha256"] = json!("b".repeat(64));
        assert_eq!(structure(&bytes(&value), &expected).err(), Some(IndexError::BuildMismatch));
    }

    #[test]
    fn paths_which_escape_collide_alias_or_replace_the_role_fail_closed() {
        let (expected, good) = fixture();
        for path in ["../outside", "/etc/passwd", "_internal\\lib.so", "_internal//lib.so",
                     "_internal/./lib.so", "dataforge-sidecar/child"] {
            let mut case = good.clone();
            case["files"][0]["path"] = json!(path);
            assert_eq!(structure(&bytes(&case), &expected).err(), Some(IndexError::Shape));
        }
        let mut case = good.clone();
        case["files"][1]["role"] = json!("runtime-member");
        assert_eq!(structure(&bytes(&case), &expected).err(), Some(IndexError::Shape));
        let mut case = good.clone();
        let upper = json!({"path":"_INTERNAL/other", "role":"runtime-member",
                           "sha256":"b".repeat(64), "size":5});
        case["files"].as_array_mut().unwrap().insert(0, upper);
        assert_eq!(structure(&bytes(&case), &expected).err(), Some(IndexError::Shape));
    }
}
