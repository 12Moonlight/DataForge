# DataForge support matrix

Use **Train** to choose where a model runs. **Inspect** covers local structural X-Ray checks on supported checkpoints and adapters. **Evaluate** distinguishes scoring saved outputs from running fresh inference.

| Platform | Train | Inspect | Evaluate | Verification tier |
| --- | --- | --- | --- | --- |
| macOS Apple Silicon (`arm64`) | Text LoRA on CPU or compatible MLX models | Local CPU | Offline rubrics, paired reports and compatible local text runs | Local CPU / MLX Verified |
| Linux `x64` | CPU text jobs with an ML runtime, optional NVIDIA GPU | Local CPU | Offline rubrics and paired reports, runtime-dependent inference | CI-Tested on 3 OS · CUDA Opt-In Preview |
| Windows `x64` | Isolated local workers enforce AppContainer where supported by the host session (fail-closed otherwise); use remote compute where blocked. | Local CPU | Offline rubrics, paired reports and live CUDA runs with configured env | CI-Tested on 3 OS · CUDA Opt-In Preview |
| Remote SSH GPU | Compatible remote Python and GPU required | Inspect downloaded artifacts locally | Import external scores or run supported remote jobs | CUDA Opt-In Preview |
| BYO Colab | Bring your own Google runtime via OAuth or exported notebook | Inspect downloaded artifacts locally | Import report-only results | CUDA Opt-In Preview for compatible GPU sessions |

## What the tiers cover

- **CI-Tested on 3 OS** covers automated software checks on macOS, Linux and Windows. See [Desktop release and isolation limits](DESKTOP_RELEASE.md) for packaging and Windows restrictions.
- **Local CPU / MLX Verified** applies to local text workflows on Apple Silicon. Model architecture, memory and installed packages still determine which jobs run.
- **CUDA Opt-In Preview** covers optional NVIDIA GPU paths. [Text, VLM, and Whisper LoRA tests](../tests/test_v062_cuda_e2e.py) and the [Text LoRA + Forge Impact E2E suite](../tests/test_v100_live_text_and_impact_e2e.py) check runner contracts by default. Live tests require `DATAFORGE_LIVE_CUDA_E2E=1` and suitable hardware. SSH and Colab availability depends on the host and account.

A report-only evaluation contains externally supplied scores. Release gates require explicit opt-in to accept them. None of these tiers guarantee a particular speed, memory budget or model quality.

## Measured real-hardware verification (`v1.0.0` release-candidate checks)

- **Windows `x64` (`NVIDIA GeForce RTX 2060 SUPER 8 GB`, CUDA 12.4, Python 3.12.13):**
  - **Text LLM + Forge Impact:** `Qwen/Qwen2.5-0.5B-Instruct` (`7ae557604adf67be50417f59c2c2f167def9a775`) live CUDA LoRA training + 24-prompt held-out Eval Lab + full `dforge impact` CLI (`import -> xray -> eval-ingest -> compare -> gate -> report`) — `2 passed` (`459.25s`), gate `PASS`, `release_artifact_verified: true`, `24/24` paired samples, zero local-path/token leaks ([`tests/test_v100_live_text_and_impact_e2e.py`](../tests/test_v100_live_text_and_impact_e2e.py), `DATAFORGE_LIVE_CUDA_E2E=1`).
  - **VLM:** `HuggingFaceTB/SmolVLM-256M-Instruct` (`vlm.trl_sft.v1`) live CUDA LoRA training + PEFT/processor reload — `3 passed` (`30.08s`, `tests/test_v062_cuda_e2e.py -k vlm`).
  - **Whisper/ASR:** `openai/whisper-tiny` (`audio.whisper_lora.v1`) live CUDA LoRA training + `verify_output_manifest` + PEFT/processor reload — `3 passed` (`44.82s`, `tests/test_v062_cuda_e2e.py -k whisper`).
  - **Security & Contracts:** All 5 canonical contracts match codebase; live Windows AppContainer file/network isolation and job/profile cleanup passed (`2 passed` in `94.46s`, `tests/test_v062_win_appcontainer.py -k test_live_appcontainer`). Windows Credential Manager live roundtrip requires an interactive/CI logon session rather than key-based OpenSSH S4U logon (`winerror=1312`) and is verified by `ci-3os.yml` on `windows-latest`.
  - **Safety guardrail:** Generated runners enforce `USE_HUB_KERNELS=0` so `transformers>=5.x` never auto-downloads remote Hub kernels under `trust_remote_code=False`.
- **Linux `x64` (`AlmaLinux 10.2`, kernel `6.12.0`, Python `3.12.13`):**
  - All 5 canonical contracts match codebase; live Linux Landlock workspace write-isolation probe passed (`0.46s`); full CI Python suite (`2,852 passed, 44 skipped, 8 deselected` in `340.77s`); clean wheel build + isolated venv install smoke test (`import dataforge_workbench`, `dforge impact --help`, `dataforge init`) passed.
- **macOS Apple Silicon (`arm64`, Apple M1 Pro 16 GB):**
  - All 5 canonical contracts match codebase; live macOS Seatbelt sandbox probe passed (`0.24s`); full CI Python suite (`2,853 passed, 43 skipped, 8 deselected` in `61.29s`), Desktop TypeScript/Vitest suite (`23/23 files, 428/428 passed`), and Tauri Rust test suite (`158/158 passed`) verified locally.
