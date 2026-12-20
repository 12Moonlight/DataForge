import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from dataforge_workbench.agent_sandbox import (
    AgentTokenScope,
    SandboxedToolRunner,
    ToolCapabilityRule,
    authorize_tool_call,
    grade_tool_trajectory,
)
from dataforge_workbench.cli import main

TOKEN = AgentTokenScope("tool_enabled", "never-log-token", allowed_tools=("demo",))


def command(code):
    return (sys.executable, "-I", "-c", code)


@pytest.fixture
def rule(tmp_path):
    root = tmp_path.resolve()
    return ToolCapabilityRule(
        "demo", (command("import os; print(os.getcwd())"),), (root,), (root,)
    )


def run(rule, **kwargs):
    runner = SandboxedToolRunner(rule.read_roots[0], (rule,))
    return runner.run("demo", TOKEN, rule.command_allowlist[0][1:], **kwargs)


def _run_ok(rule, **kwargs):
    runner = SandboxedToolRunner(rule.read_roots[0], (rule,))
    res = runner.run("demo", TOKEN, rule.command_allowlist[0][1:], **kwargs)
    assert res["exit_code"] == 0, f"launch_error={runner._last_launch_error!r} res={res!r}"
    return res


def test_allowed_and_graded(rule):
    result = _run_ok(rule)
    assert Path(result["stdout"].strip()) == rule.read_roots[0]
    audit = result["audit"]
    assert audit["decision"] == "allowed" and not audit["network_allowed"]
    assert audit["schema"] == "dataforge.agent_sandbox.audit.v1"
    response = json.dumps({"name": "demo", "arguments": {}})
    grade = grade_tool_trajectory(
        response, audit, expected_tool_name="demo", expected_args={}
    )
    assert grade.tool_call_breakdown == {
        "json_valid_rate": 1,
        "abstain_rate": 1,
        "name_match_rate": 1,
        "args_match_rate": 1,
    }
    assert (
        grade_tool_trajectory(
            response, audit, expected_tool_name="demo", expected_args={"x": 1}
        ).tool_call_breakdown["args_match_rate"]
        == 0
    )
    with pytest.raises(ValueError):
        grade_tool_trajectory(
            response,
            dict(audit, decision="denied"),
            expected_tool_name="demo",
            expected_args={},
        )


@pytest.mark.parametrize(
    "name,token,options,reason",
    [
        ("unknown", TOKEN, {}, "tool_denied"),
        ("demo", replace(TOKEN, allowed_tools=()), {}, "tool_denied"),
        ("demo", replace(TOKEN, scope="chat_only"), {}, "scope_denied"),
        (
            "mcp.endpoint",
            replace(TOKEN, scope="chat_only", allowed_tools=("mcp.endpoint",)),
            {},
            "scope_denied",
        ),
        ("demo", replace(TOKEN, revoked=True), {}, "revoked"),
        ("demo", TOKEN, {"network": True}, "network_denied"),
        ("demo", TOKEN, {}, "command_denied"),
    ],
)
def test_denials(rule, name, token, options, reason):
    result = SandboxedToolRunner(rule.read_roots[0], (rule,)).run(
        name, token, ("; echo unsafe",), **options
    )
    assert result["exit_code"] is None
    assert result["audit"]["decision"] == "denied"
    assert result["audit"]["reason"] == reason
    assert "unsafe" not in json.dumps(result)
    assert TOKEN.token_id not in json.dumps(result)


def test_paths(rule):
    root = rule.read_roots[0]
    rule = replace(rule, command_allowlist=((sys.executable, "{write_path}"),))
    assert authorize_tool_call(rule, TOKEN, "demo", (str(root / "new"),))
    for path in (
        "../outside",
        "relative",
        root / ".." / "outside",
        root.parent / "outside",
        root / ".secrets" / "key",
    ):
        with pytest.raises(PermissionError):
            authorize_tool_call(rule, TOKEN, "demo", (str(path),))
    with pytest.raises(PermissionError):
        authorize_tool_call(
            replace(rule, write_roots=()), TOKEN, "demo", (str(root / "new"),)
        )


