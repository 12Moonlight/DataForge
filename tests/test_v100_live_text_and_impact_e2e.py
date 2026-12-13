"""Real-hardware Text LLM CUDA training, Eval Lab grading, and Forge Impact E2E."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dataforge_workbench.cli import main
from dataforge_workbench.studio.eval_lab import (
    EvalRubricRule,
    EvalRubricSpec,
    EvalSuiteRequest,
    grade_rubric_suite,
)
from dataforge_workbench.studio.finetune import (
    FinetuneJobConfig,
    render_unsloth_training_script,
)

TEXT_MODEL_ID = "Qwen/Qwen2.5-0.5B-Instruct"
TEXT_MODEL_REV = "7ae557604adf67be50417f59c2c2f167def9a775"


def _write_text_sft_jsonl(path: Path, count: int = 16) -> list[str]:
    rows = []
    digests = []
    for index in range(count):
        service = f"svc-train-{index}"
        region = ("tokyo", "hanoi", "seoul", "osaka")[index % 4]
        prompt = f"Return only valid JSON with keys service and region for {service} in {region}."
        answer = json.dumps({"service": service, "region": region}, separators=(",", ":"))
        rows.append(
            json.dumps(
                {
                    "messages": [
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": answer},
                    ]
                },
                ensure_ascii=False,
            )
        )
        digests.append(f"train-sample-{index}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return digests


def test_text_causal_runner_disables_hub_kernels_and_pins_revision(tmp_path):
    dataset = tmp_path / "train.jsonl"
    _write_text_sft_jsonl(dataset, count=4)
    config = FinetuneJobConfig(
        TEXT_MODEL_ID,
        str(dataset),
        "text-impact-smoke",
        epochs=1,
        lora_r=8,
        lora_alpha=16,
        max_seq_length=256,
        batch_size=2,
        model_revision=TEXT_MODEL_REV,
        pro_config={
            "quantization_mode": "none",
            "gradient_checkpointing": "off",
            "optim": "adamw_torch",
            "seed": 42,
        },
    )
    script = render_unsloth_training_script(config, execution_mode="local")
    assert 'os.environ["USE_HUB_KERNELS"] = "0"' in script
    assert f'"model_revision": "{TEXT_MODEL_REV}"' in script
    assert '"trust_remote_code": false' in script
    assert '"use_safetensors": true' in script


def _generate_json_answers(model, tokenizer, prompts: list[str], *, device: str) -> list[str]:
    import torch

    outputs = []
    model.eval()
    for prompt in prompts:
        messages = [{"role": "user", "content": prompt}]
        text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(text, return_tensors="pt").to(device)
        prompt_len = inputs["input_ids"].shape[-1]
        with torch.inference_mode():
            generated = model.generate(
                **inputs,
                max_new_tokens=32,
                do_sample=False,
                pad_token_id=tokenizer.eos_token_id,
            )
        decoded = tokenizer.decode(generated[0][prompt_len:], skip_special_tokens=True).strip()
        outputs.append(decoded)
    return outputs


@pytest.mark.skipif(os.environ.get("DATAFORGE_LIVE_CUDA_E2E") != "1", reason="Live CUDA E2E disabled")
def test_live_cuda_text_lora_trains_and_completes_forge_impact(tmp_path, capsys):
    import torch
    from huggingface_hub import snapshot_download
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    assert torch.cuda.is_available(), "DATAFORGE_LIVE_CUDA_E2E=1 requires a CUDA-enabled torch runtime"
    assert re.fullmatch(r"[0-9a-f]{40}", TEXT_MODEL_REV)

    os.environ["USE_HUB_KERNELS"] = "0"
    snapshot_dir = Path(snapshot_download(TEXT_MODEL_ID, revision=TEXT_MODEL_REV))
    base_dir = (tmp_path / "base_checkpoint").resolve()
    shutil.copytree(snapshot_dir, base_dir, symlinks=False)

    dataset = tmp_path / "train_sft.jsonl"
    train_digests = _write_text_sft_jsonl(dataset, count=16)
    train_digests_file = tmp_path / "train_digests.txt"
    train_digests_file.write_text("\n".join(train_digests) + "\n", encoding="utf-8")

    config = FinetuneJobConfig(
        str(base_dir),
        str(dataset),
        "qwen25-cuda-impact",
        epochs=3,
        lora_r=8,
        lora_alpha=16,
        max_seq_length=256,
        batch_size=2,
        pro_config={
            "quantization_mode": "none",
            "gradient_checkpointing": "off",
            "optim": "adamw_torch",
            "seed": 42,
        },
    )
    script_text = render_unsloth_training_script(config, execution_mode="local")
    train_script = tmp_path / "train_text.py"
    train_script.write_text(script_text, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(train_script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout + "\n" + proc.stderr)[-16000:]
    events = [
        json.loads(line.removeprefix("DATAFORGE_EVENT:"))
        for line in proc.stdout.splitlines()
        if line.startswith("DATAFORGE_EVENT:")
    ]
    assert any(event.get("stage") == "training_completed" for event in events), proc.stdout

    adapter_dir = (tmp_path / "dataforge_outputs" / "qwen25-cuda-impact" / "adapter").resolve()
    assert (adapter_dir / "adapter_config.json").is_file()
    assert (adapter_dir / "adapter_model.safetensors").is_file()

    heldout_prompts = [
        f"Return only valid JSON with keys service and region for svc-heldout-{i} in singapore."
        for i in range(24)
    ]
    heldout_refs = [
        json.dumps({"service": f"svc-heldout-{i}", "region": "singapore"}, separators=(",", ":"))
        for i in range(24)
    ]

    tokenizer = AutoTokenizer.from_pretrained(base_dir, local_files_only=True, trust_remote_code=False)
    base_model = AutoModelForCausalLM.from_pretrained(
        base_dir,
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
        torch_dtype=torch.float16,
    ).to("cuda")
    baseline_outputs = _generate_json_answers(base_model, tokenizer, heldout_prompts, device="cuda")

    adapted_model = PeftModel.from_pretrained(
        base_model,
        adapter_dir,
        use_safetensors=True,
        local_files_only=True,
    ).to("cuda")
    candidate_outputs = _generate_json_answers(adapted_model, tokenizer, heldout_prompts, device="cuda")
    del adapted_model, base_model
    torch.cuda.empty_cache()

    rubric = EvalRubricSpec(
        rubric_id="json-contract-v1",
        name="Strict JSON service/region check",
        pass_threshold=100.0,
        rules=(
            EvalRubricRule(rule_id="json_valid", kind="json_valid", weight=1.0),
            EvalRubricRule(
                rule_id="keys_present",
                kind="json_keys_present",
                target='["service", "region"]',
                weight=1.0,
            ),
        ),
    )

    def _grade_to_file(name: str, eval_outputs: list[str]) -> Path:
        suite = grade_rubric_suite(
            EvalSuiteRequest(
                suite_name="heldout-json-24",
                rubric=rubric,
                samples=tuple(
                    {
                        "sample_id": f"heldout-{i}",
                        "prompt": prompt,
                        "output": out,
                        "reference": ref,
                    }
                    for i, (prompt, out, ref) in enumerate(zip(heldout_prompts, eval_outputs, heldout_refs, strict=True))
                ),
            )
        )
        payload = suite.to_dict()
        for i, sample in enumerate(payload["samples"]):
            sample["sample_digest"] = f"heldout-sample-{i}"
        path = tmp_path / name
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    base_report = _grade_to_file("baseline_eval.json", baseline_outputs)
    cand_report = _grade_to_file("candidate_eval.json", candidate_outputs)

    ws = tmp_path / "impact_ws"

    def run_cli(*args: object) -> tuple[int, dict]:
        capsys.readouterr()
        code = main(["impact", *map(str, args), "--workspace", str(ws), "--json"])
        return code, json.loads(capsys.readouterr().out)

    code, base_imp = run_cli("import", base_dir, "--kind", "hf_checkpoint", "--family", "text_llm")
    assert code == 0
    base_id = base_imp["artifact"]["artifact_id"]

    code, cand_imp = run_cli(
        "import",
        adapter_dir,
        "--kind",
        "peft_lora_adapter",
        "--family",
        "text_llm",
        "--trainer",
        "generic_hf",
        "--base-id",
        base_id,
    )
    assert code == 0
    cand_id = cand_imp["artifact"]["artifact_id"]

    code, xray = run_cli("xray", cand_id, "--baseline", base_id)
    assert code == 0
    assert xray["adapter_compatibility"]["compatible"] is True
    assert len(xray["added_tensors"]) > 0

    code, base_eval = run_cli(
        "eval-ingest",
        base_id,
        base_report,
        "--split",
        "held_out",
        "--train-digests",
        train_digests_file,
    )
    assert code == 0
    code, cand_eval = run_cli(
        "eval-ingest",
        cand_id,
        cand_report,
        "--split",
        "held_out",
        "--train-digests",
        train_digests_file,
    )
    assert code == 0

    code, cmp_res = run_cli(
        "compare",
        base_eval["eval_run"]["eval_id"],
        cand_eval["eval_run"]["eval_id"],
        "--release-artifact-id",
        cand_id,
    )
    assert code == 0
    assert cmp_res["status"] == "COMPARABLE"
    assert cmp_res["contamination_status"] == "CLEAN"
    assert cmp_res["n_paired"] == 24
    cmp_id = cmp_res["comparison_id"]

    gate_code, gate_res = run_cli(
        "gate",
        cmp_id,
        "--release-artifact-id",
        cand_id,
        "--xray-baseline",
        base_id,
        "--xray-candidate",
        cand_id,
        "--allow-report-only",
    )
    assert gate_code in (0, 1)
    assert gate_res["verdict"] in ("PASS", "FAIL")
    assert gate_res["release_artifact_verified"] is True

    rep_code, rep_res = run_cli(
        "report",
        cmp_id,
        "--release-artifact-id",
        cand_id,
        "--allow-report-only",
        "--output-dir",
        tmp_path / "impact_reports",
        "--stem",
        "live_text_cuda_e2e",
    )
    assert rep_code == 0
    json_text = Path(rep_res["json_path"]).read_text(encoding="utf-8")
    html_text = Path(rep_res["html_path"]).read_text(encoding="utf-8")
    report = json.loads(json_text)
    assert report["baseline_artifact"]["artifact_kind"] == "hf_checkpoint"
    assert report["candidate_artifact"]["base_model_name_or_path"] == "base_checkpoint"
    assert "source_path" not in json_text
    for text in (json_text, html_text):
        for leaked in (str(tmp_path), tmp_path.as_posix(), json.dumps(str(tmp_path))[1:-1]):
            assert leaked not in text
