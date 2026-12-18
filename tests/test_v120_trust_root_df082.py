import hashlib
import json
import os
from pathlib import Path

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.security.trust_root import (
    build_trust_manifest,
    verify_bundle,
    verify_release_bundle,
)


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "bundle"
    (root / "weights").mkdir(parents=True)
    roles = {"weights/model.gguf": "model", "notes.json": "evidence"}
    for name in roles:
        (root / name).write_bytes(b"same")
    return root, build_trust_manifest(root, roles, signing_key_id="release")


def test_valid_pinned_bundle_and_detached_signature(bundle):
    root, manifest = bundle
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()

    def verify(message, signature, key):
        return (message, signature, key) == (payload, "signature", "public")

    options = {
        "signature": "signature",
        "public_key": "public",
        "signature_verifier": verify,
    }
    result = verify_bundle(root, manifest, **options)
    assert result == verify_bundle(root, manifest, **options)
    assert (
        result["verified"]
        and result["signature_verified"]
        and len(result["checked_files"]) == 2
    )
    assert not result["revocation_checked"]
    manifest["files"][0]["role"] = "rubric"
    assert not verify_bundle(root, manifest, **options)["verified"]


@pytest.mark.parametrize(
    "change,code",
    [
        ("tamper", "sha256_mismatch"),
        ("rename", "missing_file"),
        ("remove", "missing_file"),
        ("extra", "unexpected_file"),
        ("swap", "role_mismatch"),
        ("version", "unknown_trust_root_version"),
        ("traversal", "unsafe_or_unreadable_path"),
        ("duplicate", "duplicate_file"),
    ],
)
def test_reject_changes(bundle, change, code):
    root, manifest = bundle
    path = root / "notes.json"
    if change == "tamper":
        path.write_bytes(b"edit")
    elif change == "rename":
        path.rename(root / "other.json")
    elif change == "remove":
        path.unlink()
    elif change == "extra":
        (root / "extra").touch()
        assert verify_bundle(root, manifest, strict=False, require_signature=False)["verified"]
    elif change == "swap":
        manifest["files"][1]["role"] = "dataset"
    elif change == "version":
        manifest["trust_root_version"] = "v999"
    elif change == "duplicate":
        manifest["files"].append(manifest["files"][0])
    else:
        manifest["files"][0]["relative_path"] = "../notes.json"
    report = verify_bundle(root, manifest, require_signature=False)
    assert not report["verified"]
    assert code in {finding["code"] for finding in report["findings"]}


def test_verify_bundle_requires_signature_by_default(bundle):
    root, manifest = bundle
    unsigned = verify_bundle(root, manifest)
    assert not unsigned["verified"]
    assert not unsigned["signature_verified"]
    assert "missing_signature" in {f["code"] for f in unsigned["findings"]}

    sig_only = verify_bundle(root, manifest, signature="sig")
    assert not sig_only["verified"]
    assert "missing_signature" in {f["code"] for f in sig_only["findings"]}

    key_only = verify_bundle(root, manifest, public_key="pub")
    assert not key_only["verified"]
    assert "missing_signature" in {f["code"] for f in key_only["findings"]}

    bad_sig = verify_bundle(
        root,
        manifest,
        signature="sig",
        public_key="pub",
        signature_verifier=lambda *_args: False,
    )
    assert not bad_sig["verified"]
    assert "invalid_signature" in {f["code"] for f in bad_sig["findings"]}

    explicit_hash_only = verify_bundle(root, manifest, require_signature=False)
    assert explicit_hash_only["verified"]
    assert not explicit_hash_only["signature_verified"]


def test_explicit_role_map_and_revocations(bundle):
    root, manifest = bundle
    roles = {"notes.json": "config", "weights/model.gguf": "model"}
    assert not verify_bundle(root, manifest, expected_roles=roles, require_signature=False)["verified"]
    receipt = verify_bundle(
        root,
        manifest,
        revoked_key_ids=["release"],
        revocation_checked_at="2026-01-01",
        require_signature=False,
    )
    assert receipt["revocation_checked"] and not receipt["verified"]
    assert receipt["revocation_checked_at"] == "2026-01-01"


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_links_fail_even_when_allowing_extras(bundle, link):
    root, manifest = bundle
    try:
        link(root / "notes.json", root / "extra")
    except OSError:
        if os.name == "nt" and link == os.symlink:
            pytest.skip("Windows symlink permission unavailable")
        raise
    assert not verify_bundle(root, manifest, strict=False, require_signature=False)["verified"]


def test_verify_cli(bundle, capsys, monkeypatch):
    root, manifest = bundle
    pin = root.parent / "pin.json"
    pin.write_text(json.dumps(manifest))
    args = ["verify-bundle", str(root), str(pin), "--json"]

    # Unsigned CLI invocation fails closed.
    assert main(args) == 1
    unsigned_out = json.loads(capsys.readouterr().out)
    assert not unsigned_out["verified"]
    assert "missing_signature" in {f["code"] for f in unsigned_out["findings"]}

    # Signed CLI invocation via pinned public key + adjacent .minisig passes.
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    Path(f"{pin}.minisig").write_text("trusted-minisig", encoding="utf-8")
    monkeypatch.setenv("DATAFORGE_TRUST_PUBLIC_KEY", "RWT-TEST-PUBKEY")
    monkeypatch.setattr(
        "dataforge_workbench.security.trust_root.verify_minisign_signature",
        lambda msg, sig, key: (msg, sig, key) == (payload, "trusted-minisig", "RWT-TEST-PUBKEY"),
    )
    assert main(args) == 0
    signed_out = json.loads(capsys.readouterr().out)
    assert signed_out["verified"] and signed_out["signature_verified"]

    snapshot = root.parent / "keys.json"
    snapshot.write_text(json.dumps({"revoked_key_ids": ["release"]}))
    assert main([*args, "--revocations", str(snapshot)]) == 1
    assert not json.loads(capsys.readouterr().out)["verified"]


