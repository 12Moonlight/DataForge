"""Offline checks for Colab cleanup, generated workers and launcher paths."""

import ast
import json
import os
from unittest.mock import Mock, call, patch

import pytest

from dataforge_workbench.studio.colab import ColabApiClient
from dataforge_workbench.studio.compute import ColabComputeBackend
from dataforge_workbench.studio.finetune import (
    FinetuneJobConfig,
    render_unsloth_training_script,
    write_unsloth_notebook,
)
from dataforge_workbench.studio.finetune_export import render_model_export_script
from dataforge_workbench.studio.finetune_templates import _render_colab_runtime_prelude
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.steering import (
    render_steering_compare_script,
    render_steering_extract_script,
)
from dataforge_workbench.studio.telemetry import (
    colab_launcher_path,
    render_colab_launcher_guard,
    to_jupyter_contents_path,
)


@pytest.fixture
def backend():
    return ColabComputeBackend(
        get_config=Mock(), token_store=Mock(), client_factory_getter=Mock()
    )


def release(backend, client, suppress=False):
    return backend.release_runtime(
        client=client, token="old", runtime_name="gpu", suppress_errors=suppress
    )


@patch("dataforge_workbench.studio.compute.time.sleep")
def test_verified_retry(sleep, backend):
    client = Mock()
    client.list_runtimes.side_effect = [[{"name": "gpu"}], [{"name": "other"}]]
    assert release(backend, client)
    assert client.method_calls == [call.delete_runtime("gpu"), call.list_runtimes()] * 2
    sleep.assert_called_once_with(1.0)


@pytest.mark.parametrize("suppress", [True, False])
def test_still_running(backend, suppress):
    client = Mock()
    client.list_runtimes.return_value = [{"name": "gpu"}]
    with patch("dataforge_workbench.studio.compute.time.sleep"):
        if suppress:
            assert not release(backend, client, True)
        else:
            with pytest.raises(StudioError, match="still listed"):
                release(backend, client)
    assert client.delete_runtime.call_count == client.list_runtimes.call_count == 2


def test_refresh_on_second_delete(backend):
    client = Mock()
    client.list_runtimes.return_value = [{"name": "gpu"}]
    client.delete_runtime.side_effect = [
        None,
        StudioError("DF099", "Colab HTTP 401 expired"),
    ]
    backend._token_store.ensure_fresh_access_token.return_value = "new"
    fresh = backend._client_factory_getter()("new")
    fresh.list_runtimes.return_value = []
    with patch("dataforge_workbench.studio.compute.time.sleep"):
        assert release(backend, client)
    fresh.delete_runtime.assert_called_once_with("gpu")
    fresh.list_runtimes.assert_called_once_with()


def test_legacy_client(backend):
    client = Mock(spec=["delete_runtime"])
    assert release(backend, client)
    client.delete_runtime.assert_called_once_with("gpu")
    client.delete_runtime.side_effect = StudioError("DF099", "Colab HTTP 404 missing")
    assert release(backend, client)


def test_bulk_cleanup_continues_after_leak(backend):
    client = Mock()
    client.list_runtimes.side_effect = [[{"name": "gpu"}, {"name": "second"}]] + [
        [{"name": "gpu"}]
    ] * 3
    with patch("dataforge_workbench.studio.compute.time.sleep"):
        assert backend.release_all_runtimes(client) == {"gpu": False, "second": True}
    assert client.delete_runtime.call_args_list == [
        call("gpu"),
        call("gpu"),
        call("second"),
    ]


MODEL = "unsloth/Qwen3-0.6B-unsloth-bnb-4bit"
CONFIG = FinetuneJobConfig(
    base_model=MODEL, sft_jsonl_path="train.jsonl", output_name="test"
)
GUARDS = {
    "USE_TF": "0",
    "USE_FLAX": "0",
    "USE_JAX": "0",
    "USE_TORCH": "1",
    "TRANSFORMERS_NO_TF": "1",
    "TRANSFORMERS_NO_FLAX": "1",
    "TF_CPP_MIN_LOG_LEVEL": "3",
}


