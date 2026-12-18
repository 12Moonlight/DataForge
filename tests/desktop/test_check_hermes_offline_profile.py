"""Synthetic profile checks; do not import, install, or run Hermes."""
from copy import deepcopy
import importlib
import io
import json
from pathlib import Path
import re
import socket
import subprocess

import pytest

_MODEL_SHA = "a" * 64
_PORT = 41000
_COMMIT = "3158e0779add50282a6fa69e16e4eb2a26a9a623"


@pytest.fixture
def profile(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    qa = importlib.import_module("check_hermes_offline_profile")
    fields = {
        "model": {"provider": "custom", "default": "df-" + _MODEL_SHA,
                  "base_url": "http://127.0.0.1:41000/v1", "api_mode": "chat_completions",
                  "streaming": False, "api_key": "\u0024{DATAFORGE_LOCAL_QA_KEY}"},
        "fallback_providers": [],
    }
    return qa, fields


def _check(profile, *, raw=None, **overrides):
    qa, fields = profile
    pins = dict(upstream_tag="v1.0.4", upstream_commit=_COMMIT,
                port=_PORT, model_sha256=_MODEL_SHA)
    raw = json.dumps(fields).encode("ascii") if raw is None else raw
    return qa.check_profile(raw, **(pins | overrides))


@pytest.mark.parametrize("pins,status,reason", [
    ({}, "PROFILE_PASS", "declaration_only"),
    ({"port": 41001}, "REJECT", "endpoint_pin_mismatch"),
    ({"model_sha256": "b" * 64}, "REJECT", "model_pin_mismatch"),
])
def test_published_fictional_profile_uses_independent_listener_and_model_pins(
    profile, pins, status, reason,
):
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "hermes_profile.json"
    example = fixture.read_text(encoding="ascii").strip()
    guide = Path(__file__).resolve().parents[2] / "docs" / "audits" / "HERMES_OFFLINE_QA.md"
    # The operator guide is private. Check it against the public fixture when present.
    if guide.exists():
        _, heading, section = guide.read_text(encoding="utf-8").partition(
            "## Static profile preflight for the reviewed Hermes release\n"
        )
        assert heading, "static profile section is missing from the operator guide"
        documented, = re.findall(
            r"^```json\n(.*?)\n^```$", section.split("\n## ", 1)[0], re.MULTILINE | re.DOTALL,
        )
        assert json.loads(documented) == json.loads(example)
    result = _check(profile, raw=example.encode("ascii"), **pins)
    assert (result.status, result.reason) == (status, reason)


@pytest.mark.parametrize("declared_model,exit_code,status,reason", [
    pytest.param("df-" + _MODEL_SHA, 0, "PROFILE_PASS", "declaration_only", id="exact-model"),
    pytest.param("df-" + "b" * 64, 2, "REJECT", "model_pin_mismatch", id="different-model"),
])
def test_cli_checks_only_a_static_declaration_with_no_network_or_launch(
    profile, monkeypatch, capsys, declared_model, exit_code, status, reason,
):
    qa, fields = profile
    fields["model"]["default"] = declared_model

    def denied(*_args, **_kwargs):
        pytest.fail("The static checker must never resolve or connect, or launch a process")

    for obj, attr in ((socket, "socket"), (socket, "create_connection"), (socket, "getaddrinfo"),
                      (subprocess, "Popen"), (subprocess, "run")):
        monkeypatch.setattr(obj, attr, denied)
    out = io.StringIO()
    argv = ["--upstream-tag", "v1.0.4", "--upstream-commit", _COMMIT,
            "--port", str(_PORT), "--model-sha256", _MODEL_SHA]
    assert qa.main(
        argv, input_stream=io.BytesIO(json.dumps(fields).encode("ascii")), output_stream=out,
    ) == exit_code
    output = out.getvalue()
    assert json.loads(output) == {"status": status, "reason": reason, "live_hermes": "NOT_RUN"}
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")
    for value in (declared_model, fields["model"]["base_url"], fields["model"]["api_key"]):
        assert value not in output


@pytest.mark.parametrize("field,value", [
    ("upstream_tag", "v1.0.5"), ("upstream_commit", "b" * 40),
])
def test_cannot_reuse_profile_under_unreviewed_hermes_source(profile, field, value):
    assert _check(profile, **{field: value}).reason == "unreviewed_upstream_pin"


@pytest.mark.parametrize("changes,reason", [
    ({"model_sha256": "A" * 64}, "invalid_independent_pin"),
    ({"model_sha256": "0" * 64}, "invalid_independent_pin"),
    ({"model_sha256": "b" * 64}, "model_pin_mismatch"),
    ({"port": True}, "invalid_independent_pin"),
    ({"port": 0}, "invalid_independent_pin"),
    ({"port": 41001}, "endpoint_pin_mismatch"),
])
def test_separate_host_model_and_listener_pins(profile, changes, reason):
    assert _check(profile, **changes).reason == reason


@pytest.mark.parametrize("fallback", [
    None, {}, [{"provider": "fixture-other", "model": "fixture-other-model"}],
])
def test_primary_fallback_requires_the_explicit_empty_list(profile, fallback):
    qa, fields = profile
    altered = deepcopy(fields)
    altered["fallback_providers"] = fallback
    assert _check((qa, altered)).reason == "fallback_not_explicitly_empty"


@pytest.mark.parametrize("name", ["fallback_model", "custom_providers", "auxiliary", "delegation"])
def test_other_routes_or_overlay_inputs_are_not_validated_as_this_profile(profile, name):
    qa, fields = profile
    assert _check((qa, fields | {name: []})).reason == "unsupported_profile_sections"


@pytest.mark.parametrize("field,value,reason", [
    ("base_url", "http://localhost:41000/v1", "endpoint_pin_mismatch"),
    ("base_url", "http://127.0.0.1:41000/v1?alias=local", "endpoint_pin_mismatch"),
    ("base_url", "http://192.0.2.1:41000/v1", "endpoint_pin_mismatch"),
    ("provider", "auto", "unexpected_transport"), ("api_mode", "codex_responses", "unexpected_transport"),
    ("streaming", 0, "unexpected_transport"), ("streaming", True, "unexpected_transport"),
    ("api_key", "not-a-real-credential", "use_credential_reference_only"),
    ("api_key", "\u0024{OPENAI_API_KEY}", "use_credential_reference_only"),
    ("model_aliases", {}, "unsupported_model_fields"),
])
def test_reject_unscoped_endpoint_transport_or_credential_declaration(profile, field, value, reason):
    qa, fields = profile
    altered = {"model": fields["model"] | {field: value}, "fallback_providers": []}
    report = _check((qa, altered))
    assert report == qa.Result("REJECT", reason)
    assert "not-a-real-credential" not in repr(report)


@pytest.mark.parametrize("raw,reason", [
    (b'{"model":{}, "fallback_providers":{}, "fallback_providers":[]}', "invalid_profile_json"),
    (b'{"model":{"default":"a","default":"b"},"fallback_providers":[]}', "invalid_profile_json"),
    (b"model: {provider: custom}\nfallback_model: []\n", "invalid_profile_json"),
    (b'{"model":NaN,"fallback_providers":[]}', "invalid_profile_json"),
    (b'{"model":[],"fallback_providers":null}', "fallback_not_explicitly_empty"),
    (b" " * 8193, "invalid_profile_size"),
])
def test_bounded_strict_json_input_is_not_general_yaml(profile, raw, reason):
    assert _check(profile, raw=raw).reason == reason


def test_cli_rejection_never_echoes_input(profile):
    qa, _fields = profile
    out = io.StringIO()
    argv = ["--upstream-tag", "v1.0.4", "--upstream-commit", _COMMIT,
            "--port", str(_PORT), "--model-sha256", _MODEL_SHA]
    assert qa.main(argv, input_stream=io.BytesIO(b"raw-private-fixture"), output_stream=out) == 2
    assert "raw-private-fixture" not in out.getvalue()
    assert json.loads(out.getvalue())["live_hermes"] == "NOT_RUN"


@pytest.mark.parametrize("extra", [["--port", "private-cli-canary"], ["--private-cli-canary"]])
def test_cli_invalid_arguments_never_echo_input(profile, extra, capsys):
    qa, _fields = profile
    out = io.StringIO()
    argv = ["--upstream-tag", "v1.0.4", "--upstream-commit", _COMMIT,
            "--port", str(_PORT), "--model-sha256", _MODEL_SHA]
    assert qa.main(argv + extra, input_stream=io.BytesIO(b""), output_stream=out) == 2
    assert json.loads(out.getvalue()) == {
        "status": "REJECT", "reason": "invalid_cli_arguments", "live_hermes": "NOT_RUN"}
    assert "private-cli-canary" not in out.getvalue() + capsys.readouterr().err


def test_closed_input_is_fixed_rejection(profile):
    qa, _fields = profile
    stream = io.BytesIO(b"")
    stream.close()
    out = io.StringIO()
    argv = ["--upstream-tag", "v1.0.4", "--upstream-commit", _COMMIT,
            "--port", str(_PORT), "--model-sha256", _MODEL_SHA]
    assert qa.main(argv, input_stream=stream, output_stream=out) == 2
    assert json.loads(out.getvalue())["reason"] == "profile_unreadable"
