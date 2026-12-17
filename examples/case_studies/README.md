# Run the Forge Impact case studies

## Cases 01–03 · CLI reports

From the repository root, run these commands individually with Python 3.11 or later.

```bash
PYTHONPATH=src python examples/case_studies/01_unsloth_regression_check/run_case_study.py
PYTHONPATH=src python examples/case_studies/02_vietnamese_adapter_retention/run_case_study.py
PYTHONPATH=src python examples/case_studies/03_gguf_release_artifact_gate/run_case_study.py
```

The first script deliberately returns `1` with a `FAIL` verdict. The second returns `0` after showing `STALE` and a fresh `PASS`. The third returns `0` after showing a digest mismatch and a `PASS` for the exact GGUF. Each script prints a JSON summary with gate results and paths to JSON and offline HTML reports.

The scripts create a temporary directory by default. Pass `--output-dir /path/to/new-directory` to choose where to keep the generated fixtures, SQLite workspace, and `reports/` directory. Each script uses the Python CLI entry point also exposed as `dforge` by the Python package. The examples use synthetic `.safetensors`, adapter metadata, and evaluation JSONL. The release case also creates a tiny GGUF file. All three use `--allow-report-only` for the synthetic scores.

[Case study outcomes and release workflow](../../docs/CASE_STUDIES.md).

### Windows PowerShell

Run from the repository root with a new output directory. The first example intentionally fails the regression gate.

~~~powershell
$env:PYTHONPATH = "src"
python .\examples\case_studies\01_unsloth_regression_check\run_case_study.py --output-dir ".\my impact run"
if ($LASTEXITCODE -ne 1) { throw "Expected exit code 1, got $LASTEXITCODE" }
Start-Process ".\my impact run\reports\unsloth-regressions.html"

python .\examples\case_studies\02_vietnamese_adapter_retention\run_case_study.py
if ($LASTEXITCODE -ne 0) { throw "Expected exit code 0, got $LASTEXITCODE" }

python .\examples\case_studies\03_gguf_release_artifact_gate\run_case_study.py
if ($LASTEXITCODE -ne 0) { throw "Expected exit code 0, got $LASTEXITCODE" }
~~~

## [04 · Tool calls and the A/A gate](04_v110_tool_call_and_aa_gate/README.md)

Run the synthetic offline Eval Lab and Forge Impact example from the repository root.

```bash
PYTHONPATH=src python examples/case_studies/04_v110_tool_call_and_aa_gate/run_case_study.py
```

Two improved responses share a source. Their combined gain matches the baseline
repeat, so the gate returns `INCONCLUSIVE` with `WITHIN_AA_NOISE_BAND`. This Python
API example prints JSON to standard output and exits 0 without writing files.

## [05 · Vietnamese tool-call starter](05_vi_tool_call_starter/README.md)

Grade four Vietnamese prompts offline with six Eval Lab rules and compare the
paired results in Forge Impact. The example needs no GPU, model download or network.
