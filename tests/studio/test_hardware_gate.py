import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.studio import hardware_gate as hw


def test_linux_smaps_and_status(monkeypatch):
    monkeypatch.setattr(hw.sys, "platform", "linux")
    files = {"smaps_rollup": "Rss:  3072 kB\nPss: 1536 kB\n", "status": "VmRSS:\t2048 kB\n"}

    def read(path, **kwargs):
        assert path.parent == Path("/proc/123")
        if path.name not in files:
            raise PermissionError
        return files[path.name]

    monkeypatch.setattr(Path, "read_text", read)
    assert hw.run_hardware_gate(pid=123)["memory"] == {"memory_status": "measured", "rss_mb": 3, "pss_mb": 1.5}
    del files["smaps_rollup"]
    assert hw.run_hardware_gate(pid=123)["memory"] == {"memory_status": "measured", "rss_mb": 2, "pss_mb": None}
    files.clear()
    result = hw.run_hardware_gate(pid=123)
    assert result["memory"] == {"memory_status": "unknown", "rss_mb": None, "pss_mb": None}
    assert not result["passed"]


@pytest.mark.parametrize("platform,value", [("darwin", b" 1024\n"), ("win32", b"1048576\r\n")])
def test_process_reader(monkeypatch, platform, value):
    monkeypatch.setattr(hw.sys, "platform", platform)
    command = MagicMock(return_value=value)
    monkeypatch.setattr(hw.subprocess, "check_output", command)
    assert hw.run_hardware_gate(pid=123, timeout_s=2)["memory"]["rss_mb"] == 1
    assert command.call_args.kwargs["timeout"] == 2


@pytest.mark.parametrize("url", [
    "http://192.0.2.1", "http://127.0.0.1@192.0.2.1", "http://localhost.example",
    "http://[::1]suffix", "http://127.0.0.1:65536", "http://localhost/v1?redirect=1",
])
def test_rejects_non_loopback_and_ambiguous_urls(url):
    with pytest.raises(ValueError, match="loopback"):
        hw.run_hardware_gate(endpoint=url)


@pytest.mark.parametrize("host,status,fallback", [
    ("localhost", 200, False), ("[::1]", 200, True), ("127.0.0.1", 302, False),
])
def test_direct_first_post(monkeypatch, host, status, fallback):
    factory = MagicMock()
    monkeypatch.setattr(hw.http.client, "HTTPConnection", factory)
    conn = factory.return_value
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = status
    response.read.return_value = json.dumps({"choices": [{"message": {"content": "ok"}}],
                                             "runtime": {"fallback_triggered": fallback}}).encode()
    result = hw.run_hardware_gate(endpoint=f"http://{host}:8123/v1", timeout_s=1)
    factory.assert_called_once_with("::1" if host == "[::1]" else "127.0.0.1", 8123, timeout=1)
    conn.request.assert_called_once()
    assert conn.request.call_args.args[:2] == ("POST", "/v1/chat/completions")
    probe = result["probe"]
    assert probe["first_post_ok"] is (status == 200)
    assert probe["http_status"] == status and probe["latency_ms"] >= 0
    assert probe["silent_fallback_detected"] is (fallback if status == 200 else None)
    assert result["passed"] is (status == 200 and not fallback)


def test_diagnose_hardware_gate_without_workspace(capsys):
    assert main(["diagnose", "--hardware-gate", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "dataforge.diagnose.hardware_gate.v1"
    assert result["memory"] == {"memory_status": "unknown", "pss_mb": None, "rss_mb": None}
    assert result["probe"]["first_post_ok"] is None
    assert result["passed"] is False
    assert result["reason"] == "no_target_supplied"
    direct = hw.run_hardware_gate()
    assert direct["passed"] is False
    assert direct["reason"] == "no_target_supplied"
    assert main(["diagnose", "--hardware-gate", "--endpoint", "http://192.0.2.1", "--json"]) == 1
    assert "loopback" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("body", [b"invalid", b'{"choices":[null]}', b"x" * 65537, TimeoutError()])
def test_probe_fails_closed_on_bad_responses(monkeypatch, body):
    factory = MagicMock()
    monkeypatch.setattr(hw.http.client, "HTTPConnection", factory)
    response = factory.return_value.getresponse.return_value.__enter__.return_value
    response.status = 200
    if isinstance(body, TimeoutError):
        response.read.side_effect = body
    else:
        response.read.return_value = body
    result = hw.run_hardware_gate(endpoint="http://127.0.0.1")
    assert not result["passed"] and result["probe"]["first_post_ok"] is False
    response.read.assert_called_once_with(65537)
    factory.return_value.close.assert_called_once()
