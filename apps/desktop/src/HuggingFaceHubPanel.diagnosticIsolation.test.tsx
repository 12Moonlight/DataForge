import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { LocalRuntimeStatus, StudioHfDownloadsResult, StudioHfPulledItem } from "./desktopIpc";
import { HuggingFaceHubSearchPullPanel } from "./HuggingFaceHubPanel";
import { hfBrowserStrings } from "./hfBrowserStrings";
import { LanguageProvider } from "./i18n";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

const labels = hfBrowserStrings.en;
const digest = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d";
const verifyId = "b".repeat(64);
const filename = "SmolLM2-135M-Instruct-Q4_K_M.gguf";
const folder = "/fixture/models/local";
const row: StudioHfPulledItem = {
  repo_id: "", revision: "", kind: "model", local_dir: folder, pulled_at: "2026-01-01T00:00:00Z",
  base_model_path: folder + "/" + filename, artifact_path: folder + "/" + filename,
  file_count: 1, total_bytes: 105454432, gguf_verify_id: verifyId,
  gguf_origin: { source: "unknown", repo_id: null, revision: null, file_count: 1,
    base_models: [], files: [{ filename, sha256: digest }] },
};

function deferred<T>() {
  let resolve!: (t: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

afterEach(() => {
  cleanup();
  invokeMock.mockReset();
  vi.unstubAllGlobals();
});

it("isolates the same GGUF's file verification from an overlapping diagnostic Stop in Library", async () => {
  vi.stubGlobal("localStorage", { getItem: () => null, setItem: vi.fn() });
  const verification = deferred<StudioHfDownloadsResult>(), stop = deferred<LocalRuntimeStatus>();
  const onSelectBaseModel = vi.fn();
  const library: StudioHfDownloadsResult = { pulled_models: [row], pulled_datasets: [], downloads: [] };
  const ready: LocalRuntimeStatus = {
    phase: "ready", build: "b13171", context: 512, probeSha256: digest,
  };
  invokeMock.mockImplementation(async (command: string, args?: { action?: string; verifyGguf?: string }) => {
    switch (command) {
      case "list_local_models": return { models: [], registered_paths: [], truncated: false };
      case "hf_downloads_list":
        return args?.verifyGguf === verifyId ? verification.promise : library;
      case "local_runtime_control":
        if (args?.action === "status") return ready;
        if (args?.action === "stop") return stop.promise;
        break;
      case "studio_hf_search": return { results: [] };
      case "studio_local_probe": return {};
    }
    throw Error("unexpected desktop command in diagnostic-isolation fixture");
  });

  render(<LanguageProvider>
    <HuggingFaceHubSearchPullPanel ready onSelectBaseModel={onSelectBaseModel} />
  </LanguageProvider>);
  fireEvent.click(await screen.findByRole("tab", { name: labels.libraryTab + " (1)" }));
  const libraryView = within(screen.getByRole("region", { name: labels.pulledLibrary }));
  expect(await libraryView.findByText("llama-server b13171 · Ready")).toBeVisible();

  fireEvent.click(libraryView.getByRole("button", { name: labels.checkChat }));
  expect(invokeMock.mock.calls).toContainEqual(["hf_downloads_list", { verifyGguf: verifyId }]);
  const stopEngine = libraryView.getByRole("button", { name: "Stop engine" });
  fireEvent.click(stopEngine);
  expect(stopEngine).toBeDisabled();
  expect(libraryView.queryByRole("region", { name: labels.runReadiness })).not.toBeInTheDocument();

  const verifiedRow = { ...row, chat_preflight: {
    result: "compatible", profile: "smollm2-135m-instruct-b13171-linux-cpu-v1", model_sha256: digest,
  } };
  await act(async () => verification.resolve({ ...library, verified_gguf: verifyId, pulled_models: [verifiedRow] }));
  expect(stopEngine).toBeDisabled();
  const readiness = within(await libraryView.findByRole("region", { name: labels.runReadiness }));
  fireEvent.click(readiness.getByText(labels.chatPreview));
  const chat = within(readiness.getByRole("region", { name: labels.chatPreview + " · " + filename }));
  function chatStaysOff() {
    expect(readiness.getByRole("button", { name: labels.runModel })).toBeDisabled();
    expect(chat.getByRole("textbox")).toBeDisabled();
    for (const b of chat.getAllByRole("button")) expect(b).toBeDisabled();
    expect(libraryView.queryByRole("button", { name: /^(Serve locally|Stop serving|Copy connection)/i }))
      .not.toBeInTheDocument();
  }
  chatStaysOff();

  await act(async () => stop.resolve({ phase: "stopped", build: "b13171" }));
  expect(libraryView.getByText("llama-server b13171 · Stopped")).toBeVisible();
  expect(libraryView.getByRole("button", { name: "Start engine check" })).toBeEnabled();
  // Diagnostic Stop neither retires the verified selection nor confirms any Serve/Chat action.
  expect(readiness.getByText(digest)).toBeVisible();
  chatStaysOff();
  expect(libraryView.queryByText("Local serving stopped")).not.toBeInTheDocument();
  expect(onSelectBaseModel).not.toHaveBeenCalled();
  expect(invokeMock.mock.calls.filter(([cmd]) => cmd === "list_local_models")).toEqual([["list_local_models", {}]]);
  const permitted = new Set(["list_local_models", "hf_downloads_list", "local_runtime_control", "studio_hf_search", "studio_local_probe"]);
  expect(invokeMock.mock.calls.filter(([cmd]) => !permitted.has(cmd))).toEqual([]);
  const diagnosticActions = invokeMock.mock.calls
    .filter(([cmd, args]) => cmd === "local_runtime_control" && args?.action !== "status");
  expect(diagnosticActions).toEqual([["local_runtime_control", { action: "stop" }]]);
});

it("shows transfer metrics, stale connections, verification and reclaimed space", async () => {
  vi.stubGlobal("localStorage", { getItem: () => null, setItem: vi.fn() });
  const downloads = [
    { download_id: "a", status: "downloading", downloaded_bytes: 25, total_bytes: 100,
      updated_at: new Date(Date.now() - 11000).toISOString(), speed_bps: 13002342, eta_seconds: 135, retry_count: 2 },
    { download_id: "b", status: "verifying", downloaded_bytes: 100, total_bytes: 100 },
    { download_id: "d", status: "failed", error_code: "DF618", error: "SHA-256 mismatch" },
    { download_id: "e", status: "failed" },
    { download_id: "c", status: "cancelled", freed_bytes: 2 ** 31 },
  ];
  invokeMock.mockImplementation(async (command: string) => command === "hf_downloads_list"
    ? { downloads, pulled_models: [], pulled_datasets: [] } : { results: [] });
  render(<LanguageProvider><HuggingFaceHubSearchPullPanel ready onSelectBaseModel={vi.fn()} /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("tab", { name: labels.downloadsTab + " (2)" }));
  for (const detail of ["DF618", "SHA-256 mismatch", "No reason recorded. Check Diagnostics.", "12.4 MiB/s", "~2m 15s", labels.stalled, labels.verifying, labels.verifyDetail,
    "Reconnecting (attempt 2/5)…", "Cancelled & freed 2.00 GiB"]) {
    expect(screen.getByText(detail)).toBeVisible();
  }
});
