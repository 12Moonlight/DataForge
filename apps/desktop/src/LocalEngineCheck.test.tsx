import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalEngineCheck } from "./LocalEngineCheck";
import { LanguageProvider } from "./i18n";
import type { LocalRuntimeStatus } from "./desktopIpc";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const startName = "Start engine check";
const stopName = "Stop engine";
const stops = () => invokeMock.mock.calls.filter(([cmd, args]) =>
  cmd === "local_runtime_control" && args?.action === "stop");
function mount() {
  return render(<LanguageProvider><LocalEngineCheck /></LanguageProvider>);
}

beforeEach(() => {
  invokeMock.mockReset();
  vi.stubGlobal("localStorage", { getItem: () => null, setItem: vi.fn() });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Local engine diagnostic Stop", () => {
  it("does not submit a second Stop while waiting for native confirmation", async () => {
    const stop = deferred<LocalRuntimeStatus>();
    invokeMock.mockImplementation((_cmd: string, args: { action: string }) =>
      args.action === "stop" ? stop.promise : Promise.resolve({ phase: "ready" }));
    mount();
    const button = await screen.findByRole("button", { name: stopName });
    // Batch both activations before React paints the disabled confirmation UI.
    act(() => {
      button.click();
      expect(button).toBeEnabled();
      button.click();
    });
    expect(stops()).toHaveLength(1);
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByRole("button", { name: startName })).toBeNull();

    await act(async () => stop.resolve({ phase: "stopped" }));
    expect(screen.getByText(/· Stopped/)).toBeVisible();
    expect(screen.getByRole("button", { name: startName })).toBeEnabled();
    expect(stops()).toHaveLength(1);
  });

  it("allows Stop during Start and retries an unconfirmed Stop without accepting a stale Start", async () => {
    const pendingStart = deferred<LocalRuntimeStatus>();
    const firstStop = deferred<LocalRuntimeStatus>();
    invokeMock.mockImplementation((_cmd: string, args: { action: string }) => {
      switch (args.action) {
        case "start": return pendingStart.promise;
        case "stop": return stops().length === 1 ? firstStop.promise : Promise.resolve({ phase: "stopped" });
        default: return Promise.resolve({ phase: "stopped" });
      }
    });
    mount();
    fireEvent.click(await screen.findByRole("button", { name: startName }));
    const stop = await screen.findByRole("button", { name: stopName });
    expect(stop).toBeEnabled();
    fireEvent.click(stop);

    await act(async () => firstStop.reject(Error("fixture IPC unavailable")));
    expect(screen.getByText("Status unavailable. Retrying…")).toBeVisible();
    expect(stop).toBeEnabled();
    fireEvent.click(stop);
    await screen.findByText(/· Stopped/);
    await act(async () => pendingStart.resolve({ phase: "ready" }));
    expect(screen.getByText(/· Stopped/)).toBeVisible();
    expect(screen.queryByRole("button", { name: stopName })).toBeNull();
    expect(stops()).toHaveLength(2);
  });
});
