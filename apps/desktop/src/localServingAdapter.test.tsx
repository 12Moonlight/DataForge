import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LocalServeChatStreamEvent, LocalServeStatusSnapshot, StudioHfPulledItem } from "./desktopIpc";
import { HfModelActions } from "./HfModelBrowser";
import { hfBrowserStrings } from "./hfBrowserStrings";
import { LanguageProvider } from "./i18n";
import { LocalChatShell } from "./LocalChatShell";
import { LocalServePanel } from "./LocalServePanel";
import { createLocalServingSession, type LocalServingApi } from "./localServingAdapter";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({
  invoke: invokeMock,
  Channel: class MockChannel<T> {
    onmessage: ((msg: T) => void) | null = null;
  },
}));

const sha256 = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d";
const snapshotId = "a".repeat(64);
const selection = { snapshotId, model: "df-" + sha256 };

function loadedStatus(overrides: Partial<LocalServeStatusSnapshot> = {}): LocalServeStatusSnapshot {
  return {
    runtimeAvailable: true,
    loaded: true,
    ownerEpoch: 7,
    listenerEpoch: null,
    snapshotId,
    model: selection.model,
    contextTokens: 2048,
    residentBytes: 128 * 1024 * 1024,
    pssBytes: 120 * 1024 * 1024,
    rssBytes: 132 * 1024 * 1024,
    vramBytes: null,
    httpServing: false,
    httpPort: null,
    activeProfiles: 0,
    chatActive: false,
    ...overrides,
  };
}

function makeMockApi(): LocalServingApi {
  let listenerEpoch: number | null = null;
  return {
    localServeUnload: vi.fn(async () => ({
      ownerEpoch: 7,
      ticket: 11,
      workerExited: true,
      portClosed: true,
      invalidated: true,
    })),
    localServeChatSend: vi.fn(async ({ ownerEpoch, attemptId }, onEvent: (e: LocalServeChatStreamEvent) => void) => {
      const bindingId = "1".repeat(32);
      const turnId = "2".repeat(32);
      onEvent({ type: "bound", epoch: ownerEpoch, attempt: attemptId, bindingId, turnId, model: selection.model });
      onEvent({
        type: "snapshot",
        epoch: ownerEpoch,
        attempt: attemptId,
        bindingId,
        turnId,
        view: { receipt: 1, kind: "delta", last_delta: "Hello world" },
        ui_state: "receiving",
      });
      onEvent({
        type: "snapshot",
        epoch: ownerEpoch,
        attempt: attemptId,
        bindingId,
        turnId,
        view: { receipt: 2, kind: "stop", last_delta: "Hello world" },
        ui_state: "receiving",
      });
      onEvent({
        type: "snapshot",
        epoch: ownerEpoch,
        attempt: attemptId,
        bindingId,
        turnId,
        view: { receipt: 3, kind: "end", last_delta: "Hello world" },
        ui_state: "wire_ended",
      });
      onEvent({
        type: "owner",
        epoch: ownerEpoch,
        attempt: attemptId,
        reason: "stop",
        workerDone: true,
        drained: true,
      });
      return { ownerEpoch, attempt: attemptId, completed: true, cancelled: false };
    }),
    localServeChatCancel: vi.fn(async (ownerEpoch, attemptId) => ({
      ownerEpoch,
      ticket: 12,
      attempt: attemptId,
      cancelApplied: true,
      quiescent: true,
      readerRetired: true,
      drained: true,
    })),
    localServeHttpStart: vi.fn(async (ownerEpoch = 7) => {
      listenerEpoch = 1;
      return {
        ownerEpoch,
        ticket: 13,
        listenerEpoch: 1,
        port: 49200,
        baseUrl: "http://127.0.0.1:49200/v1",
        model: selection.model,
        listening: true,
      };
    }),
    localServeHttpStop: vi.fn(async (ownerEpoch) => {
      listenerEpoch = null;
      return {
        ownerEpoch,
        ticket: 14,
        listenerEpoch: 1,
        listenerClosed: true,
        portReleased: true,
      };
    }),
    localServeCopyProfile: vi.fn(async () => ({
      copied: true,
      profileId: "prof-test-1",
      label: null,
      baseUrl: "http://127.0.0.1:49200/v1",
      model: selection.model,
      listenerEpoch: 1,
    })),
    localServeRevokeProfile: vi.fn(async () => ({
      revokedCount: 1,
      activeProfiles: 0,
    })),
    localServeProbeTools: vi.fn(async () => ({
      supported: true,
      model: selection.model,
      ownerEpoch: 7,
      listenerPort: 49200,
      toolCallsCount: 1,
      toolNames: ["get_local_time"],
      finishReason: "tool_calls",
    })),
    localServeQuit: vi.fn(async () => ({
      ownerEpoch: 7,
      ticket: 15,
      listenerEpoch,
      listenerClosed: true,
      portReleased: true,
      workerExited: true,
      ownerRetired: true,
    })),
  };
}

afterEach(() => {
  cleanup();
  invokeMock.mockReset();
});

