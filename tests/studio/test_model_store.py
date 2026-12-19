import hashlib
import json
import os
import struct

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.studio import model_store as store
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.service import StudioService

GGUF = struct.pack("<4sIQQ", b"GGUF", 3, 1, 2) + bytes(32)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("DATAFORGE_MODEL_STORE_DIR", raising=False)
    return tmp_path


def test_config_precedence(home, monkeypatch):
    default = home / (
        "Local/DataForge/models" if os.name == "nt" else ".dataforge/models"
    )
    assert store.model_root() == default
    assert store.model_store_set_dir(home / "shared")["source"] == "config"
    assert store.model_root() == home / "shared"
    monkeypatch.setenv("DATAFORGE_MODEL_STORE_DIR", str(home / "env"))
    assert store.model_root() == home / "env"
    assert store.model_store_set_dir(None)["source"] == "env"
    monkeypatch.delenv("DATAFORGE_MODEL_STORE_DIR")
    assert store.model_root() == default


def test_inventory_and_zero_copy(home):
    service = StudioService(home / "workspace")
    for root in (store.model_root(), service.hf_dir / "models"):
        folder = root / "snapshot"
        folder.mkdir(parents=True)
        (folder / "test-Q4_K_M.gguf").write_bytes(GGUF)
        body = json.dumps(
            {
                "kind": "model",
                "files": [
                    {
                        "path": "test-Q4_K_M.gguf",
                        "size": len(GGUF),
                        "sha256": hashlib.sha256(GGUF).hexdigest(),
                    }
                ],
            }
        ).encode()
        (folder / "manifest.json").write_bytes(body)
    external = home / "standalone.gguf"
    external.write_bytes(GGUF)
    inode = external.stat().st_ino
    service.register_external_model_path(external)
    service.register_external_model_path(external)
    result = service.list_local_models()
    assert result["registered_paths"] == [str(external)]
    models = {m["source"]: m for m in result["models"]}
    assert set(models) == {"global", "workspace", "external"}
    assert all(m["runnable_gguf"] for m in models.values())
    assert (
        models["global"]["snapshot_id"]
        == hashlib.sha256(b"snapshot\0" + body).hexdigest()
    )
    assert models["workspace"]["quantization"] == "Q4_K_M"
    assert (
        models["external"]["snapshot_id"]
        == hashlib.sha256(b"external\0" + str(external).encode()).hexdigest()
    )
    service.unregister_external_model_path(external)
    assert len(service.list_local_models()["models"]) == 2
    assert external.stat().st_ino == inode and len(list(home.rglob("*.gguf"))) == 3


def test_scan_read_only_and_bounded(home):
    custom = home / "custom"
    custom.mkdir()
    (custom / "adapter_model.safetensors").write_bytes(b"weights")
    nested = custom.joinpath(*["sub"] * (store.MAX_DEPTH + 1))
    nested.mkdir(parents=True)
    (nested / "deep.gguf").write_bytes(GGUF)
    cache = home / ".cache/huggingface/hub/models--org--name/snapshots/rev"
    cache.mkdir(parents=True)
    (cache / "model.safetensors").write_bytes(b"weights")
    downloads = home / "Downloads"
    downloads.mkdir()
    (downloads / "model.gguf").write_bytes(GGUF)
    result = store.scan_external_models([str(custom)])
    assert sorted(m["format"] for m in result["models"]) == [
        ".gguf",
        ".safetensors",
        "adapter",
    ]
    assert not any(m["runnable_gguf"] for m in result["models"])
    assert not (home / ".dataforge").exists()
    store.register_external_model_path(custom)
    assert [m["format"] for m in store.list_local_models(home)["models"]] == ["adapter"]


def test_reject_links_empty_and_unapproved(home):
    model = home / "model.gguf"
    model.touch()
    with pytest.raises(StudioError):
        store.register_external_model_path(model)
    model.write_bytes(GGUF)
    link = home / "alias.gguf"
    try:
        link.symlink_to(model)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError):
        store.register_external_model_path(link)
    assert not store.list_local_models(home)["models"]
    store.register_external_model_path(model)
    model.unlink()
    model.symlink_to(home / "missing")
    assert not store.list_local_models(home)["models"]
    store.unregister_external_model_path(model)


def test_cli(home, capsys):
    def run(*args):
        assert main(["hf", *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    assert run("model-store-get-config")["source"] == "default"
    assert (
        run("model-store-set-dir", "--directory", str(home / "shared"))["source"]
        == "config"
    )
    assert run("model-store-set-dir", "--reset")["source"] == "default"
    model = home / "custom.gguf"
    model.write_bytes(GGUF)
    assert run("scan-external-models", "--folder", str(home))["models"][0][
        "path"
    ] == str(model)
    assert run("register-external-model-path", str(model))["registered"]
    assert run("list-local-models", "--workspace", str(home))["models"][0][
        "runnable_gguf"
    ]
    assert not run("unregister-external-model-path", str(model))["registered"]
