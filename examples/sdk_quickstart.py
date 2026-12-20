"""Runnable offline quickstart for DataForgeSDK (DF-067)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from dataforge_workbench.sdk import DataForgeSDK


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sdk = DataForgeSDK(workspace=root)
        compat = sdk.check_compatibility("1.4.0")
        recipe = sdk.build_recipe(
            base_model="Qwen/Qwen3-4B-Instruct-2507",
            params_b=4.0,
            dataset_sha256="a" * 64,
            methods=("lora", "dora", "rslora"),
        )
        masked = sdk.mask_responses_only(
            [
                {"role": "system", "content": "Respond in concise JSON."},
                {"role": "user", "content": "Summarize status."},
                {"role": "assistant", "content": '{"status":"ok"}'},
            ]
        )
        with sdk.create_model_git(root / "lineage.sqlite") as git:
            git.register_model("m1", "Qwen3-4B", "Qwen/Qwen3-4B-Instruct-2507", params_b=4.0, license_id="apache-2.0")
            commit_id = git.commit("main", model_id="m1", message="sdk quickstart baseline")
            chain = git.trace_provenance(commit_id)

        summary = {
            "api_version": sdk.api_version(),
            "compatible": compat["compatible"],
            "recipe_methods": [r["method"] for r in recipe["recipes"]],
            "assistant_tokens": masked["assistant_token_count"],
            "masked_tokens": masked["masked_token_count"],
            "provenance_depth": len(chain),
        }
        print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
