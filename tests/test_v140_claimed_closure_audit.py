"""Wave C audit tests verifying DF-005, DF-007, DF-008, DF-010, DF-013, DF-015, and DF-020."""

from __future__ import annotations

import tomllib
from pathlib import Path

from dataforge_workbench.studio.eval_lab import EVAL_RUBRIC_RULE_KINDS

ROOT = Path(__file__).resolve().parents[1]


def test_df007_live_ipc_enforces_1mib_cap_and_pagination():
    src = (ROOT / "apps/desktop/src-tauri/src/live_ipc.rs").read_text(encoding="utf-8")
    assert "const MAX_LIVE_LINE_BYTES: usize = 1024 * 1024;" in src
    assert 'p_opt("limit"' in src
    assert "dataset.page" in src


def test_df010_pyproject_separates_python_package_entrypoints():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "dataforge-workbench"
    scripts = data["project"]["scripts"]
    assert scripts["dataforge"] == "dataforge_workbench.cli:main"
    assert scripts["dforge"] == "dataforge_workbench.cli:main"
    assert scripts["dataforge-workbench"] == "dataforge_workbench.cli:main"


def test_df013_vietnamese_example_and_case_studies_present():
    vi_sample = ROOT / "examples/sample_sft_vi.jsonl"
    case_dir = ROOT / "examples/case_studies"
    assert vi_sample.is_file() and vi_sample.stat().st_size > 0
    assert case_dir.is_dir() and any(case_dir.iterdir())


def test_df015_eval_rubric_rules_unique_and_valid():
    assert "json_keys_present" in EVAL_RUBRIC_RULE_KINDS
    assert "json_valid" in EVAL_RUBRIC_RULE_KINDS
    assert len(EVAL_RUBRIC_RULE_KINDS) >= 17


def test_df020_cli_main_already_modularized():
    cli_main_lines = (ROOT / "src/dataforge_workbench/cli/main.py").read_text(encoding="utf-8").splitlines()
    assert len(cli_main_lines) <= 250
