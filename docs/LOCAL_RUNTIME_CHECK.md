# Local model library and optional engine diagnostics

This is an off-by-default diagnostic pack, not a chat command or a model downloader.
No model, server, or library is bundled by this change. Ordinary imports, downloads,
and the rest of the app work without the optional pack.

## Using the library

- In Model Browser, paste an HTTPS Hugging Face model link (repository, main,
  or a pinned commit; resolve/blob links must name a GGUF). Confirm the exact
  revision and selected variant. A link to a missing file cannot fall back to
  downloading the whole repository. Repeating the same pinned single-file pull
  verifies the existing copy before requesting a new file.
- Library → Import local GGUF copies a single complete file into the workspace
  after checks. A moved or deleted original does not break the copy. Existing
  snapshots are checked against stored digests on re-import / repeat pull.
  A cache mismatch does not silently overwrite the local copy. Move the damaged
  snapshot directory aside before retrying. A local digest detects later changes;
  it does not authenticate the origin or detect arbitrary damage before first use.
- Inspect the library with the existing `hf downloads --workspace PATH --json`.
  Import and offline re-verification use only the desktop's bundled sidecar
  (including the project-local sidecar build in development), not a new public CLI.
  Before either exact-file action, the worker rechecks the snapshot, all shard
  digests, layout and safety. A missing, changed or timed-out check blocks use.
  Large files can exceed the current 120-second limit; retry after checking the copy.
- The full versioned manifest retains all file digests. Library summaries surface
  up to two file records and four advisory base-model IDs. Unknown Hub provenance
  stays unknown. The source SHA of a quantization is not a training checkpoint.
- RAM/VRAM are alternative, approximate run budgets at 4,096 context tokens,
  using the existing fit heuristic, not measurements or training requirements.
  A disk-space check cannot reserve capacity against concurrent activity.

## Check chat compatibility (offline, before launch)

Use **Check before running** on a downloaded GGUF in Model Browser or on
the imported file in Library. It repeats the existing exact-file verification, not a network
request. It checks the selected copy, not the download name, a manifest hint,
a fit estimate or the optional engine probe. No model is loaded or started.

The first reference is the Linux x86-64 CPU b13171 profile in
`local_serving_v11/entrypoint.py`: one little-endian v3 GGUF, llama architecture,
gpt2/smollm tokenizer with 49,152 tokens and 48,900 merges, the exact embedded
template SHA-256 and the exact model length and SHA-256. A matching architecture
or tokenizer alone cannot attest to token-table contents. Template bytes are
hashed without evaluation or normalization.

- **Match** means the verified file matches this one profile. It does not
  attest to installed engine bytes, environment, memory, context or a live chat.
  The result identifies the verified file and SHA-256. Its size is on disk;
  device RAM is total capacity if known, not free or measured model memory.
  The 512-token context is for the reference profile (prompt, chat format and
  reply), not a live limit or the catalog's 4,096-token estimate.
- **Run** stays disabled: this slice has no authenticated Desktop chat host for
  the selected file. Starting the optional engine check does not enable Run.
  Neither a positive file verdict nor the single-use Linux QA worker supports
  retry or unloading a user-selected model.
- **Unsupported** identifies a mismatch with this profile, not a verdict on
  every runtime. The displayed reference is a pinned alternative for this
  profile, not a guarantee of the same model family or a download action.
- **Unknown** includes missing, repeated or unreadable metadata, another model
  with matching metadata, and older workers with no check. Neither unknown nor
  unsupported qualifies for launch. A changed file fails verification instead.
- The verdict is transient. Library browsing, verified base selection and
  artifact inspection remain independent. A future launcher must reverify the
  exact selected copy, runtime and context rather than trusting a UI verdict.

## Optional runtime (packager only)

Use a trusted, read-only resource directory. Only after verifying distribution
rights for the diagnostic model, third-party components, and the exact supported
[llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/LICENSE) MIT build
(including its notices), supply the following under the Tauri resource directory:

    dataforge-local-runtime/llama-server    # .exe on Windows
    dataforge-local-runtime/probe.gguf

Use a self-contained build or a protected, verified dependency closure. Check
the [server flags](https://github.com/ggml-org/llama.cpp/tree/master/tools/server),
architecture, tokenizer, chat template and 512-token minimum context against this
exact pack before compiling. The **compile-time only** variable is
`DATAFORGE_LOCAL_RUNTIME_PIN`, with six pipe-separated values:

    build-id|server-sha256|probe-sha256|architecture|tokenizer|template-sha256

Digests are 64 lowercase hex characters each. The model and executable are
rehashed before launching. Architecture/template identifiers describe the exact
pack approved by the packager, NOT runtime compatibility detection for user files.
No paths, arguments, prompts, host or port come from the webview. Only status,
start and stop are accepted. Start checks the pack on a blocking worker and
uses authenticated localhost with a new dynamic port. A separate monitor checks
readiness and process exits. Repeated start is idempotent. Stop, shutdown,
failed startup or a five-minute diagnostic limit reap the managed process.
No external serving, arbitrary model selection or chat is enabled here.

## Checks for an integrated checkout

- Run `pytest tests/studio/test_gguf_library.py tests/test_v070_hf_model_browser.py`
  and `python scripts/generate_contracts.py --check`, then desktop type-check and
  `HfModelBrowser.test.tsx`.
- In the Tauri crate run `cargo test --lib local_runtime::` and
  `cargo test --lib managed_llama::`. The Unix fixture starts the test executable,
  not a public model or a real llama-server. Passing it does not verify real GGUF
  compatibility, VRAM reclamation, or packaged Windows/macOS operation.
- On supported hardware separately record the approved build/model digests, test
  first-run and restart, stop while loading, deliberate missing pack, crash/retry,
  app shutdown, port release, process tree and RAM/VRAM before/after. Do not
  declare clean-machine acceptance until these checks run.