def test_colab_workers():
    for script in (
        render_unsloth_training_script(CONFIG),
        render_steering_extract_script(
            base_model=MODEL, pairs_jsonl_path="pairs.jsonl", trait="short"
        ),
        render_steering_compare_script(
            base_model=MODEL, vector_path="vec.json", prompt="hi"
        ),
        render_model_export_script(
            base_model=MODEL, export_format="hf_merged", adapter_zip_name="a.zip"
        ),
        render_model_export_script(base_model=MODEL, adapter_zip_name="a.zip"),
    ):
        ast.parse(script)
        for key, value in GUARDS.items():
            assert script.index(f'os.environ["{key}"] = "{value}"') < script.index(
                "def ensure_dependencies"
            )
        assert "bitsandbytes>=0.51.0" in script
        if "'trl'" in script:
            assert "tyro>=0.9.35" in script


def test_upgrade_and_smoke_before_training():
    import builtins

    namespace = {}
    orig_import = builtins.__import__
    imported: list[str] = []

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "unsloth":
            imported.append(name)
            raise ImportError("bad wheel")
        return orig_import(name, globals, locals, fromlist, level)

    with patch.dict(os.environ, {"USE_TF": "1"}):
        exec(_render_colab_runtime_prelude("{}"), namespace)  # noqa: S102 - execute only the generated fixture code
        assert all(os.environ[key] == value for key, value in GUARDS.items())
        with (
            patch("importlib.metadata.version", return_value="0.1"),
            patch("importlib.util.find_spec", return_value=True),
            patch("subprocess.run") as run,
            patch("builtins.__import__", side_effect=fake_import),
            pytest.raises(ImportError, match="bad wheel"),
        ):
            namespace["ensure_dependencies"]()
        assert run.call_args.args[0][-2:] == ["bitsandbytes>=0.51.0", "tyro>=0.9.35"]
        assert imported == ["unsloth"]


def test_notebook_quotes_requirements(tmp_path):
    nb = json.loads(
        write_unsloth_notebook(CONFIG, tmp_path / "train.ipynb").read_text()
    )
    setup = "".join(nb["cells"][1]["source"])
    assert setup.index('os.environ["USE_TF"]') < setup.index("%pip")
    assert "'bitsandbytes>=0.51.0'" in setup and "'tyro>=0.9.35'" in setup


@pytest.mark.parametrize(
    "path", ["job.py", "/content/job.py", "content/./job.py", "/content/content/job.py"]
)
def test_launcher(path, monkeypatch, tmp_path):
    assert colab_launcher_path(path, in_colab=True) == "/content/job.py"
    assert to_jupyter_contents_path(".", in_colab=True) == "content/."
    monkeypatch.chdir(tmp_path)
    guard = render_colab_launcher_guard(path, in_colab=False)
    namespace = {}
    with pytest.raises(FileNotFoundError, match="job.py"):
        exec(guard + "started = True", namespace)  # noqa: S102 - execute only the generated fixture code
    assert "started" not in namespace
    (tmp_path / "job.py").touch()
    exec(guard, namespace)  # noqa: S102 - execute only the generated fixture code
    assert namespace["src"].is_file()


def test_launcher_rejects_traversal():
    with pytest.raises(ValueError):
        colab_launcher_path("content/../job.py", in_colab=True)


def test_api_client_verifies_real_transport_by_default():
    assert ColabApiClient("fixture").verify_runtime_release is True


def test_api_transport_verification(backend):
    responses = iter([{}, {"runtimes": [{"name": "gpu"}]}, {}, {"runtimes": []}])
    methods = []

    def transport(method, url, headers, body):
        methods.append(method)
        return 200, {}, json.dumps(next(responses)).encode()

    client = ColabApiClient("fixture", transport=transport, verify_runtime_release=True)
    with patch("dataforge_workbench.studio.compute.time.sleep"):
        assert release(backend, client)
    assert methods == ["DELETE", "GET", "DELETE", "GET"]
