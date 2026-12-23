import { describe, expect, it } from "vitest";
import type { LocalModel, StudioHfPulledItem } from "../desktopIpc";
import { buildLibraryBaseModels, isLocalFilesystemPath } from "./libraryBaseModels";

describe("libraryBaseModels", () => {
  it("merges pulled HF models and local models, deduplicates paths, skips adapters, and sorts safetensors before GGUF", () => {
    const pulled: StudioHfPulledItem[] = [
      {
        kind: "model",
        repo_id: "org/gguf-model",
        revision: "abcdef123456",
        local_dir: "/models/org--gguf-model",
        base_model_path: "/models/org--gguf-model/model.Q4_K_M.gguf",
        total_bytes: 2 * 1024 ** 3,
        file_count: 1,
        pulled_at: "2026-12-21T00:00:00Z",
        gguf_origin: {
          source: "hub",
          repo_id: "org/gguf-model",
          revision: "abcdef123456",
          base_models: ["Qwen/Qwen2.5-3B-Instruct"],
          file_count: 1,
          files: [{ filename: "model.Q4_K_M.gguf", sha256: "a".repeat(64) }],
        },
      },
      {
        kind: "model",
        repo_id: "Qwen/Qwen2.5-3B-Instruct",
        revision: "123456abcdef",
        local_dir: "/models/Qwen--Qwen2.5-3B-Instruct/",
        base_model_path: "/models/Qwen--Qwen2.5-3B-Instruct/",
        total_bytes: 6 * 1024 ** 3,
        file_count: 3,
        pulled_at: "2026-12-21T00:00:00Z",
      },
      {
        kind: "dataset",
        repo_id: "org/some-dataset",
        revision: "111111222222",
        local_dir: "/datasets/some-dataset",
        total_bytes: 1024,
        file_count: 1,
        pulled_at: "2026-12-21T00:00:00Z",
      },
    ];

    const local: LocalModel[] = [
      // Duplicate of pulled safetensors dir (trailing slash stripped)
      {
        source: "workspace",
        name: "Qwen--Qwen2.5-3B-Instruct",
        path: "/models/Qwen--Qwen2.5-3B-Instruct",
        size_bytes: 6 * 1024 ** 3,
        format: ".safetensors",
        quantization: null,
        runnable_gguf: false,
      },
      // Duplicate of pulled GGUF inside same local_dir
      {
        source: "global",
        name: "other-shard.gguf",
        path: "/models/org--gguf-model/other-shard.gguf",
        size_bytes: 1024 ** 3,
        format: ".gguf",
        quantization: "Q4_K_M",
        runnable_gguf: true,
      },
      // Adapter must be skipped
      {
        source: "workspace",
        name: "my-lora-adapter",
        path: "/models/my-lora-adapter",
        size_bytes: 50 * 1024 ** 2,
        format: "adapter",
        quantization: null,
        runnable_gguf: false,
      },
      // Unique local safetensors directory
      {
        source: "external",
        name: "Llama-3.2-1B-Instruct",
        path: "/external/Llama-3.2-1B-Instruct",
        size_bytes: 2.5 * 1024 ** 3,
        format: ".safetensors",
        quantization: null,
        runnable_gguf: false,
      },
      // Unique local GGUF file
      {
        source: "external",
        name: "local-chat.Q4_K_M.gguf",
        path: "/external/local-chat.Q4_K_M.gguf",
        size_bytes: 4 * 1024 ** 3,
        format: ".gguf",
        quantization: "Q4_K_M",
        runnable_gguf: true,
      },
    ];

    const options = buildLibraryBaseModels(pulled, local);

    expect(options.map((o) => o.value)).toEqual([
      "/external/Llama-3.2-1B-Instruct",
      "/models/Qwen--Qwen2.5-3B-Instruct/",
      "/external/local-chat.Q4_K_M.gguf",
      "/models/org--gguf-model/model.Q4_K_M.gguf",
    ]);
    expect(options[0].format).toBe(".safetensors");
    expect(options[1].repoId).toBe("Qwen/Qwen2.5-3B-Instruct");
    expect(options[2].format).toBe(".gguf");
    expect(options[2].label).toContain("(Q4_K_M)");
    expect(options[3].repoId).toBe("Qwen/Qwen2.5-3B-Instruct");
    expect(options[3].label).toContain("org/gguf-model (model.Q4_K_M.gguf)");
  });

  it("detects POSIX, home-relative, and Windows local filesystem paths", () => {
    expect(isLocalFilesystemPath("/Users/alice/models/qwen")).toBe(true);
    expect(isLocalFilesystemPath("~/models/qwen")).toBe(true);
    expect(isLocalFilesystemPath("C:\\models\\qwen")).toBe(true);
    expect(isLocalFilesystemPath("Qwen/Qwen2.5-3B-Instruct")).toBe(false);
    expect(isLocalFilesystemPath("facebook/nllb-200-distilled-600M")).toBe(false);
  });
});
