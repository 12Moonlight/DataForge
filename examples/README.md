# DataForge Quick-Start Examples

Try DataForge in under a minute using the bundled sample datasets in this directory.

| File | Purpose | Where to Use |
| :--- | :--- | :--- |
| [`sample_notes.txt`](sample_notes.txt) | Clean technical notes for ingestion, QA checks, and export | CLI (`dataforge run --profile text`) or Desktop **Workspace / Ingest** |
| [`sample_sft.jsonl`](sample_sft.jsonl) | 6 chat-formatted SFT rows (`messages` schema) | Desktop **Data → Quick import...** (Vietnamese UI: **Nhập nhanh...**) |
| [`sample_sft_vi.jsonl`](sample_sft_vi.jsonl) | 6 Vietnamese support-request classification SFT rows (`tai_khoan`, `thanh_toan`, `ky_thuat`) | Desktop **Data → Quick import...** (Vietnamese UI: **Nhập nhanh...**) |
| [`sample_steering_pairs.jsonl`](sample_steering_pairs.jsonl) | 4 contrastive pairs (`concise` trait) | CLI `dataforge studio pairs-add` or Desktop **Steering** tab |
| [`vqa_audio/run_demo.py`](vqa_audio/run_demo.py) | Generate pictures and tones, inspect previews and score saved answers | Desktop **Studio → Fine-Tune → VQA & Audio Workbench** |

---

## 1. Dataset Preparation (1-Minute CLI Run)

```bash
dataforge init --workspace ./demo-workspace
dataforge run --workspace ./demo-workspace --source ./examples/sample_notes.txt --profile text
dataforge status --workspace ./demo-workspace
```

After inspecting the active run ID from `dataforge status`, export the curated dataset:

```bash
dataforge export --workspace ./demo-workspace --run RUN_ID --output ./demo-export
```

---

## 2. Import SFT Pairs in `DataForge.app`

1. Open **DataForge** and select or create a workspace folder.
2. Go to **Data** and choose **Quick import...** (Vietnamese UI: **Nhập nhanh...**) → select `examples/sample_sft.jsonl` or `examples/sample_sft_vi.jsonl`.
3. Choose either **Local Compute** (`mps` / `cuda` / `cpu` via your PyTorch Python path) or **Google Colab** (OAuth / `.ipynb` export).

---

## 3. Try Contrastive Steering Pairs

Add a sample behavioral pair via CLI (or enter the prompt/positive/negative responses directly in the **Steering** tab):

```bash
dataforge studio pairs-add \
  --workspace ./demo-workspace \
  --trait concise \
  --prompt "Explain what a KV cache is." \
  --positive "KV cache stores past attention keys and values so autoregressive generation only computes projections for the new token." \
  --negative "To understand what a KV cache is, let us first take a step back and trace the entire history of sequence modeling..."
```

See [`AGENTS.md`](../AGENTS.md) if you want an AI coding or desktop agent to walk through these steps automatically.

For the read-only LoRA VRAM preflight estimator (`fits`/`tight`/`exceeds`/`unknown`), see [`docs/VRAM_ESTIMATES.md`](../docs/VRAM_ESTIMATES.md).

---

## 4. Inspect VQA and audio offline

From the repository root with Python 3.11+, choose a **new** output folder. Omit `--output-dir` for a disposable run that prints only a JSON summary.

```bash
PYTHONPATH=src python -X utf8 examples/vqa_audio/run_demo.py --output-dir ./demo-vqa
```

PowerShell: `$env:PYTHONPATH = "src"; python -X utf8 examples/vqa_audio/run_demo.py --output-dir ./demo-vqa`

1. Open `demo-vqa/workspace` in Desktop. In **Studio → Fine-Tune**, expand **VQA & Audio Workbench** (**Hỏi đáp hình ảnh và âm thanh**). Pick the printed `vlm` bundle ID.
2. Under **Validation and test samples**, expand `dots-val` or `dots-test` and select its asset. Expect two teal circles or three coral circles. Each small PNG is its own thumbnail.
3. Switch to the `audio_stt` bundle. Select `tones-val` or `tones-test`: the waveform has two or three pulses in one second of 16 kHz mono PCM. The original files are in `demo-vqa/media`.
4. Read the script's JSON. For `tones-val`, the saved answer `hai nhip` differs from `hai nhịp` by one word and one character: WER = 1/2 and CER = 1/8 (space included, `vi_asr_v1`). Both rates are zero for `tones-test`.

Each bundle has distinct train, validation and test groups. The script verifies it, checks for split leakage, matches only validation/test answers by sample ID, then requests one preview by bundle ID and asset digest. It uses the in-process desktop protocol, not the graphical app. Image previews are capped at 256 KiB; WAVs return 128 peaks without audio bytes. `largest_frame_bytes` counts the largest request or response including the four-byte prefix; the demo rejects frames over 1 MiB.

**Provenance:** the script creates all shapes, tones, Vietnamese labels and saved answers from scratch under the repository's [Apache-2.0 license](../LICENSE). No recordings, voices, photographs, downloads or extra packages. Tone counts are synthetic labels, not transcripts. This checks the preview and scoring code, not ASR or VQA accuracy. No training or model inference runs.
