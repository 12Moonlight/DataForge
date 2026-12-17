//! Build-scoped approval of a release archive, not proof of installed bytes,
//! runtime dependencies, child/Owner authority or permission to launch.

use super::{canonical, lower_hex, numeric_version, scoped_archive_basename,
            Archive, ReleaseFields, MAX_ARCHIVE, MAX_SIG, PLATFORM};
use crate::{app_updater, parse_strict_json};
use serde::Deserialize;
use std::time::Instant;

const DOMAIN: &[u8] = b"dataforge.desktop.build-release.v1\0";
const MAX_ASSERTION: usize = 8 * 1024;
const REPOSITORY: &str = "rikkurea-boop/DataForge";
const REPOSITORY_ID: &str = "1477549279";
const CHANNEL: &str = "stable";

#[derive(Debug, PartialEq, Eq)]
pub(super) enum BuildError { NoProvider, Deadline, Encoding, Signature, Shape, Scope }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BuildRelease {
    archive: Archive,
    build_sha: String,
    channel: String,
    platform: String,
    source_repository: String,
    source_repository_id: String,
    version: String,
}

/// Future trusted build policy supplies these expectations independently
/// of the assertion being checked. There is no production issuer here.
/// The fixed repository identity and Linux scope are compiled policy.
pub(super) struct ApprovedBuild {
    build_sha: String,
    channel: String,
    version: String,
    cutoff: Instant,
}

/// One signed build-to-archive association and its original local deadline.
/// Private fields keep bare parsed metadata from becoming this witness.
pub(super) struct ExpectedRelease {
    fields: ReleaseFields,
    cutoff: Instant,
}

impl ExpectedRelease {
    pub(super) fn fields_and_cutoff(&self) -> (&ReleaseFields, Instant) {
        (&self.fields, self.cutoff)
    }

    #[cfg(test)]
    pub(super) fn fixture_only(fields: ReleaseFields, cutoff: Instant) -> Self {
        Self { fields, cutoff }
    }
}

fn body(input: &[u8]) -> Result<&[u8], BuildError> {
    if input.len() > MAX_ASSERTION { return Err(BuildError::Encoding); }
    input.strip_prefix(DOMAIN).and_then(|b| b.strip_suffix(b"\n"))
        .filter(|b| !b.is_empty()).ok_or(BuildError::Encoding)
}

fn before(cutoff: Instant) -> Result<(), BuildError> {
    if Instant::now() >= cutoff { Err(BuildError::Deadline) } else { Ok(()) }
}

fn parse_scoped(input: &[u8], expected: &ApprovedBuild) -> Result<ReleaseFields, BuildError> {
    before(expected.cutoff)?;
    let raw = body(input)?;
    let value = parse_strict_json(raw).map_err(|_| BuildError::Encoding)?;
    let mut compact = Vec::with_capacity(raw.len());
    canonical(&value, &mut compact).map_err(|_| BuildError::Encoding)?;
    if compact.as_slice() != raw { return Err(BuildError::Encoding); }
    let signed: BuildRelease = serde_json::from_value(value).map_err(|_| BuildError::Shape)?;
    if !lower_hex(&signed.build_sha, 40) || !numeric_version(&signed.version)
        || signed.archive.size == 0 || signed.archive.size > MAX_ARCHIVE
        || !lower_hex(&signed.archive.sha256, 64)
        || !scoped_archive_basename(&signed.archive.basename, &signed.version)
    {
        return Err(BuildError::Shape);
    }
    if signed.source_repository != REPOSITORY || signed.source_repository_id != REPOSITORY_ID
        || signed.platform != PLATFORM || signed.channel != CHANNEL
        || signed.channel != expected.channel || signed.build_sha != expected.build_sha
        || signed.version != expected.version
    {
        return Err(BuildError::Scope);
    }
    before(expected.cutoff)?;
    Ok(ReleaseFields { build_sha: signed.build_sha, version: signed.version, archive: signed.archive })
}

