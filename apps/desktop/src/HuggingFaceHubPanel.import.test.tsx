import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HuggingFaceHubSearchPullPanel } from "./HuggingFaceHubPanel";
import { hfBrowserStrings } from "./hfBrowserStrings";
import { LanguageProvider } from "./i18n";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

const labels = hfBrowserStrings.en;
const verifyId = "a".repeat(64);
const filename = "SmolLM2-135M-Instruct-Q4_K_M.gguf";
const localDir = "/workspace/studio/hf/models/local-model";
const localPath = localDir + "/" + filename;
const digest = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d";
const row = {
  repo_id: "", kind: "model", revision: "", local_dir: localDir,
  base_model_path: localPath, artifact_path: localPath,
  file_count: 1, total_bytes: 105454432, gguf_verify_id: verifyId,
  gguf_origin: { source: "unknown", repo_id: null, revision: null, base_models: [],
    file_count: 1, files: [{ filename, sha256: digest }] },
};

beforeEach(() => {
  invokeMock.mockReset();
  vi.stubGlobal("localStorage", { getItem: () => null, setItem: vi.fn() });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Completing a local GGUF import", () => {
  it.each([labels.discoverTab, labels.downloadsTab])(
    "refreshes Library without taking the user away from %s", async destination => {
      let complete!: () => void;
      const pending = new Promise<void>(resolve => { complete = resolve; });
      let imported = false;
      const onSelectBase = vi.fn();
      invokeMock.mockImplementation(async (command: string, args?: { verifyGguf?: string; action?: string }) => {
        switch (command) {
          case "studio_hf_search": return { results: [] };
          case "hf_import_gguf":
            await pending;
            imported = true;
            return { ok: true, reused: false };
          case "hf_downloads_list":
            return {
              downloads: [], pulled_datasets: [],
              verified_gguf: args?.verifyGguf,
              pulled_models: !imported ? [] : args?.verifyGguf === verifyId ? [{
                ...row, chat_preflight: {
                  result: "compatible", profile: "smollm2-135m-instruct-b13171-linux-cpu-v1", model_sha256: digest,
                },
              }] : [row],
            };
          default: return {};
        }
      });
      render(<LanguageProvider>
        <HuggingFaceHubSearchPullPanel ready onSelectBaseModel={onSelectBase} />
      </LanguageProvider>);
      fireEvent.click(await screen.findByRole("tab", { name: labels.libraryTab + " (0)" }));
      fireEvent.click(screen.getByRole("button", { name: labels.importGguf }));
      expect(screen.getByRole("button", { name: labels.importGguf })).toBeDisabled();
      expect(invokeMock).toHaveBeenCalledWith("hf_import_gguf", undefined);

      const tab = screen.getByRole("tab", { name: destination });
      fireEvent.click(tab);
      expect(tab).toHaveAttribute("aria-selected", "true");
      await act(async () => complete());
      const updatedLibrary = await screen.findByRole("tab", { name: labels.libraryTab + " (1)" });
      expect(tab).toHaveAttribute("aria-selected", "true");
      expect(updatedLibrary).toHaveAttribute("aria-selected", "false");

      fireEvent.click(updatedLibrary);
      fireEvent.click(await screen.findByRole("button", { name: labels.checkChat }));
      const readiness = within(await screen.findByRole("region", { name: labels.runReadiness }));
      expect(readiness.getByRole("button", { name: labels.runModel })).toBeDisabled();
      expect(onSelectBase).not.toHaveBeenCalled();
      expect(invokeMock.mock.calls.filter(([cmd]) => cmd === "hf_import_gguf")).toHaveLength(1);
      expect(invokeMock.mock.calls.some(([, args]) => args?.action === "start")).toBe(false);
    },
  );
});

describe("Slow active-download inventory", () => {
  function listing(downloaded: number, models: typeof row[] = []) {
    return { pulled_models: models, pulled_datasets: [], downloads: [{ download_id: verifyId,
      status: "downloading", repo_id: "sample/gguf", downloaded_bytes: downloaded, total_bytes: 100 }] };
  }

  function delayedListing() {
    let resolve!: (value: ReturnType<typeof listing>) => void;
    const promise = new Promise<ReturnType<typeof listing>>((done) => { resolve = done; });
    return { promise, resolve };
  }

  const reads = () => invokeMock.mock.calls.filter(([name]) => name === "hf_downloads_list").length;

  async function openHub() {
    vi.useFakeTimers();
    await act(async () => render(<LanguageProvider>
      <HuggingFaceHubSearchPullPanel ready onSelectBaseModel={vi.fn()} />
    </LanguageProvider>));
  }

  const tick = async (ms: number) => {
    await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  };

  it("lets a slow periodic result arrive and starts polling again after it settles", async () => {
    const slow = delayedListing();
    const later = delayedListing();
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "hf_downloads_list") {
        if (reads() === 1) return listing(10);
        if (reads() === 2) return slow.promise;
        return later.promise;
      }
      return {};
    });
    await openHub();
    fireEvent.click(screen.getByRole("tab", { name: labels.downloadsTab + " (1)" }));
    expect(screen.getByText(/\(10%\)/)).toBeVisible();
    await tick(1500);
    expect(reads()).toBe(2);
    await tick(3000);
    await act(async () => slow.resolve(listing(80)));
    expect(screen.getByText(/\(80%\)/)).toBeVisible();
    expect(reads()).toBe(2);
    await tick(1500);
    expect(reads()).toBe(3);
  });

  it("allows an explicit import refresh to supersede a slow poll without reviving its old row", async () => {
    const abandoned = delayedListing();
    const fresh = delayedListing();
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "hf_import_gguf") return { ok: true, reused: false };
      if (command === "hf_downloads_list") {
        if (reads() === 1) return listing(10);
        if (reads() === 2) return abandoned.promise;
        return fresh.promise;
      }
      return {};
    });
    await openHub();
    fireEvent.click(screen.getByRole("tab", { name: labels.libraryTab + " (0)" }));
    await tick(1500);
    expect(reads()).toBe(2);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: labels.importGguf })));
    expect(reads()).toBe(3);
    await act(async () => abandoned.resolve(listing(50, [{ ...row, repo_id: "sample/stale" }])));
    expect(screen.queryByText("sample/stale")).toBeNull();
    await tick(3000);
    expect(reads()).toBe(3);
    await act(async () => fresh.resolve(listing(90, [row])));
    expect(screen.getByRole("tab", { name: labels.libraryTab + " (1)" })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByText("sample/stale")).toBeNull();
    expect(invokeMock.mock.calls.some(([, args]) => args?.action === "start")).toBe(false);
  });
});
