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
