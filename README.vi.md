[English](README.md) · [Tiếng Việt](README.vi.md)

# DataForge

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/rikkurea-boop/DataForge?color=brightgreen)](https://github.com/rikkurea-boop/DataForge/releases)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Desktop](https://img.shields.io/badge/Desktop-macOS%20%7C%20Windows%20%7C%20Linux-black.svg)](docs/DESKTOP_RELEASE.md)

**DataForge** giúp bạn chuẩn bị dữ liệu, tinh chỉnh mô hình trên máy cá nhân và kiểm tra kết quả trước khi xuất sang GGUF hoặc Hugging Face.

### Có gì mới ở bản `v1.2.0` (Mới nhất)

> Phát triển tiếp trên nền `v1.1.x` Local GGUF Serving & Forge Impact — bổ sung **Behavior Lab (`dforge behavior`), Benchmark xác định (`dforge bench`), Offline Trust Root (`dforge verify-bundle`) và Agent Tool Sandbox (`dforge sandbox`)**:

- **Behavior Lab (`DF-033..037`):** Ghi nhận lỗi thực tế hoặc nhập log hội thoại ngoài đã ẩn thông tin nhạy cảm, chạy thử lại cấu hình prompt/temperature/top-p bằng Eval Lab trước khi huấn luyện, và xuất bộ dữ liệu SFT/preference chống rò rỉ tập kiểm tra (`dforge behavior`; kèm module giao diện EN/VI `BehaviorLabPanel.tsx`).
- **Offline Trust Root & Benchmark xác định (`DF-082`, `DF-043`):** Xác thực gói ngoại tuyến thuần thư viện chuẩn (`dforge verify-bundle`), đo riêng lượt lạnh/ấm kèm p95 và ghi nhận cấu hình thực chạy `DF-077` vào `Forge Impact` (`dforge bench`), không ngụy tạo thông số GPU/VRAM khi chưa đo thật.
- **Chống gian lận & Telemetry trung thực (`DF-077`, `DF-078`):** Bổ sung cờ `within_aa_noise_band`, `aa_calibrated`, `prefill_vs_decode_split`, `best_of_n_flagged`, thẻ sao chép nhanh đa client OpenAI-compatible, banner hướng dẫn nhanh tiếng Việt và `dforge diagnose --hardware-gate`.
- **Agent Tool Sandbox tùy chọn (`DF-032`):** Chính sách mặc định từ chối theo từng công cụ, tách token `chat_only` và `tool_enabled`, cách ly tiến trình con bằng sandbox thật của hệ điều hành (Seatbelt, Landlock, AppContainer) kèm nhật ký đã ẩn thông tin nhạy cảm (`dforge sandbox check|run`).

Xem [CHANGELOG.md](CHANGELOG.md) để theo dõi chi tiết và trang [GitHub Releases (`v1.2.0`)](https://github.com/rikkurea-boop/DataForge/releases/tag/v1.2.0) để tải bộ cài cho macOS, Windows và Linux.

### Forge Impact · Mô hình trả lời đúng nhiều hơn, sao vẫn bị chặn?

Trong ví dụ mô phỏng, số câu đúng tăng từ **16 lên 19 trên 24 câu**. Có 5 câu tiến bộ nhưng 2 câu từng đúng lại thành sai. Tỷ lệ này là **8,33%**, vượt ngưỡng 2% nên Forge Impact trả về **FAIL**. Bạn có thể xem kết quả mà không cần GPU hay tải mô hình.

[Đọc báo cáo ngay trên GitHub](docs/CASE_STUDIES.md#sample) · [Tải HTML để mở ngoại tuyến](https://raw.githubusercontent.com/rikkurea-boop/DataForge/main/docs/assets/forge-impact.html) · [Chạy ví dụ](examples/case_studies/README.md)

[Bản phát hành](https://github.com/rikkurea-boop/DataForge/releases) · [Lộ trình (`ROADMAP.md`)](docs/ROADMAP.md) · [Hướng dẫn MCP](docs/mcp.md) · [Thảo luận (`Discussions`)](https://github.com/rikkurea-boop/DataForge/discussions) · [Ổn định & Hợp đồng](docs/STABILITY.md) · [Ma trận hỗ trợ](docs/SUPPORT_MATRIX.md) · [Hướng dẫn build Desktop](docs/DESKTOP_RELEASE.md) · [Hướng dẫn cho AI Agent](AGENTS.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshot-studio-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/screenshot-eval-light.png">
    <img alt="DataForge v1.2.0 Desktop — Model Studio, Local Serving và Eval Lab" src="docs/assets/screenshot-studio-dark.png" width="100%">
  </picture>
</p>

<details open>
<summary>Giao diện Desktop `v1.2.0` (Model Studio · Local Serving · Eval Lab &amp; Forge Impact)</summary>

| Model Studio · DPO &amp; Runtime cục bộ (Dark) | Model Hub · Xác minh GGUF &amp; Bộ nhớ (Dark) | Eval Lab · Cổng Forge Impact (Light) |
| :---: | :---: | :---: |
| ![DataForge Model Studio Dark](docs/assets/screenshot-studio-dark.png) | ![DataForge Local Serving Dark](docs/assets/screenshot-local-serve-dark.png) | ![DataForge Eval Lab Light](docs/assets/screenshot-eval-light.png) |

</details>

---

## Tính năng chính

Các nhãn dưới đây mô tả mức sẵn sàng của DataForge `1.2.x` (bản hiện tại: `1.2.0`). Các giao diện CLI, Live IPC, MCP và schema `.v1` được khóa theo chính sách SemVer tại [`docs/STABILITY.md`](docs/STABILITY.md).

| Mức | Phạm vi | Cách sử dụng |
| --- | --- | --- |
| Stable | Khởi tạo workspace, nhập văn bản, kiểm tra và xuất dữ liệu, chấm theo quy tắc ngoại tuyến | Có thể thử với dữ liệu mẫu mà không cần GPU. |
| Beta | Desktop, CLI nâng cao, MCP, Hub, Local Serving (GGUF / cổng HTTP loopback), ước tính bộ nhớ (SFT/DPO/ORPO), preset, LoRA cho văn bản, MLX, CUDA, SSH, Colab, Forge Impact, xuất GGUF/HF | Kiểm tra trên máy đích và nạp lại đúng tệp đã xuất. |
| Experimental | VLM, Whisper LoRA, steering, chỉnh trọng số, quét hệ số LoRA | Dùng bản sao và kiểm tra độc lập trước khi sử dụng kết quả. |

- **Chuẩn bị dữ liệu:** Nhập văn bản, Markdown, phụ đề, tài liệu hoặc tệp SFT (`.jsonl`, `.csv`, `.tsv`), kiểm tra chất lượng, duyệt thủ công và xuất tập huấn luyện sạch.
- **Chạy linh hoạt Local, MLX, SSH & Colab:** Thực thi trực tiếp trên phần cứng cá nhân (**Apple Silicon MLX**, MPS, CUDA, CPU), qua **SSH GPU từ xa**, hoặc **Google Colab** qua OAuth 2.0 và tệp `.ipynb`.
- **Pro Training Engine & điều hướng mô hình:** Tùy biến **18 siêu tham số Pro** (`ProTrainingConfig`), ước lượng VRAM trước khi chạy (**Pre-flight VRAM Estimator** chỉ đọc), xuất/nhập preset JSON bất biến có phiên bản (`dataforge.training_preset.v1`), và huấn luyện LoRA/QLoRA (**SFT, DPO, ORPO**) qua **giao diện Desktop 2 tầng Nhanh/Chuyên sâu** với digest kế hoạch nhất quán trên CausalLM, Seq2Seq, **Apple Silicon MLX** (`mlx-lm>=0.32.0`) và **Google Colab** (kèm khôi phục checkpoint khi fallback GPU) — song song trích xuất steering vector và soi neuron.
- **Hugging Face Hub & bảo mật 4 lớp:** Tìm kiếm, ghim commit SHA 40 ký tự, quét an toàn chuỗi cung ứng trước khi tải/đẩy mô hình, lưu bí mật qua OS Keychain và cô lập tiến trình bằng sandbox nhân hệ điều hành.
- **Chỉnh sửa trọng số tiết kiệm RAM:** Xử lý trực tiếp checkpoint `.safetensors` chia mảnh theo từng shard mà không cần nạp toàn bộ mô hình vào RAM.
- **Đánh giá & xuất mô hình:** Chấm **Eval Lab theo bộ quy tắc ngoại tuyến 17 loại** (gồm 4 lớp chấm **Tool-Call**, `word_count` theo khoảng và chỉ số **WER / CER** thuần stdlib `max_wer`, `max_cer`), đối chiếu diff đa lượt chạy, so sánh đầu ra theo lô prompt và xuất trực tiếp sang **GGUF** (Ollama, `llama.cpp`) hoặc **HuggingFace Merged** (MLX, CTranslate2).
- **Nhân nhẹ không phụ thuộc nặng:** Phần lõi và sidecar desktop chỉ dùng thư viện chuẩn Python; các thư viện ML nặng nằm tách biệt trong môi trường Python ngoài hoặc trên Colab.
- **Đa phương thức VLM, Whisper LoRA & Máy chủ MCP bản địa:** Quản lý bundle đa phương thức và bundle `audio_stt` kiểm tra chặt cấu trúc container (`studio/bundles.py`), trình biên dịch công thức Apache-2.0 `vlm.trl_sft.v1` và **`audio.whisper_lora.v1` (Whisper LoRA CUDA Preview)** kèm truyền tải SSH theo khối khôi phục được, cùng máy chủ stdio `dforge mcp` (15 tool gọn nhẹ phủ **91 RPC**, xem [`docs/mcp.md`](docs/mcp.md)).

### Tại sao chọn DataForge? (Và khi nào nên dùng công cụ khác)

Các framework lớn từ cộng đồng đã làm rất tốt bài toán huấn luyện quy mô lớn: nếu bạn cần **huấn luyện phân tán nhiều node GPU, Megatron/FSDP hoặc RLHF/GRPO chuyên sâu**, hãy dùng thẳng **[Axolotl](https://github.com/axolotl-ai-cloud/axolotl)**, **[LLaMA-Factory](https://github.com/hiyouga/LLaMA-Factory)** hoặc **[TRL](https://github.com/huggingface/trl)**.

**DataForge** giải quyết một khoảng trống thực tế khác ở máy cá nhân: đi trọn vòng đời **tệp thô lộn xộn → tập dữ liệu đã kiểm duyệt → LoRA / steering / chỉnh sửa trọng số từng shard → xuất GGUF/MLX** trên một máy đơn lẻ hoặc Google Colab cá nhân, không phải vật lộn với Docker/Gradio hay hàng loạt script rời rạc.

| Khoảng trống thực tế | Framework lớn (`LLaMA-Factory`, `Axolotl`) | Quy trình Notebook (`Unsloth` / Colab script) | App chạy model (`LM Studio`, `Ollama`) | **DataForge** |
| :--- | :--- | :--- | :--- | :--- |
| **Tệp thô → Dataset đã kiểm duyệt** | Mặc định cần sẵn JSONL / dataset sạch | Tự viết cell parse cho từng bài | Chỉ suy luận (inference) | **Nhập liệu tại chỗ** (`.txt`, `.md`, `.srt`, PDF, SFT), kiểm tra QA, duyệt thủ công & lưu vết SQLite |
| **Kích thước & Cài đặt Desktop** | Cây phụ thuộc PyTorch / CUDA / Gradio nặng | Mở từng tab trình duyệt, dễ trôi trạng thái cell | App nhẹ nhưng không train/curate | **App Tauri bản địa ~20 MB** (sidecar chỉ stdlib); thư viện ML nặng nằm tách biệt ở venv ngoài hoặc Colab |
| **Steering & Sửa trọng số O(1)-RAM** | Tập trung LoRA / SFT / alignment | Hook PyTorch thủ công; dễ tràn RAM khi sửa model | Chỉ chạy model đã quantize | **Steering đối lập trực quan**, abliteration đa tầng & **chỉnh sửa `.safetensors` theo luồng 32 MiB giữ RAM phẳng** |
| **Chuyển đổi Local + Colab** | Chủ yếu chạy server/YAML cố định | Chỉ chạy trên cloud notebook (copy/paste thủ công) | Chỉ chạy cục bộ | **Một workspace duy nhất** chuyển mượt giữa Apple Silicon MPS / CUDA / CPU và **Colab cá nhân** (OAuth hoặc `.ipynb`) |
| **Cho AI Agent tự vận hành** | WebUI hoặc YAML phức tạp dễ bấm nhầm | Khó điều khiển ổn định qua notebook UI | Hướng GUI thủ công | **Kèm sẵn [`AGENTS.md`](AGENTS.md)** và CLI `--json` / RPC rõ ràng để AI agent thao tác đáng tin cậy |

---

## Cài đặt

### Ứng dụng Desktop (macOS, Windows & Linux)

Bộ cài từng hệ điều hành được build trực tiếp qua [`.github/workflows/desktop-release.yml`](.github/workflows/desktop-release.yml) và phát hành tại [GitHub Releases (`v1.2.0`)](https://github.com/rikkurea-boop/DataForge/releases/tag/v1.2.0) (hoặc tự build từ mã nguồn):

| Nền tảng | Kiến trúc | Bộ cài / Tải trực tiếp | Lưu ý lần chạy đầu |
| :--- | :--- | :--- | :--- |
| **macOS** | Apple Silicon (`arm64`) | [`DataForge_1.2.0_aarch64.dmg`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/DataForge_1.2.0_aarch64.dmg) | Ký ad-hoc — chuột phải `DataForge.app` → **Open** (hoặc `xattr -cr /Applications/DataForge.app`) |
| **Windows** | `x64` | [`DataForge_1.2.0_x64-setup.exe`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/DataForge_1.2.0_x64-setup.exe) · [`DataForge_1.2.0_x64_en-US.msi`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/DataForge_1.2.0_x64_en-US.msi) | Có sẵn WebView2 bootstrapper; nếu SmartScreen cảnh báo bản chưa ký, chọn **More info → Run anyway** |
| **Linux** | `x64` (`amd64`) | [`DataForge_1.2.0_amd64.deb`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/DataForge_1.2.0_amd64.deb) · [`DataForge_1.2.0_amd64.AppImage`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/DataForge_1.2.0_amd64.AppImage) | `.deb`: `sudo apt install ./DataForge_1.2.0_amd64.deb` · `.AppImage`: `chmod +x` rồi chạy (cần WebKitGTK 4.1) |

Kiểm tra toàn vẹn tệp tải về bằng [`SHA256SUMS.txt`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/SHA256SUMS.txt) và chữ ký [`SHA256SUMS.txt.minisig`](https://github.com/rikkurea-boop/DataForge/releases/download/v1.2.0/SHA256SUMS.txt.minisig) (kèm SLSA build provenance). Máy macOS Intel (`x86_64`) và Linux `arm64` có thể tự build từ mã nguồn theo hướng dẫn bên dưới.

### CLI & Gói Python (`dataforge-workbench`)

Yêu cầu **Python 3.11+** (chạy trực tiếp trên **macOS**, **Linux** và **Windows**):

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install dataforge-workbench
dforge impact --help
```

Nếu bạn muốn cài mã nguồn hiện tại, thay lệnh cài gói bằng `python -m pip install .` từ thư mục gốc của repo.

Gói mở rộng tùy chọn (chỉ cài khi cần):

```bash
python -m pip install "dataforge-workbench[docling]"        # Đọc PDF/DOCX/PPTX
python -m pip install "dataforge-workbench[unstructured]"   # Bộ đọc tài liệu dự phòng
python -m pip install "dataforge-workbench[asr]"            # Bóc băng Whisper cục bộ
python -m pip install "dataforge-workbench[nllb]"           # Dịch NLLB cục bộ
```

Để chạy huấn luyện trên GPU/MPS cục bộ trong `DataForge.app`, trỏ **Local Python Path** tới môi trường Python đã cài PyTorch, Transformers, PEFT, TRL và Safetensors.

---

## Bắt đầu nhanh

### Chuẩn bị & xuất dữ liệu

Chạy các lệnh dưới đây từ thư mục gốc của repo. Nếu chỉ cài qua PyPI, hãy lưu [tệp mẫu](https://raw.githubusercontent.com/rikkurea-boop/DataForge/main/examples/sample_notes.txt) vào `./examples/sample_notes.txt` trước khi chạy.

Thư mục [`examples/`](examples/README.md) đi kèm sẵn dữ liệu mẫu (`sample_notes.txt`, `sample_sft.jsonl`, `sample_steering_pairs.jsonl`) để chạy thử ngay:

```bash
dataforge init --workspace ./my-workspace
dataforge run --workspace ./my-workspace --source ./examples/sample_notes.txt --profile text
dataforge status --workspace ./my-workspace
dataforge export --workspace ./my-workspace --run RUN_ID --output ./verified-dataset
```

### Tinh chỉnh & điều hướng (CLI)

```bash
# Tùy chọn: đăng nhập Google OAuth Desktop bằng tài khoản của bạn cho Colab
dataforge studio colab-login --workspace ./my-workspace --client-id-file ./client_secret.json

# Chạy fine-tune (thêm --execution-mode notebook_fallback để xuất .ipynb)
dataforge studio finetune \
  --workspace ./my-workspace \
  --base-model unsloth/Qwen3-0.6B-unsloth-bnb-4bit \
  --manifest MANIFEST_ARTIFACT_ID

# Thêm cặp đối lập và trích xuất steering vector
dataforge studio pairs-add \
  --workspace ./my-workspace \
  --trait concise \
  --prompt "Giải thích ngắn gọn KV cache." \
  --positive "Tóm tắt súc tích kèm công thức bộ nhớ." \
  --negative "Mở bài dài dòng lan man."

dataforge studio steer-extract \
  --workspace ./my-workspace \
  --base-model unsloth/Qwen3-0.6B-unsloth-bnb-4bit \
  --trait concise
```

> Chế độ chạy cục bộ MPS/CUDA/CPU, chỉnh sửa trọng số từng shard, kiểm tra trọng số/vector, đánh giá hàng loạt và xuất mô hình được tích hợp trong `DataForge.app` và API Python `StudioService`.

### Chạy mô hình đã xuất

```bash
# Ollama (định dạng GGUF)
ollama create my-model -f ./studio/exports/my-model.Modelfile
ollama run my-model
```

Thư mục `hf_merged` đã xuất có thể dùng trực tiếp với `mlx_lm` hoặc chuyển đổi bằng `ct2-transformers-converter`.

---

## Build từ mã nguồn

Yêu cầu Node.js, Rust và Python 3.12.14 trên hệ điều hành đích (**macOS**, **Windows** hoặc **Linux**, xem [`docs/DESKTOP_RELEASE.md`](docs/DESKTOP_RELEASE.md)):

```bash
cd apps/desktop
npm ci
python3 scripts/bootstrap_sidecar_build_env.py   # Windows: python scripts\bootstrap_sidecar_build_env.py
npm run build:release
```

---

## Bảo mật & Quyền riêng tư

- **Thông tin xác thực ở lại máy bạn:** Khóa OAuth và token chỉ lưu trong `<workspace>/.secrets/` (`0600`), tự động ẩn khỏi log và chẩn đoán.
- **Kết nối thẳng tài khoản Colab cá nhân:** Không qua máy chủ trung gian; tự động tắt GPU VM sau khi hoàn tất.
- **Tách biệt môi trường chạy:** Ứng dụng Desktop chỉ đóng gói thư viện chuẩn Python; gỡ ứng dụng không ảnh hưởng đến workspace và mô hình đã xuất.
- **Gia cố an toàn runner & preset (fail-closed):** Script huấn luyện tự sinh bắt buộc `use_safetensors=True` và `trust_remote_code=False`, chặn checkpoint VLM chỉ có `.bin` hoặc checkpoint MLX đã quantize trước khi nạp, kiểm tra nghiêm ngặt preset JSON bất biến (giới hạn độ sâu, kiểu số/boolean, ký tự surrogate) và vượt qua kiểm định thuần stdlib cả tĩnh lẫn động.

---

## Tài liệu & Giấy phép

- [Bộ dữ liệu mẫu chạy thử (`examples/`)](examples/README.md) — Tệp văn bản, SFT JSONL và cặp steering mẫu
- [Hướng dẫn vận hành cho AI Agent (`AGENTS.md`)](AGENTS.md) — Chỉ dẫn từng tab trên Desktop, lệnh CLI `--json`, API `StudioService` và xử lý mã lỗi
- [Hướng dẫn máy chủ MCP (`docs/mcp.md`)](docs/mcp.md) — Kết nối Claude Desktop, Cursor, Antigravity, VS Code hoặc Codex qua `dforge mcp`
- [Chính sách ổn định & Khóa hợp đồng SemVer (`docs/STABILITY.md`)](docs/STABILITY.md)
- [Ma trận hỗ trợ phần cứng & hệ điều hành (`docs/SUPPORT_MATRIX.md`)](docs/SUPPORT_MATRIX.md)
- [Hướng dẫn build & phát hành Desktop đa nền tảng](docs/DESKTOP_RELEASE.md)
- [Lộ trình công khai (`ROADMAP.md`)](docs/ROADMAP.md) · [Thảo luận cộng đồng (`Discussions`)](https://github.com/rikkurea-boop/DataForge/discussions)
- [Nhật ký thay đổi (`CHANGELOG.md`)](CHANGELOG.md) · [Đóng góp (`CONTRIBUTING.md`)](CONTRIBUTING.md) · [Quy tắc ứng xử (`CODE_OF_CONDUCT.md`)](CODE_OF_CONDUCT.md) · [Chính sách bảo mật (`SECURITY.md`)](SECURITY.md)
- Phát hành theo giấy phép [Apache License 2.0](LICENSE)
