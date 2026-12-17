#!/usr/bin/env bash
set -euo pipefail

logs=$(mktemp -d "${RUNNER_TEMP:?}/toolchains.XXXXXXXX")
status=0

wheel_smoke() (
  tmp="$logs/wheel"
  uv build --wheel --out-dir "$tmp/dist"
  cd "$tmp"
  uv venv .venv
  uv pip install --python .venv dist/dataforge_workbench-*.whl
  bin=.venv/bin
  if [ -d .venv/Scripts ]; then bin=.venv/Scripts; fi
  "$bin/python" -I -c "import dataforge_workbench"
  "$bin/dforge" impact --help
  "$bin/dataforge" init --workspace smoke-workspace
)

python_tests() {
  wheel_smoke
  uv venv .venv
  uv pip install --python .venv --no-deps -e .
  if [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
  else
    PY=".venv/Scripts/python.exe"
  fi
  "$PY" scripts/generate_contracts.py --check
  SUITE_ARGS=(
    -m "not integration"
    tests/desktop
    tests/plugins
    tests/studio
    tests/subtitles
    tests/test_audio_stt_bundles.py
    tests/test_pro_text_runners.py
    tests/test_pro_training_config.py
    tests/test_speech_metrics.py
    tests/test_v06_security_contracts.py
    tests/test_v06_service_integration.py
    tests/test_vlm_pro_recipe.py
    tests/test_whisper_lora_recipe.py
    tests/test_v061_remediation.py
    tests/test_v061_hardware_e2e.py
    tests/test_v061_architecture_2pc.py
    tests/test_v062_runtime_hw.py
    tests/test_v062_cuda_e2e.py
    tests/test_v062_win_appcontainer.py
    tests/test_v062_multimodal_lineage.py
    tests/test_v062_vqa_audio_preview.py
    tests/test_v062_packaging_modularization.py
    tests/test_v070_impact_import_sweep.py
    tests/test_v070_impact_xray.py
    tests/test_v070_impact_eval_stats.py
    tests/test_v070_impact_gate_report_cli.py
    tests/test_v070_case_studies.py
    tests/test_v070_hf_model_browser.py
    tests/test_v080_pre_freeze_hardening.py
    tests/test_v100_contract_freeze.py
    tests/test_v100_live_text_and_impact_e2e.py
    tests/test_v120_trust_root_df082.py
    tests/test_v120_benchmark_df043.py
    tests/test_v120_behavior_lab_df033_037.py
    tests/test_v120_agent_sandbox_df032.py
  )
  if [[ ${RUNNER_OS:-} == Windows ]]; then
    uv pip install --python .venv pytest pytest-xdist==3.8.0
    "$PY" -m pytest -q -n 4 --dist=loadfile "${SUITE_ARGS[@]}"
  else
    uv pip install --python .venv pytest
    "$PY" -m pytest -q "${SUITE_ARGS[@]}"
  fi
  if [ "$(uname -s)" = "Linux" ]; then
    "$PY" -m pytest -rs -v tests/studio/test_security_week1.py -k "test_live_linux_landlock_enforces_workspace_write_isolation"
  elif [ "$(uname -s)" = "Darwin" ]; then
    "$PY" -m pytest -rs -v tests/studio/test_security_week1.py -k "test_live_macos_seatbelt_enforces_workspace_write_secrets_and_network_isolation"
  else
    "$PY" -m pytest -rs -v tests/studio/test_security_week1.py -k "test_live_windows_credential_manager_roundtrip"
    "$PY" -m pytest -rs -v tests/test_v062_win_appcontainer.py -k "test_live_appcontainer"
  fi
}

# Wait for every started process, even if an earlier toolchain failed.
report() {
  local result=0
  wait "$1" || result=$?
  echo "::group::$2 (exit $result)"
  cat "$logs/$2.log"
  echo "::endgroup::"
  if (( result != 0 )); then
    echo "::error::$2 failed with exit code $result"
    status=1
  fi
}

python_tests >"$logs/python.log" 2>&1 &
python_pid=$!

# Tauri can embed ../dist at compile time. Finish writing it before Cargo
# starts, then overlap the remaining frontend checks with the Rust suite.
(
  cd apps/desktop
  npm ci
  npm run build
) >"$logs/build.log" 2>&1 &
report "$!" build
if (( status == 0 )); then
  (
    cd apps/desktop
    npm run check
    npm test
  ) >"$logs/frontend.log" 2>&1 &
  frontend_pid=$!
  (
    cd apps/desktop/src-tauri
    cargo test --lib -- --test-threads=1
  ) >"$logs/rust.log" 2>&1 &
  rust_pid=$!
  report "$frontend_pid" frontend
  report "$rust_pid" rust
fi
report "$python_pid" python
exit "$status"