pub(super) fn verify_build_release(
    approved: Option<ApprovedBuild>, input: &[u8], detached_signature: &str,
) -> Result<ExpectedRelease, BuildError> {
    // No self-admission from a release assertion, unsigned generator or
    // legacy RELEASE.json. A missing real issuer cannot start this path.
    let approved = approved.ok_or(BuildError::NoProvider)?;
    before(approved.cutoff)?;
    body(input)?;
    if detached_signature.is_empty() || detached_signature.len() > MAX_SIG {
        return Err(BuildError::Signature);
    }
    before(approved.cutoff)?;
    // Existing fixed build key; domain is part of the signed exact bytes.
    // No fixture key, environment override or cross-format parser fallback.
    app_updater::verify_installed_inventory_signature(input, detached_signature)
        .map_err(|_| BuildError::Signature)?;
    let fields = parse_scoped(input, &approved)?;
    // This opaque result is issued only after the signature and scope checks,
    // never by the parser or from a separately supplied/renewed timeout.
    Ok(ExpectedRelease { fields, cutoff: approved.cutoff })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use std::time::Duration;

    fn fixture() -> (ApprovedBuild, Value) {
        let pin = ApprovedBuild { build_sha: "1".repeat(40), channel: CHANNEL.into(),
            version: "1.1.0".into(), cutoff: Instant::now() + Duration::from_secs(5) };
        let value = json!({
            "archive": {"basename":"DataForge_1.1.0_amd64.AppImage","sha256":"a".repeat(64),"size":12},
            "build_sha": pin.build_sha, "channel": pin.channel, "platform": PLATFORM,
            "source_repository": REPOSITORY, "source_repository_id": REPOSITORY_ID, "version": pin.version
        });
        (pin, value)
    }

    fn encode(value: &Value) -> Vec<u8> {
        let mut payload = DOMAIN.to_vec();
        canonical(value, &mut payload).unwrap();
        payload.push(b'\n');
        payload
    }

    #[test]
    fn matching_fixture_shape_is_not_authority_without_provider_and_signature() {
        let (pin, value) = fixture();
        let payload = encode(&value);
        let parsed = parse_scoped(&payload, &pin).unwrap(); // structural check only
        assert_eq!(parsed.archive.size, 12);
        assert_eq!(verify_build_release(None, &payload, "invalid").err(), Some(BuildError::NoProvider));
        assert_eq!(verify_build_release(Some(pin), &payload, "invalid").err(), Some(BuildError::Signature));
    }

    #[test]
    fn expired_original_approval_refuses_before_signature() {
        let (mut pin, value) = fixture();
        let payload = encode(&value);
        assert!(parse_scoped(&payload, &pin).is_ok()); // structural control only
        pin.cutoff = Instant::now();
        assert_eq!(verify_build_release(Some(pin), &payload, "invalid").err(), Some(BuildError::Deadline));
    }

    #[test]
    fn correct_version_and_archive_do_not_self_approve_a_wrong_build() {
        let (pin, mut value) = fixture();
        value["build_sha"] = json!("2".repeat(40));
        assert_eq!(parse_scoped(&encode(&value), &pin).err(), Some(BuildError::Scope));
        value.as_object_mut().unwrap().remove("build_sha");
        assert_eq!(parse_scoped(&encode(&value), &pin).err(), Some(BuildError::Shape));
    }

    #[test]
    fn wrong_channel_repository_identity_and_unrecognized_domains_refuse() {
        let (pin, good) = fixture();
        for (name, other) in [("channel", "nightly"),
                ("source_repository", "rikkurea-boop/Data-Forge"),
                ("source_repository_id", "1477549280"), ("platform", "linux/arm64")]
        {
            let mut changed = good.clone();
            changed[name] = json!(other);
            assert_eq!(parse_scoped(&encode(&changed), &pin).err(), Some(BuildError::Scope));
        }
        assert_eq!(parse_scoped(br#"{"version":"1.1.0","assets":[]}"#, &pin).err(),
                   Some(BuildError::Encoding));
        let mut extra = good;
        extra["inventory_sha256"] = json!("3".repeat(64));
        assert_eq!(parse_scoped(&encode(&extra), &pin).err(), Some(BuildError::Shape));
    }
}