def test_verify_cli_rejects_ambiguous_revocations(bundle, capsys):
    root, manifest = bundle
    pin = root.parent / "pin.json"
    pin.write_text(json.dumps(manifest))
    revocations = root.parent / "keys.json"
    revocations.write_text('{"revoked_key_ids":["release"],"revoked_key_ids":[]}')
    assert (
        main(
            [
                "verify-bundle",
                str(root),
                str(pin),
                "--revocations",
                str(revocations),
                "--json",
            ]
        )
        == 1
    )
    assert not json.loads(capsys.readouterr().out)["ok"]


def _build_release_dir(tmp_path):
    release_dir = tmp_path / "release-assets"
    release_dir.mkdir()
    assets_data = {
        "DataForge_1.2.1_aarch64.dmg": b"dmg-binary-payload-v121",
        "DataForge_1.2.1_amd64.deb": b"deb-binary-payload-v121",
    }
    entries = []
    sums_lines = []
    for filename, content in sorted(assets_data.items()):
        (release_dir / filename).write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        platform = "macos" if filename.endswith(".dmg") else "linux"
        arch = "aarch64" if platform == "macos" else "x86_64"
        entries.append(
            {
                "platform": platform,
                "arch": arch,
                "filename": filename,
                "sha256": digest,
            }
        )
        sums_lines.append(f"{digest}  {filename}\n")
    release_bytes = json.dumps({"version": "1.2.1", "assets": entries}).encode("utf-8")
    sums_bytes = "".join(sums_lines).encode("utf-8")
    (release_dir / "RELEASE.json").write_bytes(release_bytes)
    (release_dir / "SHA256SUMS.txt").write_bytes(sums_bytes)
    (release_dir / "RELEASE.json.minisig").write_text(
        f"sig:{hashlib.sha256(release_bytes).hexdigest()}", encoding="utf-8"
    )
    (release_dir / "SHA256SUMS.txt.minisig").write_text(
        f"sig:{hashlib.sha256(sums_bytes).hexdigest()}", encoding="utf-8"
    )

    def verifier(payload: bytes, sig: str, pub: str) -> bool:
        return pub == "RWT-RELEASE-PUB" and sig == f"sig:{hashlib.sha256(payload).hexdigest()}"

    return release_dir, verifier


def test_verify_release_bundle_passes_for_valid_layout(tmp_path):
    release_dir, verifier = _build_release_dir(tmp_path)
    report = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert report["verified"] is True
    assert report["version"] == "1.2.1"
    assert report["signature_verified"] is True
    assert report["release_json_signature_verified"] is True
    assert report["sha256sums_signature_verified"] is True
    assert len(report["checked_files"]) == 2

    # Partial release directory (e.g. only macOS installer downloaded) also verifies.
    (release_dir / "DataForge_1.2.1_amd64.deb").unlink()
    partial = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert partial["verified"] is True
    assert len(partial["checked_files"]) == 1


def test_verify_release_bundle_fails_closed_on_one_byte_tamper_and_missing_sig(tmp_path):
    release_dir, verifier = _build_release_dir(tmp_path)

    # 1. Missing public key fails closed.
    no_key = verify_release_bundle(release_dir, public_key=None, signature_verifier=verifier)
    assert not no_key["verified"]
    assert "missing_signature" in {f["code"] for f in no_key["findings"]}

    # 2. 1-byte tamper of installer fails closed.
    dmg = release_dir / "DataForge_1.2.1_aarch64.dmg"
    original_dmg = dmg.read_bytes()
    dmg.write_bytes(original_dmg[:-1] + bytes([original_dmg[-1] ^ 0x01]))
    tampered_asset = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert not tampered_asset["verified"]
    assert "sha256_mismatch" in {f["code"] for f in tampered_asset["findings"]}
    dmg.write_bytes(original_dmg)

    # 3. Unexpected extra file fails closed.
    extra = release_dir / "malicious.exe"
    extra.write_bytes(b"oops")
    extra_report = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert not extra_report["verified"]
    assert "unexpected_file" in {f["code"] for f in extra_report["findings"]}
    extra.unlink()

    # 4. 1-byte tamper of RELEASE.json fails signature verification closed.
    rel_json = release_dir / "RELEASE.json"
    rel_bytes = rel_json.read_bytes()
    rel_json.write_bytes(rel_bytes.replace(b"1.2.1", b"1.2.2"))
    tampered_meta = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert not tampered_meta["verified"]
    assert not tampered_meta["release_json_signature_verified"]
    assert "invalid_signature" in {f["code"] for f in tampered_meta["findings"]}

    # 5. Missing .minisig fails closed.
    (release_dir / "SHA256SUMS.txt.minisig").unlink()
    missing_sig = verify_release_bundle(
        release_dir, public_key="RWT-RELEASE-PUB", signature_verifier=verifier
    )
    assert not missing_sig["verified"]
    assert "missing_file" in {f["code"] for f in missing_sig["findings"]}