describe("localServingAdapter", () => {
  it("updates status telemetry when the matching turn resolves without replacing the lease", async () => {
    const api = makeMockApi();
    const send = api.localServeChatSend;
    const initial = {
      backendRequested: "cuda", backendActual: "unknown", kvCacheDtypeRequested: "auto", kvCacheDtypeActual: "unknown",
      gpuLayersRequested: null, gpuLayersActual: null, contextRequested: 2048, contextActual: null,
      chatTemplateSource: "unknown", ttftMs: null, prefillTokPerS: null, decodeTokPerS: null,
      peakRssMb: null, peakVramMb: null, freeVramMb: null, memoryStatus: "unavailable" as const,
      backendFallbackDetected: false, kvCacheFallbackDetected: false, fallbackReason: null,
    };
    api.localServeChatSend = async (...args) => ({
      ...await send(...args),
      runtimeTelemetry: { ...initial, backendActual: "cpu", backendFallbackDetected: true },
    });
    const { chatLease } = createLocalServingSession(selection, loadedStatus({ runtimeTelemetry: initial }), api);
    expect(chatLease.runtimeTelemetry).toEqual(initial);
    render(<LocalChatShell language="en" selection={selection} session={chatLease} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Hi" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Backend cuda → cpu");
    expect(screen.getByText("Hello world")).toBeVisible();
    expect(chatLease.runtimeTelemetry?.backendActual).toBe("cpu");
  });

  it("drives LocalChatShell through bound, delta, stop, end, owner confirmation, and unload", async () => {
    const api = makeMockApi();
    const session = createLocalServingSession(selection, loadedStatus(), api);

    render(<LocalChatShell language="en" selection={selection} session={session.chatLease} />);
    expect(screen.getByRole("status")).toHaveTextContent("Ready");

    fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "Hi" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
    });

    expect(screen.getByRole("status")).toHaveTextContent("Reply complete");
    expect(screen.getByText("Hello world")).toBeVisible();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Unload model" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Model unloaded");
    expect(api.localServeUnload).toHaveBeenCalledTimes(1);
    expect(session.chatLease.reserve?.(null)).toBeNull();
    expect(session.owner.startServing()).toBeNull();
  });

  it("drives LocalServePanel start, copyProfile, revokeProfile, probeTools, stop, and quit", async () => {
    const api = makeMockApi();
    const session = createLocalServingSession(selection, loadedStatus(), api);

    render(
      <LocalServePanel
        language="en"
        selection={selection}
        owner={session.owner}
        chatView={<div>Chat child</div>}
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent("Not serving");
    expect(screen.getByRole("button", { name: "Copy endpoint and model" })).toBeDisabled();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Serve locally" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Serving locally");
    expect(screen.getByText("49200")).toBeVisible();

    const copyBtn = screen.getByRole("button", { name: "Copy endpoint and model" });
    expect(copyBtn).toBeEnabled();
    await act(async () => {
      fireEvent.click(copyBtn);
    });
    expect(api.localServeCopyProfile).toHaveBeenCalledWith(7);
    expect(screen.getByText("Connection profile copied to clipboard.")).toBeVisible();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Probe tools" }));
    });
    expect(api.localServeProbeTools).toHaveBeenCalledWith(7);
    expect(screen.getByText(/Tool calling supported.*get_local_time/)).toBeVisible();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Revoke keys" }));
    });
    expect(api.localServeRevokeProfile).toHaveBeenCalledWith(undefined);
    expect(screen.getByText(/Revoked active local API keys.*\(1\)/)).toBeVisible();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Stop serving" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Local serving stopped");
    expect(screen.getByRole("button", { name: "Copy endpoint and model" })).toBeDisabled();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Quit Desktop" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Desktop shutdown confirmed");
  });

  it("loads verified GGUF on explicit Run click when localServeEnabled is true", async () => {
    const filename = "SmolLM2-135M-Instruct-Q4_K_M.gguf";
    const row: StudioHfPulledItem = {
      repo_id: "bartowski/SmolLM2-135M-Instruct-GGUF",
      revision: "f".repeat(40),
      kind: "model",
      local_dir: "models/smollm2",
      pulled_at: "2026-12-16T00:00:00Z",
      base_model_path: "models/smollm2/" + filename,
      artifact_path: "models/smollm2/" + filename,
      file_count: 1,
      total_bytes: 105454432,
      gguf_verify_id: snapshotId,
      gguf_origin: {
        source: "hub",
        repo_id: "bartowski/SmolLM2-135M-Instruct-GGUF",
        revision: "f".repeat(40),
        file_count: 1,
        base_models: [],
        files: [{ filename, sha256 }],
      },
    };
    const verifiedRow = {
      ...row,
      chat_preflight: {
        profile: "smollm2-135m-instruct-b13171-linux-cpu-v1",
        result: "compatible",
        model_sha256: sha256,
      },
    };

    invokeMock.mockImplementation(async (cmd: string) => {
      if (cmd === "hf_downloads_list") {
        return { verified_gguf: snapshotId, pulled_models: [verifiedRow], pulled_datasets: [], downloads: [] };
      }
      if (cmd === "local_serve_load") {
        return loadedStatus();
      }
      throw new Error(`unexpected invoke: ${cmd}`);
    });

    render(
      <LanguageProvider>
        <HfModelActions entry={row} hardware={{ ramMb: 8192 }} localServeEnabled />
      </LanguageProvider>,
    );

    const labels = hfBrowserStrings.en;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: labels.checkChat }));
    });

    const readiness = within(screen.getByRole("region", { name: labels.runReadiness }));
    const runBtn = readiness.getByRole("button", { name: labels.runModel });
    expect(runBtn).toBeEnabled();

    await act(async () => {
      fireEvent.click(runBtn);
    });

    expect(invokeMock).toHaveBeenCalledWith("local_serve_load", { snapshotId });
    expect(readiness.getByRole("heading", { name: "Local model" })).toBeVisible();
    expect(readiness.getByRole("button", { name: "Serve locally" })).toBeEnabled();
  });
});
