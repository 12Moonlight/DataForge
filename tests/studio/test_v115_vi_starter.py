import json
import runpy
import socket
import time
from pathlib import Path

import pytest


def test_vietnamese_starter_offline(monkeypatch, capsys):
    script = Path(__file__).resolve().parents[2] / "examples/case_studies/05_vi_tool_call_starter/run_case_study.py"
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("network access"))
    start = time.monotonic()
    runpy.run_path(str(script), run_name="__main__")
    assert time.monotonic() - start < 5
    result = json.loads(capsys.readouterr().out)
    assert set(result["rules"]) == {
        "tool_call_json_valid", "tool_call_abstain_correct", "tool_call_name_match",
        "tool_call_args_match", "json_keys_present", "word_count",
    }
    comparison = result["comparison"]
    assert comparison["n_paired"] == 4
    assert comparison["matrix"]["fail_to_pass"] == 3
    assert (comparison["baseline_pass_rate"], comparison["candidate_pass_rate"]) == (0.25, 1)
    assert result["verdict"] == "INCONCLUSIVE"
    assert any("insufficient_samples" in reason for reason in result["reasons"])
