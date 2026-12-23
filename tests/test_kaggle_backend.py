"""Hermetic tests for Kaggle Cloud GPU backend & security/privacy gates."""

from __future__ import annotations

import base64
import json
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dataforge_workbench.security.secrets import (
    InMemorySecretBackend,
    SECRET_KAGGLE_CREDENTIALS,
    WorkspaceSecretVault,
    is_allowed_secret_slot,
    redact_secret_text,
)
from dataforge_workbench.studio.compute import ComputeLaunchRequest
from dataforge_workbench.studio.kaggle import (
    KaggleApiClient,
    KaggleComputeBackend,
    _assert_private_payload,
    _parse_kaggle_credentials,
    _validate_https_host,
    safe_extract_kaggle_zip,
    scan_outbound_kaggle_payload,
    wrap_kaggle_runner_script,
)
from dataforge_workbench.studio.models import KaggleConfig, StudioError
from dataforge_workbench.studio.preflight import (
    KAGGLE_T4_X2_USABLE_VRAM_GB,
    estimate_kaggle_working_gb,
    estimate_training_vram,
)


def _make_vault(workspace: Path, raw_secret: str) -> WorkspaceSecretVault:
    backend = InMemorySecretBackend()
    vault = WorkspaceSecretVault(workspace, backend=backend)
    vault.set_text(SECRET_KAGGLE_CREDENTIALS, raw_secret)
    return vault


def test_kaggle_private_enforcement_fail_closed() -> None:
    assert _assert_private_payload({"is_private": True})["isPrivate"] is True
    assert "is_private" not in _assert_private_payload({"is_private": True})
    with pytest.raises(StudioError, match="Public Kaggle uploads are blocked"):
        _assert_private_payload({"isPrivate": False})
    with pytest.raises(StudioError, match="Public Kaggle uploads are blocked"):
        _assert_private_payload({"is_private": False})

    # Post-push response with isPrivate=False must fail closed
    def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
        if "/kernels/push" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            assert payload["isPrivate"] is True
            return 200, {}, json.dumps({"ref": "alice/runner", "isPrivate": False}).encode("utf-8")
        return 404, {}, b"{}"

    client = KaggleApiClient(
        creds={"auth_type": "basic", "username": "alice", "key": "a" * 32},
        transport=fake_transport,
    )
    with pytest.raises(StudioError, match="privacy check failed"):
        client.push_private_kernel(
            owner="alice",
            slug="runner",
            code_text="print('ok')",
            dataset_sources=["alice/ds"],
            spec_id="gpu_t4_x2",
            enable_internet=True,
        )


def test_kaggle_secret_slot_redaction_and_outbound_scan() -> None:
    assert is_allowed_secret_slot(SECRET_KAGGLE_CREDENTIALS)
    tok = "KGAT_abc123def456ghi789"
    assert tok not in redact_secret_text(f"token={tok}")
    raw_hex = "0123456789abcdef0123456789abcdef"
    assert raw_hex not in redact_secret_text(f'{{"key": "{raw_hex}"}}')
    assert "secretpass" not in redact_secret_text("https://alice:secretpass@www.kaggle.com/api/v1")

    with pytest.raises(StudioError, match="HTTPS"):
        _validate_https_host("http://www.kaggle.com/api/v1")
    with pytest.raises(StudioError, match="embedded credentials"):
        _validate_https_host("https://alice:pass@www.kaggle.com/api/v1")
    with pytest.raises(StudioError, match="untrusted"):
        _validate_https_host("https://evil.example/upload", allow_transfer=True)

    with pytest.raises(StudioError, match=r"\.secrets"):
        scan_outbound_kaggle_payload(code_text="open('.secrets/hf_token')", metadata={})
    with pytest.raises(StudioError, match="active workspace secret"):
        scan_outbound_kaggle_payload(code_text=f"x='{raw_hex}'", metadata={}, extra_secrets=(raw_hex,))

    parsed = _parse_kaggle_credentials(json.dumps({"username": "alice", "key": raw_hex}))
    assert parsed == {"auth_type": "basic", "username": "alice", "key": raw_hex}
    assert _parse_kaggle_credentials(tok) == {"auth_type": "bearer", "token": tok}


def test_kaggle_blob_put_does_not_forward_authorization_to_gcs() -> None:
    seen: list[tuple[str, str, dict[str, str]]] = []
    api_key = "b" * 32
    expected_basic = base64.b64encode(f"alice:{api_key}".encode()).decode()

    def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
        seen.append((method, url, dict(headers)))
        if "/blobs/upload" in url:
            assert headers["Authorization"] == f"Basic {expected_basic}"
            return 200, {}, json.dumps({
                "token": "tok-1",
                "createUrl": "https://storage.googleapis.com/bucket/signed?sig=1",
            }).encode()
        if "storage.googleapis.com" in url:
            assert "Authorization" not in headers
            return 200, {}, b""
        return 404, {}, b"{}"

    with tempfile.TemporaryDirectory() as td:
        sample = Path(td) / "train.jsonl"
        sample.write_text('{"text":"hi"}\n', encoding="utf-8")
        client = KaggleApiClient(
            creds={"auth_type": "basic", "username": "alice", "key": api_key},
            transport=fake_transport,
        )
        assert client.upload_blob(sample) == "tok-1"
    assert len(seen) == 2


