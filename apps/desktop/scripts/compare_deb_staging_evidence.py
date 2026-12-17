"""Opt-in offline QA: compare staged canonical rows with an exact pinned .deb.

This comparison does not sign, emit a signature input, verify installed
files, or authorize a build. A match covers path, role, size and digest in
the canonical inventory, not mode or UID/GID equality. Both underlying
readers separately enforce their own admissible file/mode policies.
"""
from __future__ import annotations

import hashlib
import json
import sys
import zlib

import build_installed_inventory as staging
import prepare_build_release_evidence as expected_input
import read_deb_installed_inventory as deb

REPORT_KIND = "unsigned-deb-staging-comparison-v1"


def compare(staged_root, archive_path, pin: staging.Identity, approved):
    """Return a diagnostic match only; no report is available on refusal."""
    # Obtain staged bytes directly, not from the staged-evidence envelope.
    # That envelope never proves archive membership, even with the same pin.
    staged = staging.generate(staged_root, pin, approved)
    archived = deb.read_inventory(archive_path, pin, approved)
    if staged != archived:
        raise staging.Refused("staged inventory differs from the pinned Debian archive")
    return dict(
        evidence_kind=REPORT_KIND,
        signed=False,
        build_sha=pin.build_sha,
        version=pin.version,
        archive=dict(basename=pin.basename, sha256=pin.archive_sha, size=pin.archive_size),
        canonical_inventory_sha256=hashlib.sha256(archived).hexdigest(),
        matched_fields=["path", "role", "size", "sha256"],
    )


def main(argv):
    if len(argv) != 4:
        raise staging.Refused("usage: compare_deb_staging_evidence.py /absolute/stage /absolute/deb /absolute/expected.json")
    staging._require_linux()
    pin, approved = expected_input._expectations(argv[3])
    report = compare(argv[1], argv[2], pin, approved)
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (OSError, RecursionError, TypeError, ValueError, zlib.error):
        raise SystemExit("unsigned Debian staging comparison refused") from None