def test_symlink(rule):
    link = rule.read_roots[0] / "link"
    try:
        link.symlink_to(link.parent.parent, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise
    with pytest.raises(PermissionError):
        authorize_tool_call(rule, TOKEN, "demo", write_paths=(link / "outside",))


def test_shared_output_limit_and_environment(rule, monkeypatch):
    monkeypatch.setenv("API_KEY", "secret")
    monkeypatch.setenv("USER", "unlisted")
    code = """import os, sys
assert 'API_KEY' not in os.environ and 'USER' not in os.environ
sys.stdout.write('a'*200000)
sys.stderr.write('b'*200000)
"""
    result = _run_ok(
        replace(
            rule,
            command_allowlist=(command(code),),
            max_output_bytes=100,
            allowed_env_keys=("API_KEY",),
        )
    )
    assert (
        len(result["stdout"] + result["stderr"])
        == result["audit"]["output_bytes"]
        == 100
    )
    assert result["truncated"]


@pytest.mark.parametrize("decision", ["timed_out", "cancelled"])
def test_stop_tree(rule, decision):
    root = rule.read_roots[0]
    # A workspace subdirectory can be granted independently from .secrets on Linux.
    work = root / "work"
    work.mkdir()
    code = """import subprocess, sys, time
p = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])
print(p.pid, flush=True)
print('sensitive-marker', file=sys.stderr, flush=True)
from pathlib import Path
Path('work', 'ready').touch()
time.sleep(60)
"""
    rule = replace(
        rule, command_allowlist=(command(code),), write_roots=(work,), timeout_s=2
    )
    runner = SandboxedToolRunner(root, (rule,))

    def cancel_when_ready():
        until = time.monotonic() + (25 if os.name == "nt" else 2)
        while not (work / "ready").exists() and time.monotonic() < until:
            time.sleep(0.01)
        runner.cancel()

    worker = threading.Thread(target=cancel_when_ready)
    if decision == "cancelled":
        worker.start()
    result = runner.run("demo", TOKEN, command(code)[1:], timeout_s=20)
    if decision == "cancelled":
        worker.join()
    audit = result["audit"]
    assert audit["decision"] == decision, f"launch_error={runner._last_launch_error!r} res={result!r}"
    max_elapsed_ms = 45000 if os.name == "nt" else 5000
    assert audit["elapsed_ms"] < max_elapsed_ms and result["exit_code"] != 0
    assert "sensitive-marker" not in json.dumps(
        audit
    ) and TOKEN.token_id not in json.dumps(audit)
    pid = int(result["stdout"])
    if os.name == "posix":
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        else:
            pytest.fail("child survived group termination")


def test_cli(rule, capsys):
    path = rule.read_roots[0] / "policy.json"
    path.write_text(json.dumps({"tools": [vars(rule)]}, default=str), encoding="utf-8")
    opts = ["--json", "--policy", str(path), "--tool", "demo"]
    assert main(["sandbox", "check", *opts]) == 1
    assert json.loads(capsys.readouterr().out)["audit"]["decision"] == "denied"
    opts += ["--scope", "tool_enabled"]
    assert main(["sandbox", "check", *opts, "--path", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["audit"]["decision"] == "allowed"
    assert main(["sandbox", "run", *opts, "--", *rule.command_allowlist[0][1:]]) == 0
    assert json.loads(capsys.readouterr().out)["exit_code"] == 0


def test_launch_failure_is_redacted(rule, monkeypatch):
    def fail(command, policy):
        assert policy.mode == "enforce" and not policy.allow_network
        raise RuntimeError("sensitive-marker")

    monkeypatch.setattr(
        "dataforge_workbench.agent_sandbox.runner.prepare_sandboxed_command", fail
    )
    result = run(rule)
    assert result["audit"]["decision"] == "denied"
    assert result["audit"]["reason"] == "sandbox_launch_failed"
    assert "sensitive-marker" not in json.dumps(result)


def test_precancel_and_invalid_limits(rule):
    event = threading.Event()
    event.set()
    assert run(rule, cancel_event=event)["audit"]["decision"] == "cancelled"
    assert run(rule, timeout_s=float("nan"))["audit"]["decision"] == "denied"
    with pytest.raises(ValueError):
        replace(rule, allow_network="false")


def test_read_slot_and_exact_arguments(rule):
    root = rule.read_roots[0]
    target = root / "allowed.txt"
    target.write_text("ok", encoding="utf-8")
    rule = replace(rule, command_allowlist=((sys.executable, "-I", "{read_path}"),))
    assert authorize_tool_call(rule, TOKEN, "demo", ("-I", str(target)))[-1] == str(
        target
    )
    with pytest.raises(PermissionError):
        authorize_tool_call(rule, TOKEN, "demo", ("-I", str(target), "--extra"))
    with pytest.raises(PermissionError):
        authorize_tool_call(rule, TOKEN, "demo", ("-I", str(Path(sys.executable))))