def test_safe_extract_kaggle_zip_blocks_traversal_symlink_exec_and_pickle() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        # 1. Path traversal
        z_trav = root / "trav.zip"
        with zipfile.ZipFile(z_trav, "w") as zf:
            zf.writestr("../escape.txt", "nope")
        with pytest.raises((StudioError, ValueError)):
            safe_extract_kaggle_zip(z_trav, root / "out1")

        # 2. POSIX symlink
        z_sym = root / "sym.zip"
        with zipfile.ZipFile(z_sym, "w") as zf:
            zi = zipfile.ZipInfo("link")
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with pytest.raises(StudioError, match="symlink"):
            safe_extract_kaggle_zip(z_sym, root / "out2")

        # 3. Executable .py blocked
        z_py = root / "py.zip"
        with zipfile.ZipFile(z_py, "w") as zf:
            zf.writestr("evil.py", "print(1)")
        with pytest.raises(StudioError, match="Executable"):
            safe_extract_kaggle_zip(z_py, root / "out3")

        # 4. Pickle blocked in Tier 1
        z_pt = root / "pt.zip"
        with zipfile.ZipFile(z_pt, "w") as zf:
            zf.writestr("optimizer.pt", b"\x80\x04")
        with pytest.raises(StudioError, match="Pickle"):
            safe_extract_kaggle_zip(z_pt, root / "out4", allow_tier2_pickles=False)

        # 5. Clean safetensors archive succeeds
        z_ok = root / "ok.zip"
        with zipfile.ZipFile(z_ok, "w") as zf:
            zf.writestr("adapter_config.json", '{"r": 16}')
        extracted = safe_extract_kaggle_zip(z_ok, root / "out5")
        assert len(extracted) == 1
        assert extracted[0].name == "adapter_config.json"


def test_kaggle_backend_launch_poll_replay_and_single_gpu_pin() -> None:
    calls: list[str] = []
    status_seq = iter(["queued", "running", "complete"])
    events_seen: list[dict[str, Any]] = []
    pushed_code: list[str] = []

    def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
        calls.append(f"{method} {url}")
        if "/datasets/status/" in url:
            return 404, {}, b"{}"
        if "/blobs/upload" in url:
            return 200, {}, json.dumps({
                "token": "tok-x",
                "createUrl": "https://storage.googleapis.com/b/obj",
            }).encode()
        if "storage.googleapis.com/b/obj" in url:
            return 200, {}, b""
        if "/datasets/create/new" in url:
            return 200, {}, json.dumps({"ref": "alice/dataforge-studio-stage", "isPrivate": True}).encode()
        if "/kernels/push" in url:
            data = json.loads((body or b"{}").decode("utf-8"))
            assert data["isPrivate"] is True
            assert data["machineShape"] == "NvidiaTeslaT4"
            pushed_code.append(data["text"])
            return 200, {}, json.dumps({
                "ref": "alice/dataforge-studio-runner",
                "versionNumber": 3,
                "isPrivate": True,
                "url": "https://www.kaggle.com/code/alice/dataforge-studio-runner",
            }).encode()
        if "/kernels/status" in url:
            if len(pushed_code) == 0:
                return 404, {}, b"{}"
            return 200, {}, json.dumps({"status": next(status_seq)}).encode()
        if "/kernels/output" in url:
            return 200, {}, json.dumps({
                "log": 'DATAFORGE_EVENT:{"event":"train_step","step":10,"loss":1.23}\n',
                "files": [],
            }).encode()
        return 404, {}, b"{}"

    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        vault = _make_vault(ws, json.dumps({"username": "alice", "key": "c" * 32}))
        cfg = KaggleConfig(username="alice", poll_interval_seconds=5)
        backend = KaggleComputeBackend(
            get_kaggle_config=lambda: cfg,
            secret_vault=vault,
            transport=fake_transport,
            sleep_fn=lambda _: None,
        )
        res = backend.launch(
            ComputeLaunchRequest(
                script="print('hello')\n",
                uploads=(("dataset.jsonl", b'{"text":"a"}\n'),),
                download_dir=ws / "dl",
                runtime_spec="gpu_t4_x2",
                on_event=events_seen.append,
            )
        )
        assert res["ok"] is True
        assert res["kaggle_status"] == "complete"
        assert pushed_code
        assert 'os.environ["CUDA_VISIBLE_DEVICES"] = "0"' in pushed_code[0]
        assert 'os.environ.setdefault("HF_HOME", "/kaggle/temp/huggingface")' in pushed_code[0]
        assert any(e.get("event") == "kaggle_pushed" for e in events_seen)
        assert any(e.get("event") == "kaggle_poll" for e in events_seen)
        assert any(e.get("event") == "train_step" and e.get("step") == 10 for e in events_seen)


def test_kaggle_preflight_disk_cap_and_per_gpu_vram() -> None:
    fits = estimate_kaggle_working_gb(base_model="Qwen/Qwen2.5-3B-Instruct", lora_r=16)
    assert fits["status"] == "fits"
    exceeds = estimate_kaggle_working_gb(
        base_model="Qwen/Qwen2.5-14B-Instruct",
        export_format="hf_merged",
    )
    assert exceeds["status"] == "exceeds"

    vram_14b = estimate_training_vram(
        base_model="Qwen/Qwen2.5-14B-Instruct",
        quantization_mode="4bit",
        gradient_checkpointing="standard",
        available_vram_gb=KAGGLE_T4_X2_USABLE_VRAM_GB,
        known_model_params_b=14.0,
    )
    assert vram_14b["status"] in {"tight", "exceeds"}
    assert "CUDA_VISIBLE_DEVICES" in wrap_kaggle_runner_script("x=1", dataset_slug="df-s", pin_single_gpu=True)
