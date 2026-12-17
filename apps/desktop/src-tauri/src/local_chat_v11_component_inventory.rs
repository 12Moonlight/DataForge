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

#[path = "local_chat_v11_installed_tree.rs"]
pub(super) mod installed_tree;

#[path = "local_chat_v11_build_release_assertion.rs"]
mod build_release_assertion;
#[path = "local_chat_v11_private_qa.rs"]
mod private_qa;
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

fn safe_path(s: &str) -> bool {
    !s.is_empty() && s.len() <= MAX_PATH && s.split('/').all(|part| {
        !matches!(part, "" | "." | "..")
            && part.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'+'))
    })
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
