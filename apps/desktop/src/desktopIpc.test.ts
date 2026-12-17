import { afterEach, describe, expect, it, vi } from "vitest";
import golden from "../protocol/dataforge.desktop.v1.json";
import { DesktopIpcError, desktopIpc, mapDesktopIpcError } from "./desktopIpc";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

afterEach(() => invokeMock.mockReset());

describe("typed desktop IPC client", () => {
  it("invokes the preference and Eval Lab commands with typed payloads", async () => {
    const diff = { runIds: ["baseline", "candidate"], metrics: ["train_loss"] };
    const suite = {
      rubric: {
        rubric_id: "basic",
        name: "Basic",
        rules: [{ rule_id: "greeting", kind: "contains" as const, target: "Hello" }],
      },
      samples: [{ prompt: "Hi", output: "Hello" }],
    };
    invokeMock.mockResolvedValue({});

    await desktopIpc.studioPairsExportPreference();
    await desktopIpc.studioPairsExportPreference({ traitName: "tone", outputName: "example" });
    await desktopIpc.studioEvalDiffRuns(diff);
    await desktopIpc.studioEvalRunRubric(suite);
    await desktopIpc.studioEvalResultsList();
    await desktopIpc.studioEvalResultsList({ limit: 200, runId: "candidate" });
    expect(invokeMock.mock.calls).toEqual([
      ["studio_pairs_export_preference", {}],
      ["studio_pairs_export_preference", { traitName: "tone", outputName: "example" }],
      ["studio_eval_diff_runs", diff],
      ["studio_eval_run_rubric", suite],
      ["studio_eval_results_list", {}],
      ["studio_eval_results_list", { limit: 200, runId: "candidate" }],
    ]);
  });

  it("forwards optional Phase 1 training and Colab settings", async () => {
    const colabGpuFallbackOrder = ["G4", "T4"];
    const options = {
      trainingObjective: "dpo" as const,
      beta: 0.25,
      preferenceSource: "pairs" as const,
      pairTraitFilter: "tone",
      resumeFromCheckpoint: "checkpoint/1",
      colabGpuFallbackOrder,
    };
    const notebook = { baseModel: "model", ...options };
    const launch = {
      ...notebook,
      manifestArtifactId: "",
      epochs: "1",
      loraR: "16",
      learningRate: "0.0002",
      runtimeSpec: "",
      executionMode: "",
      vaccineVectorId: "",
    };
    invokeMock.mockResolvedValue({});

    await desktopIpc.studioColabConfigure("", "gpu_t4", "local", undefined, undefined, undefined, undefined, colabGpuFallbackOrder);
    await desktopIpc.studioNotebookExport(notebook);
    await desktopIpc.studioFinetuneLaunch(launch);
    expect(invokeMock.mock.calls).toEqual([
      ["studio_colab_configure", { clientId: "", defaultSpec: "gpu_t4", executionMode: "local", colabGpuFallbackOrder }],
      ["studio_notebook_export", notebook],
      ["studio_finetune_launch", launch],
    ]);
  });

  it("uses explicit typed native commands and keeps payloads bounded to concrete actions", async () => {
    invokeMock
      .mockResolvedValueOnce({ state: "connected", diagnostic: null })
      .mockResolvedValueOnce({ state: "healthy", dataforgeVersion: "0.1.0" })
      .mockResolvedValueOnce({ state: "not_selected" })
      .mockResolvedValueOnce({ state: "valid", displayName: "workspace" })
      .mockResolvedValueOnce({ jobId: "job", reused: false, state: "QUEUED", expectedTaskCount: 1 })
      .mockResolvedValueOnce(undefined);

    expect(await desktopIpc.initializeBackend()).toEqual({ state: "connected", diagnostic: null });
    expect(await desktopIpc.healthPing()).toEqual({ state: "healthy", dataforgeVersion: "0.1.0" });
    expect(await desktopIpc.workspaceCheck()).toEqual({ state: "not_selected" });
    expect(await desktopIpc.selectWorkspace()).toEqual({ state: "valid", displayName: "workspace" });
    expect(await desktopIpc.submitJob("materialization-1", "text")).toEqual({
      jobId: "job", reused: false, state: "QUEUED", expectedTaskCount: 1,
    });
    await desktopIpc.shutdownBackend();
    expect(invokeMock.mock.calls.map(([command]) => command)).toEqual([
      "initialize_backend",
      "health_ping",
      "workspace_check",
      "workspace_select",
      "job_submit",
      "shutdown_backend",
    ]);
    expect(invokeMock.mock.calls[4][1]).toEqual({
      materializationId: "materialization-1", profile: "text",
    });
  });

  it("maps known structured diagnostics without exposing raw error detail", () => {
    const error = mapDesktopIpcError({ code: "DF623", path: "/private/workspace", secret: "do-not-show" });
    expect(error).toBeInstanceOf(DesktopIpcError);
    expect(error.diagnostic).toEqual({
      code: "DF623",
      severity: "ERROR",
      summary: "DESKTOP_HANDSHAKE_TIMEOUT",
    });
    expect(error.message).not.toContain("/private");
    expect(error.message).not.toContain("do-not-show");
  });

  it("maps the plugin diagnostic catalog without exposing URL details", () => {
    for (const [code, summary] of [
      ["DF900", "PLUGIN_MANIFEST_INVALID"], ["DF901", "PLUGIN_API_INCOMPATIBLE"],
      ["DF902", "PLUGIN_PERMISSION_DENIED"], ["DF903", "PLUGIN_UNAVAILABLE"],
      ["DF904", "PLUGIN_HEALTH_FAILED"], ["DF905", "PLUGIN_PROCESS_START_FAILED"],
      ["DF906", "PLUGIN_PROCESS_CRASHED"], ["DF907", "PLUGIN_PROTOCOL_INVALID"],
      ["DF908", "PLUGIN_OPERATION_TIMEOUT"], ["DF909", "PLUGIN_OPERATION_CANCELLED"],
      ["DF910", "PLUGIN_OPERATION_FAILED"], ["DF911", "PLUGIN_URL_UNSUPPORTED"],
    ] as const) {
      const error = mapDesktopIpcError({ code, url: "https://user:secret@example.org/private" });
      expect(error.diagnostic).toMatchObject({ code, summary });
      expect(error.message).not.toContain("example.org");
      expect(error.message).not.toContain("secret");
    }
  });

  it("preserves only the allowlisted DF910 plugin lifecycle details", () => {
    const error = mapDesktopIpcError({
      code: "DF910",
      pluginInvocation: {
        responseReceived: true,
        responseValid: true,
        operationCompleted: false,
        operationPhase: "REAP",
        protocolStage: "OPERATION_RESPONSE_VALIDATE",
        childSpawnAttempted: true,
        childExitCode: 0,
        teardownClass: "CLEAN_EXIT",
        path: "/private/user",
        stderr: "secret sentinel",
      },
    });
    expect(error.diagnostic.pluginInvocation).toEqual({
      responseReceived: true,
      responseValid: true,
      operationCompleted: false,
      operationPhase: "REAP",
      protocolStage: "OPERATION_RESPONSE_VALIDATE",
      childSpawnAttempted: true,
      childExitCode: 0,
      teardownClass: "CLEAN_EXIT",
    });
    expect(error.message).toBe("PLUGIN_OPERATION_FAILED");
  });

  it("maps unknown native error shapes to a safe unavailable diagnostic", () => {
    expect(mapDesktopIpcError("raw secret text").diagnostic.code).toBe("DF620");
    expect(mapDesktopIpcError({ code: "DF103", path: "/private/file" }).diagnostic).toEqual({
      code: "DF103", severity: "ERROR", summary: "LOCAL_SOURCE_UNSUPPORTED",
    });
  });

  it("maps canonical dataset and review diagnostics without leaking backend detail", () => {
    for (const code of ["DF436", "DF477", "DF445"]) {
      const error = mapDesktopIpcError({ code, detail: "/private/path" });
      expect(error.diagnostic.code).toBe(code);
      expect(error.diagnostic.severity).toBe("ERROR");
      expect(error.message).not.toContain("/private");
    }
  });

  it("routes URL inspection and import through explicit typed commands", async () => {
    invokeMock
      .mockResolvedValueOnce({
        canonicalUrl: "https://example.org/a.txt", finalUrl: "https://example.org/a.txt",
        urlClass: "DIRECT_FILE", pluginId: "dataforge-plugin-direct-url", pluginVersion: "1.0.0",
        permissions: ["network", "plugin_storage"], logicalSuffix: ".txt",
        contentType: "text/plain", contentLength: 12,
      })
      .mockResolvedValueOnce({ profiles: [{ id: "text", available: true, reason: null }] })
      .mockResolvedValueOnce({ sourceAssetId: "source", materializationId: "materialization", artifactId: "artifact", contentHash: "sha256:abc", logicalSuffix: ".txt", reused: false });

    const inspection = await desktopIpc.inspectUrl("https://example.org/a.txt");
    await desktopIpc.listProfilesForSuffix(inspection.logicalSuffix);
    await desktopIpc.ingestUrl(inspection.canonicalUrl);

    expect(invokeMock.mock.calls).toEqual([
      ["source_url_inspect", { url: "https://example.org/a.txt" }],
      ["profile_list_for_suffix", { suffix: ".txt" }],
      ["source_url_ingest", { url: "https://example.org/a.txt" }],
    ]);
  });

  it("uses only the allowlisted bounded dataset and review commands", async () => {
    invokeMock.mockResolvedValue({});
    await desktopIpc.listDatasets();
    await desktopIpc.searchDatasetNames("JFK", "10", "name-cursor");
    await desktopIpc.getDataset("manifest-1");
    await desktopIpc.renameDataset("manifest-1", "Renamed dataset");
    await desktopIpc.datasetPage("manifest-1", "train", "50");
    await desktopIpc.listReviews("OPEN");
    await desktopIpc.getReview("review-1");
    await desktopIpc.acceptReview("review-1", 3);
    await desktopIpc.rejectReview("review-2", 4, "NOT_USABLE");
    await desktopIpc.editReview("review-3", 5, "revised input");

    expect(invokeMock.mock.calls).toEqual([
      ["dataset_list", { limit: "20", cursor: "" }],
      ["dataset_search_names", { query: "JFK", limit: "10", cursor: "name-cursor" }],
      ["dataset_get", { manifestArtifactId: "manifest-1" }],
      ["dataset_rename", { manifestArtifactId: "manifest-1", displayName: "Renamed dataset" }],
      ["dataset_page", { manifestArtifactId: "manifest-1", split: "train", limit: "50", cursor: "50" }],
      ["review_list", { stateFilter: "OPEN", limit: "20", cursor: "" }],
      ["review_get", { reviewId: "review-1" }],
      ["review_accept", { reviewId: "review-1", expectedVersion: "3" }],
      ["review_reject", { reviewId: "review-2", expectedVersion: "4", reasonCode: "NOT_USABLE" }],
      ["review_edit", { reviewId: "review-3", expectedVersion: "5", input: "revised input" }],
    ]);
  });

  it("routes plugin process payloads through the sidecar-backed native command", async () => {
    invokeMock.mockResolvedValue({ text: "HELLO!" });

    await expect(desktopIpc.invokePlugin("fixture-plugin", { text: "hello" })).resolves.toEqual({
      text: "HELLO!",
    });
    expect(invokeMock).toHaveBeenCalledWith("plugin_invoke", {
      pluginId: "fixture-plugin",
      payload: { text: "hello" },
    });
  });

  it("routes v2 Model Studio & Eval Lab commands through typed IPC", async () => {
    invokeMock
      .mockResolvedValueOnce({
        pillars: {},
        frozen_modules: [],
        base_models: ["unsloth/Qwen2.5-3B-Instruct-bnb-4bit"],
        colab: {
          client_id: "",
          default_spec: "gpu_t4",
          execution_mode: "notebook_fallback",
          byo_account_only: true,
          keep_alive: false,
          connected: false,
          has_refresh_token: false,
          expires_at: null,
          scopes: [],
          oauth_ready: false,
          specs_count: 5,
        },
        datasets: [],
        counts: { datasets: 0, pairs: 0, vectors: 0, runs: 0 },
        vectors: [],
        runs: [],
      })
      .mockResolvedValueOnce({
        comparison: {
          vector_id: "vec-1",
          prompt: "Test",
          alpha: 1.2,
          bake_mode: "orthogonalize",
          base_output: "base",
          steered_output: "steered",
          finetuned_output: null,
          trait_score_base: 0,
          trait_score_steered: 1.2,
          trait_score_delta: 1.2,
          top_neurons: [],
          execution_mode: "notebook_fallback",
          mode: "dry_run_preview",
          notebook_path: "/tmp/nb.ipynb",
          script_path: "/tmp/cmp.py",
        },
        run: { run_id: "cmp-1" },
        requires_oauth_for_live_api: false,
      });

    await desktopIpc.studioOverview();
    await desktopIpc.studioSteeringCompare({
      vectorId: "vec-1",
      prompt: "Test",
      alpha: "1.2",
      bakeMode: "orthogonalize",
      executionMode: "notebook_fallback",
    });

    expect(invokeMock.mock.calls).toEqual([
      ["studio_overview", undefined],
      [
        "studio_steering_compare",
        {
          vectorId: "vec-1",
          prompt: "Test",
          alpha: "1.2",
          bakeMode: "orthogonalize",
          executionMode: "notebook_fallback",
        },
      ],
    ]);
  });

  it("normalizes snake_case dataset summaries in studioOverview and maps DF099", async () => {
    invokeMock.mockResolvedValueOnce({
      pillars: {},
      frozen_modules: [],
      base_models: [],
      colab: {
        client_id: "",
        default_spec: "gpu_t4",
        execution_mode: "notebook_fallback",
        byo_account_only: true,
        keep_alive: false,
        connected: false,
        has_refresh_token: false,
        expires_at: null,
        scopes: [],
        oauth_ready: false,
        specs_count: 5,
      },
      datasets: [
        {
          manifest_artifact_id: "manifest-snake-1",
          manifest_content_hash: "sha256:abc",
          dataset_id: "ds-1",
          display_name: "JP-VI LN 80",
          manifest_schema: "dataforge.m11.v1",
          published_at: "2026-11-29T12:00:00Z",
          verification_state: "VALID",
          diagnostic_code: null,
          counts: { accepted: 80 },
          split_counts: { train: 64, validation: 8, test: 8 },
          profile_id: "text",
          quality_ceiling: "SILVER",
        },
      ],
      counts: { datasets: 1, pairs: 0, vectors: 0, runs: 0 },
      vectors: [],
      runs: [],
    });

    const ov = await desktopIpc.studioOverview();
    expect(ov.datasets).toEqual([
      {
        manifestArtifactId: "manifest-snake-1",
        manifestContentHash: "sha256:abc",
        datasetId: "ds-1",
        displayName: "JP-VI LN 80",
        manifestSchema: "dataforge.m11.v1",
        publishedAt: "2026-11-29T12:00:00Z",
        verificationState: "VALID",
        diagnosticCode: null,
        counts: { accepted: 80 },
        splitCounts: { train: 64, validation: 8, test: 8 },
        profileId: "text",
        qualityCeiling: "SILVER",
      },
    ]);

    const diagErr = mapDesktopIpcError({ code: "DF099" });
    expect(diagErr).toBeInstanceOf(DesktopIpcError);
    expect(diagErr.diagnostic).toEqual({
      code: "DF099",
      severity: "ERROR",
      summary: "DIAGNOSTIC_INTERNAL_ERROR",
    });
  });

  it("shares the exact protocol fixture used by Python and Rust", () => {
    expect(golden.protocol).toBe("dataforge.desktop.v1");
    expect(golden.request.type).toBe("request");
    expect(golden.response.id).toBe(golden.request.id);
    expect(golden.error_response.diagnostics[0].code).toBe("DF617");
  });

  it("maps weight and vector inspector IPC commands", async () => {
    invokeMock.mockResolvedValueOnce({ total_tensors: 4 });
    const inspected = await desktopIpc.studioWeightsInspect({ runId: "ft-1" });
    expect(invokeMock).toHaveBeenLastCalledWith("studio_weights_inspect", { runId: "ft-1" });
    expect(inspected).toEqual({ total_tensors: 4 });

    invokeMock.mockResolvedValueOnce({ vector_dim: 6 });
    const vecInspected = await desktopIpc.studioVectorInspect("vec-1");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_vector_inspect", { vectorId: "vec-1" });
    expect(vecInspected).toEqual({ vector_dim: 6 });

    invokeMock.mockResolvedValueOnce({
      export_format: "gguf_q4_k_m",
      output_name: "qwen-vi",
      local_run_hint: "ollama create qwen-vi -f qwen-vi.Modelfile && ollama run qwen-vi",
      run: { run_id: "exp-1", kind: "model_export", status: "ready_for_colab_notebook" },
    });
    const exp = await desktopIpc.studioModelExport({
      runId: "ft-1",
      vectorId: "vec-1",
      exportFormat: "gguf_q4_k_m",
      bakeMode: "bias_shift",
      alpha: "10.0",
      outputName: "qwen-vi",
      runtimeSpec: "",
      executionMode: "notebook_fallback",
    });
    expect(invokeMock).toHaveBeenLastCalledWith("studio_model_export", {
      runId: "ft-1",
      vectorId: "vec-1",
      exportFormat: "gguf_q4_k_m",
      bakeMode: "bias_shift",
      alpha: "10.0",
      outputName: "qwen-vi",
      runtimeSpec: "",
      executionMode: "notebook_fallback",
    });
    expect(exp.export_format).toBe("gguf_q4_k_m");
  });

  it("maps Stage 3A local compute probe, config, LISA launch, and streaming weight surgery IPC commands", async () => {
    invokeMock.mockResolvedValueOnce({
      os: "Darwin",
      accelerator: "mps",
      streaming_surgery_ready: true,
      tier_recommendations: [],
    });
    const probe = await desktopIpc.studioLocalProbe("/usr/bin/python3");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_local_probe", {
      pythonExecutable: "/usr/bin/python3",
    });
    expect(probe.accelerator).toBe("mps");

    invokeMock.mockResolvedValueOnce({ execution_mode: "local", local_device: "mps" });
    await desktopIpc.studioColabConfigure("", "gpu_t4", "local", false, "/usr/bin/python3", "mps");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_colab_configure", {
      clientId: "",
      defaultSpec: "gpu_t4",
      executionMode: "local",
      allowGpuFallback: false,
      localPython: "/usr/bin/python3",
      localDevice: "mps",
    });

    invokeMock.mockResolvedValueOnce({ run: { run_id: "ft-local-1", kind: "finetune" } });
    await desktopIpc.studioFinetuneLaunch({
      baseModel: "Qwen/Qwen2.5-3B-Instruct",
      manifestArtifactId: "m-1",
      epochs: "1",
      loraR: "16",
      learningRate: "0.0002",
      runtimeSpec: "gpu_t4",
      executionMode: "local",
      vaccineVectorId: "",
      lisaLayers: "2",
    });
    expect(invokeMock).toHaveBeenLastCalledWith(
      "studio_finetune_launch",
      expect.objectContaining({
        executionMode: "local",
        lisaLayers: "2",
      }),
    );

    invokeMock.mockResolvedValueOnce({
      run: { run_id: "surg-1", kind: "weight_surgery", status: "completed" },
      surgery: { shard_count: 3, modified_shards: 2, modified_tensors: 4 },
      output_dir: "/tmp/ws/studio/exports/surg-1",
    });
    const baked = await desktopIpc.studioWeightsStreamBake({
      sourcePath: "/tmp/qwen3-32b",
      mode: "orthogonalize",
      vectorId: "vec-1",
      layerIndices: "[0,1]",
      targetSubmodules: '["o_proj","down_proj"]',
    });
    expect(invokeMock).toHaveBeenLastCalledWith("studio_weights_stream_bake", {
      sourcePath: "/tmp/qwen3-32b",
      mode: "orthogonalize",
      vectorId: "vec-1",
      layerIndices: "[0,1]",
      targetSubmodules: '["o_proj","down_proj"]',
    });
    expect(baked.output_dir).toBe("/tmp/ws/studio/exports/surg-1");

    invokeMock
      .mockResolvedValueOnce({ workspaces: [{ id: "ws-1", displayName: "alpha", active: true }] })
      .mockResolvedValueOnce({ state: "valid", displayName: "alpha" })
      .mockResolvedValueOnce({ run: { run_id: "ft-1", status: "cancelled" }, already_terminal: false });

    const recent = await desktopIpc.workspaceRecent();
    expect(recent.workspaces[0].displayName).toBe("alpha");
    const switched = await desktopIpc.workspaceSelectRecent("ws-1");
    expect(switched.state).toBe("valid");
    const cancelled = await desktopIpc.studioRunCancel("ft-1");
    expect(cancelled.run.status).toBe("cancelled");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_run_cancel", { runId: "ft-1" });
  });

  it("maps Hugging Face Hub IPC commands with explicit PUSH_HUGGINGFACE_HUB confirmation", async () => {
    invokeMock
      .mockResolvedValueOnce({ authenticated: true, username: "alice", pulled_models: [], pulled_datasets: [], push_history: [] })
      .mockResolvedValueOnce({ authenticated: true, token_masked: "hf_****...1234" })
      .mockResolvedValueOnce({ query: "Qwen", kind: "model", count: 1, results: [] })
      .mockResolvedValueOnce({ repo_id: "Qwen/Qwen2.5", revision: "a".repeat(40), files: [] })
      .mockResolvedValueOnce({ repo_id: "alice/lora", uploaded_files: ["README.md"], lfs_files: [] });

    const st = await desktopIpc.studioHfStatus(true);
    expect(st.username).toBe("alice");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_hf_status", { verify: true });

    await desktopIpc.studioHfAuth("set", "hf_token_1234");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_hf_auth", { action: "set", token: "hf_token_1234" });

    await desktopIpc.studioHfSearch({ query: "Qwen", kind: "model", limit: 5, safetensorsOnly: true });
    expect(invokeMock).toHaveBeenLastCalledWith("studio_hf_search", {
      query: "Qwen",
      kind: "model",
      limit: 5,
      safetensorsOnly: true,
    });

    await desktopIpc.studioHfPull({ repoId: "Qwen/Qwen2.5", revision: "a".repeat(40), kind: "model" });
    expect(invokeMock).toHaveBeenLastCalledWith("studio_hf_pull", {
      repoId: "Qwen/Qwen2.5",
      revision: "a".repeat(40),
      kind: "model",
    });

    await desktopIpc.studioHfPush({
      confirmation: "PUSH_HUGGINGFACE_HUB",
      repoId: "alice/lora",
      artifactKind: "lora_adapter",
      runId: "ft-1",
      private: true,
      license: "apache-2.0",
    });
    expect(invokeMock).toHaveBeenLastCalledWith(
      "studio_hf_push",
      expect.objectContaining({
        repoId: "alice/lora",
        artifactKind: "lora_adapter",
        confirmation: "PUSH_HUGGINGFACE_HUB",
      }),
    );
  });

  it("maps SSH Remote GPU and Keychain IPC commands cleanly", async () => {
    invokeMock
      .mockResolvedValueOnce({
        execution_mode: "ssh_remote",
        ssh: { configured: true, host_id: "pod1", target: "ubuntu@gpu.example.net:2222", host_key_policy: "strict", has_key: false },
      })
      .mockResolvedValueOnce({ backend: "ssh_remote", reachable: true, gpu_name: "NVIDIA A100" })
      .mockResolvedValueOnce({ backend: "keychain", windows_max_blob_bytes: 2560, slots: [{ slot: "ssh_key:pod1", present: true, backend: "keychain" }] })
      .mockResolvedValueOnce({ slot: "ssh_key:pod1", present: true, backend: "keychain", encoded_bytes: 600, windows_compatible: true, warning: null })
      .mockResolvedValueOnce({ slot: "ssh_key:pod1", deleted: true, present: false, backend: "keychain" });

    const cfg = await desktopIpc.studioSshConfigure({
      hostId: "pod1",
      hostname: "gpu.example.net",
      port: 2222,
      username: "ubuntu",
      hostKeyPolicy: "strict",
      setAsDefaultMode: true,
    });
    expect(cfg.execution_mode).toBe("ssh_remote");
    expect(invokeMock).toHaveBeenLastCalledWith("studio_ssh_configure", {
      hostId: "pod1",
      hostname: "gpu.example.net",
      port: 2222,
      username: "ubuntu",
      hostKeyPolicy: "strict",
      setAsDefaultMode: true,
    });

    const probe = await desktopIpc.studioSshProbe("pod1");
    expect(probe.reachable).toBe(true);
    expect(invokeMock).toHaveBeenLastCalledWith("studio_ssh_probe", { hostId: "pod1" });

    const st = await desktopIpc.secretsStatus("ssh_key:pod1");
    expect(st.windows_max_blob_bytes).toBe(2560);
    expect(invokeMock).toHaveBeenLastCalledWith("secrets_status", { slot: "ssh_key:pod1" });

    const saved = await desktopIpc.secretsSet("ssh_key:pod1", "PEM_KEY");
    expect(saved.present).toBe(true);
    expect(invokeMock).toHaveBeenLastCalledWith("secrets_set", { slot: "ssh_key:pod1", value: "PEM_KEY" });

    const del = await desktopIpc.secretsDelete("ssh_key:pod1");
    expect(del.deleted).toBe(true);
    expect(invokeMock).toHaveBeenLastCalledWith("secrets_delete", { slot: "ssh_key:pod1" });
  });

  it("fails closed when normalizing non-VALID dataset verification states (DF9-01)", async () => {
    invokeMock.mockResolvedValueOnce({
      datasets: [
        {
          manifest_artifact_id: "m-valid",
          manifest_content_hash: "sha256:111",
          manifest_schema: "dataforge.m11.v1",
          published_at: "2026-12-05T00:00:00Z",
          verification_state: "VALID",
        },
        {
          manifest_artifact_id: "m-unknown",
          manifest_content_hash: "sha256:222",
          manifest_schema: "dataforge.m11.v1",
          published_at: "2026-12-05T00:00:00Z",
          verification_state: "UNKNOWN",
        },
        {
          manifest_artifact_id: "m-missing",
          manifest_content_hash: "sha256:333",
          manifest_schema: "dataforge.m11.v1",
          published_at: "2026-12-05T00:00:00Z",
        },
      ],
      counts: { datasets: 3, pairs: 0, vectors: 0, runs: 0 },
      vectors: [],
      runs: [],
    });

    const ov = await desktopIpc.studioOverview();
    expect(ov.datasets.map((d) => [d.manifestArtifactId, d.verificationState])).toEqual([
      ["m-valid", "VALID"],
      ["m-unknown", "FAILED"],
      ["m-missing", "FAILED"],
    ]);
  });
});

it("passes Impact thresholds and gate policy through IPC", async () => {
  invokeMock.mockResolvedValue({});
  const compare = { baselineEvalId: "a", candidateEvalId: "b", aaNoiseBand: 0, minCoverageRatio: 1 };
  const gate = { comparisonId: "c", aaNoiseBand: 0.01, minCoverageRatio: 0.8, requireStatSigImprovement: true };
  await desktopIpc.impactCompare(compare);
  await desktopIpc.impactGate(gate);
  expect(invokeMock.mock.calls).toEqual([["impact_compare", compare], ["impact_gate", gate]]);
});
