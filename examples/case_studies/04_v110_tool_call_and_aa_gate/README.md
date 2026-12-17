# 04 · Tool calls and the A/A gate (v1.1.0)

**Synthetic offline fixtures.** All prompts and responses are invented. The runner grades
text locally without calling a tool, loading a model, or downloading data. From the
repository root with Python 3.11 or later, run

```bash
PYTHONPATH=src python examples/case_studies/04_v110_tool_call_and_aa_gate/run_case_study.py
```

The script prints JSON and exits successfully. The gate inside that JSON returns
`INCONCLUSIVE` (gate code 2). No workspace or report files are created.

## 1. Check which responses finished (DF-075)

Read [baseline.jsonl](baseline.jsonl). Eval Lab grades seven rows. Five are
`completed`, including two incorrect city arguments and one wrong tool name.
The blank string becomes `empty_output`. The truncated Paris response is marked
`incomplete` and fails all four rules. No row is missing. Two rows pass.

## 2. Inspect the four layers (DF-076)

The [rubric](rubric.json) requires 100 points. A valid call with the wrong city
scores 75 and fails. The greeting expects no tool, so only the decision rule
applies to it. This changes the denominator for the other three rates.

| Rule | What passes | Baseline |
| --- | --- | --- |
| `tool_call_json_valid` | A parseable tool call | 4/6 |
| `tool_call_abstain_correct` | Calling when required or abstaining when appropriate | 5/7 |
| `tool_call_name_match` | Selecting the weather tool | 3/6 |
| `tool_call_args_match` | Supplying the expected city | 2/6 |

## 3. Compare the gain with repeat variation (DF-078)

[outputs.json](outputs.json) replaces selected responses by sample ID. Both
runs start from the same baseline. The runner grades each run again and joins
each score to its original `source_group_id` before calling Forge Impact.

- **A/A** simulates running the baseline twice. The repeat fixes Rome. The absolute
  change in pass rate across six sources is 1/6. The runner uses it as `aa_noise_band`.
- **A/B** fixes both Huế variants. The raw matrix records two improvements in
  seven pairs. Both belong to one source, so the grouped pass rate rises from
  2/6 to 3/6. The gain lands exactly on the inclusive noise boundary.
- With `require_stat_sig_improvement=True`, the gate reports
  `WITHIN_AA_NOISE_BAND`. The candidate gained as much as the baseline repeat.

One synthetic repeat illustrates the calculation. It cannot establish a production
noise threshold. The example lowers the minimum to six sources and allows
unverified reports with unknown training overlap. The comparison retains
`CONTAMINATION_UNKNOWN`. No release artifact is verified.
