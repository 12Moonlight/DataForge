import json
import os

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.security.trust_root import build_trust_manifest, verify_bundle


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
        assert verify_bundle(root, manifest, strict=False)["verified"]
    elif change == "swap":
        manifest["files"][1]["role"] = "dataset"
    elif change == "version":
        manifest["trust_root_version"] = "v999"
    elif change == "duplicate":
        manifest["files"].append(manifest["files"][0])
    else:
        manifest["files"][0]["relative_path"] = "../notes.json"
    report = verify_bundle(root, manifest)
    assert not report["verified"]
    assert code in {finding["code"] for finding in report["findings"]}


def test_explicit_role_map_and_revocations(bundle):
    root, manifest = bundle
    roles = {"notes.json": "config", "weights/model.gguf": "model"}
    assert not verify_bundle(root, manifest, expected_roles=roles)["verified"]
    receipt = verify_bundle(
        root, manifest, revoked_key_ids=["release"], revocation_checked_at="2026-01-01"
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
    assert not verify_bundle(root, manifest, strict=False)["verified"]


def test_verify_cli(bundle, capsys):
    root, manifest = bundle
    pin = root.parent / "pin.json"
    pin.write_text(json.dumps(manifest))
    args = ["verify-bundle", str(root), str(pin), "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["verified"]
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
