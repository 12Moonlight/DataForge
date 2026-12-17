# DataForge `v1.x` Stability & SemVer Policy

Starting with `v1.0.0`, DataForge adheres to Semantic Versioning (`MAJOR.MINOR.PATCH`) for the public machine-readable contracts checked into [`contracts/`](../contracts).

## Frozen `v1.x` Public Surfaces

The following canonical contract manifests are frozen for `v1.x`:

1. **Desktop Sidecar & Live IPC RPCs** — [`contracts/live/methods.json`](../contracts/live/methods.json) (`dataforge.desktop.v1`, `dataforge.live.v1`)
2. **Native MCP Server Tools** — [`contracts/mcp/tools.json`](../contracts/mcp/tools.json) (`dforge mcp`, 15 `snake_case` tools)
3. **Structured Protocol Error Codes** — [`contracts/errors/codes.json`](../contracts/errors/codes.json) (`DF614`–`DF629`)
4. **Python & Desktop Fast CLI Surface** — [`contracts/cli/commands.json`](../contracts/cli/commands.json) (`dataforge`, `dforge`, `dataforge-workbench`, plus native `mcp` subcommand)
5. **Versioned Schemas, Manifests & Enums** — [`contracts/schemas/manifests.json`](../contracts/schemas/manifests.json) (protocol IDs, multimodal bundle `dataforge.multimodal.bundle.v1`, training preset `dataforge.training_preset.v1`, Forge Impact artifacts/eval/comparison/report/gate/sweep `.v1` schemas, gate exit codes, and Eval Lab rubric rules)

## Compatibility Guarantees Across `v1.x`

- **Additive-only minor releases (`1.Y.0`):** Minor releases may add new optional payload keys, new RPC methods, new CLI subcommands or optional flags, new schema enum members, or new offline Eval Lab rubric rules.
- **Breaking changes require a major bump or new `.v2` schema:** Removing or renaming frozen commands, required flags, required RPC keys, or `*.v1` manifest fields, or changing Forge Impact gate exit codes (`PASS=0`, `FAIL=1`, `INCONCLUSIVE=2`) requires either a versioned `.v2` schema identifier or DataForge `v2.0.0`.
- **Strict request validation:** Live IPC and desktop sidecar endpoints continue to enforce strict unknown-key rejection (`expected_keys <= actual_keys <= (expected_keys | optional_keys)`).
- **Redacted shareable reports:** Forge Impact reports exported for external review recursively strip local Unix/Windows filesystem paths across `source_path`, `model_id`, `base_model_name_or_path`, `xray` metadata, and nested `evaluation_provenance` fields while keeping immutable `content_digest`, verified `artifact_kind`, Hub repo slugs, and `*_name` basenames.

### Contract additions in 1.1.0

- **Eval Lab.** The [schema manifest](../contracts/schemas/manifests.json) lists 17 values for `EVAL_RUBRIC_RULE_KINDS` under `eval_rubric_rule_kinds`. The four additions are `tool_call_json_valid`, `tool_call_abstain_correct`, `tool_call_name_match` and `tool_call_args_match`. Readers should accept results without the optional `tool_call_breakdown` summary.
- **Forge Impact.** Gate exit codes stay the same. Insufficient coverage or a gain within the calibrated A/A noise band can yield `INCONCLUSIVE` (exit 2). Keep this outcome distinct from a pass in automation.
- **Desktop memory estimates.** In 1.0.x the estimator supports SFT only. In 1.1.0 the desktop checks host support before sending the optional training objective. Omitting it preserves the SFT default. DPO and ORPO estimates require a compatible host and a causal text model.

## Non-Frozen & Post-`1.0` Surfaces

- Internal Python module paths/private helpers inside `src/dataforge_workbench/` and internal React components inside `apps/desktop/src/` are not public SemVer APIs unless surfaced in the contracts above.
- Post-`v1.0.0` local inference, local serving, and feedback-loop features listed under [`Local models, local serving and clients`](ROADMAP.md#local-models-local-serving-and-clients) remain additive milestones introduced after `v1.0.0` GA.

## Automated CI Verification

Every pull request and 3-OS release gate verifies zero contract drift against the codebase using the pure-stdlib checker:

```bash
python scripts/generate_contracts.py --check
```
