import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { desktopIpc } from "./desktopIpc";
import type { Selection } from "./LocalChatShell";
import { LocalServeGateway, type NativeServeGateway } from "./LocalServeGateway";
import type { LocalServeOwner } from "./LocalServePanel";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

const pick = { model: "df-" + "d".repeat(64), snapshotId: "2".repeat(64) };
const next = { ...pick, snapshotId: "b".repeat(64) };
const chat = <p>Current chat view</p>;
const unavailable = "No verified local model session";
const status = (value: string) => expect(screen.getByRole("status")).toHaveTextContent(value);
const button = (name: string) => screen.getByRole("button", { name });
const off = () => {
  status(unavailable);
  for (const name of ["Chat here", "Serve locally", "Stop serving", "Quit Desktop"]) expect(button(name)).toBeDisabled();
};
const view = (gateway?: NativeServeGateway | null, selection: Selection = pick, language: "en" | "vi" = "en") =>
  <LocalServeGateway gateway={gateway} selection={selection} language={language} chatView={chat} />;

function fixture(selection = pick) {
  const documentEpoch = {};
  let loss = () => {};
  const release = vi.fn();
  const unwatch = vi.fn();
  const sourceCurrent = vi.fn(() => true);
  const owner: LocalServeOwner = {
    ...selection,
    epoch: {},
    isSourceCurrent: vi.fn(() => true),
    watchSourceLoss: vi.fn(() => () => {}),
    observeListener: vi.fn(() => ({ kind: "idle" as const })),
    startServing: vi.fn(() => null),
    stopServing: vi.fn(() => null),
    quitDesktop: vi.fn(() => null),
  };
  type Projection = Awaited<ReturnType<NativeServeGateway["acquireAdmittedOwner"]>>;
  let resolve!: (value: Projection) => void, reject!: (error: Error) => void;
  const ready = new Promise<Projection>((yes, no) => { resolve = yes; reject = no; });
  const acquire = vi.fn<NativeServeGateway["acquireAdmittedOwner"]>(() => ready);
  const watch = vi.fn<NativeServeGateway["watchDocumentLoss"]>(callback => { loss = callback; return unwatch; });
  const gateway: NativeServeGateway = { documentEpoch, isCurrentDocument: sourceCurrent,
    watchDocumentLoss: watch, acquireAdmittedOwner: acquire };
  const projection = { documentEpoch, owner, detachProjection: release };
  return { gateway, owner, release, unwatch, watch, acquire, projection, sourceCurrent,
    accepted: () => act(async () => resolve(projection)),
    resolve: (value: Projection) => act(async () => resolve(value)),
    reject: () => act(async () => reject(new Error("fixture private projection failure"))),
    lose: () => act(() => { sourceCurrent.mockReturnValue(false); loss(); }),
  };
}

beforeEach(() => invokeMock.mockReset());
afterEach(cleanup);

describe("LocalServeGateway pending trusted projection", () => {
  it("does not let the registered diagnostic probe's Ready substitute for an Owner", async () => {
    const ui = render(view());
    off();
    invokeMock.mockResolvedValueOnce({ phase: "ready", build: "b13171", context: 512,
      probeSha256: pick.model.slice(3), model: pick.model, snapshotId: pick.snapshotId, port: 49152 });
    const probe = await desktopIpc.localRuntimeControl("status");
    ui.rerender(view(probe as unknown as NativeServeGateway));
    off();
    expect(screen.queryByText("49152")).not.toBeInTheDocument();
    expect(invokeMock.mock.calls).toEqual([["local_runtime_control", { action: "status" }]]);
  });

  it("keeps the panel locked until matching native projection; chat detaches without a host operation", async () => {
    const f = fixture();
    const ui = render(view(f.gateway));
    off();
    expect(f.acquire).toHaveBeenCalledTimes(1);
    const [selected, signal] = f.acquire.mock.calls[0];
    expect(selected).toEqual(pick);
    expect(signal.aborted).toBe(false);
    await f.accepted();
    status("Not serving");
    expect(button("Serve locally")).toBeEnabled();
    fireEvent.click(button("Chat here"));
    expect(screen.getByText("Current chat view")).toBeVisible();
    fireEvent.click(button("Close chat"));
    expect(screen.queryByText("Current chat view")).not.toBeInTheDocument();
    expect(f.release).not.toHaveBeenCalled();
    expect(f.owner.startServing).not.toHaveBeenCalled();
    expect(f.owner.stopServing).not.toHaveBeenCalled();
    expect(f.owner.quitDesktop).not.toHaveBeenCalled();
    // Language is presentation, not a different owner acquisition.
    ui.rerender(view(f.gateway, pick, "vi"));
    expect(button("Phục vụ trên máy")).toBeEnabled();
    expect(f.acquire).toHaveBeenCalledTimes(1);
    ui.unmount();
    expect(signal.aborted).toBe(true);
    expect(f.release).toHaveBeenCalledTimes(1);
    expect(f.unwatch).toHaveBeenCalledTimes(1);
    expect(f.owner.stopServing).not.toHaveBeenCalled();
    expect(f.owner.quitDesktop).not.toHaveBeenCalled();
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it.each(["new document, same selection", "new selection, same document"] as const)(
    "retires a late requested projection after %s", async changed => {
      const original = fixture();
      const replacement = fixture(changed === "new document, same selection" ? pick : next);
      const ui = render(view(original.gateway));
      const [, originalSignal] = original.acquire.mock.calls[0];
      if (changed === "new selection, same document") {
        // Same callable gateway and document; changing only the snapshot
        // starts an independent acquisition even with the same model digest.
        original.acquire.mockImplementationOnce((selected, signal) => replacement.acquire(selected, signal));
        ui.rerender(view(original.gateway, next));
      } else ui.rerender(view(replacement.gateway));
      expect(originalSignal.aborted).toBe(true);
      await original.accepted();
      off();
      expect(original.owner.observeListener).not.toHaveBeenCalled();
      expect(original.release).toHaveBeenCalledTimes(1);
      await replacement.resolve(changed === "new selection, same document"
        ? { ...replacement.projection, documentEpoch: original.gateway.documentEpoch }
        : replacement.projection);
      status("Not serving");
      expect(button("Serve locally")).toBeEnabled();
      expect(replacement.release).not.toHaveBeenCalled();
      expect(original.owner.stopServing).not.toHaveBeenCalled();
      expect(original.owner.quitDesktop).not.toHaveBeenCalled();
      expect(invokeMock).not.toHaveBeenCalled();
    },
  );

  it("keeps the replacement listener visible if cleanup of a late projection throws", async () => {
    const original = fixture(), replacement = fixture();
    const listener = {
      ...pick, ownerEpoch: replacement.owner.epoch, epoch: {}, port: 49152,
      isListening: () => true, watchLoss: () => () => {},
    };
    const observeListener = vi.fn(() => ({ kind: "serving" as const, listener }));
    original.release.mockImplementation(() => { throw new Error("fixture disposal failed"); });
    const ui = render(view(original.gateway));
    const [, originalSignal] = original.acquire.mock.calls[0];
    ui.rerender(view(replacement.gateway));
    expect(originalSignal.aborted).toBe(true);
    await replacement.resolve({
      ...replacement.projection, owner: { ...replacement.owner, observeListener },
    });
    status("Serving locally");
    expect(screen.getByText("49152")).toBeVisible();

    await original.accepted();
    status("Serving locally");
    expect(screen.getByText(pick.model)).toBeVisible();
    expect(screen.getByText("49152")).toBeVisible();
    expect(button("Stop serving")).toBeEnabled();
    expect(screen.queryByText("fixture disposal failed")).not.toBeInTheDocument();
    expect(original.release).toHaveBeenCalledTimes(1);
    expect(original.owner.observeListener).not.toHaveBeenCalled();
    expect(replacement.release).not.toHaveBeenCalled();
    expect(observeListener).toHaveBeenCalledTimes(1);
    for (const f of [original, replacement]) {
      expect(f.owner.startServing).not.toHaveBeenCalled();
      expect(f.owner.stopServing).not.toHaveBeenCalled();
      expect(f.owner.quitDesktop).not.toHaveBeenCalled();
    }
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it.each(["wrong-document", "wrong-snapshot", "stop-only", "retired-owner"] as const)(
    "never passes a %s projection to the actual panel", async (reason) => {
      const f = fixture();
      render(view(f.gateway));
      const { quitDesktop: _unused, ...incomplete } = f.owner;
      await f.resolve({
        ...f.projection,
        documentEpoch: reason === "wrong-document" ? {} : f.projection.documentEpoch,
        owner: reason === "wrong-snapshot" ? { ...f.owner, snapshotId: next.snapshotId } :
          reason === "retired-owner" ? { ...f.owner, isSourceCurrent: () => false } :
          reason === "stop-only" ? incomplete as unknown as LocalServeOwner : f.owner,
      });
      off();
      expect(f.owner.observeListener).not.toHaveBeenCalled();
      expect(f.release).toHaveBeenCalledTimes(1);
      expect(f.owner.startServing).not.toHaveBeenCalled();
      expect(f.owner.stopServing).not.toHaveBeenCalled();
      expect(f.owner.quitDesktop).not.toHaveBeenCalled();
    },
  );

  it("does not start an acquisition when document loss fires at enrollment", () => {
    const f = fixture();
    f.watch.mockImplementationOnce(callback => { callback(); return f.unwatch; });
    render(view(f.gateway));
    off();
    expect(f.acquire).not.toHaveBeenCalled();
    expect(f.unwatch).toHaveBeenCalledTimes(1);
  });

  it("drops the displayed view on exact document loss, not a claim that the listener stopped", async () => {
    const f = fixture();
    const ui = render(view(f.gateway));
    await f.accepted();
    fireEvent.click(button("Chat here"));
    expect(screen.getByText("Current chat view")).toBeVisible();
    f.lose();
    off();
    expect(screen.queryByText("Current chat view")).not.toBeInTheDocument();
    expect(screen.queryByText("Local serving stopped")).not.toBeInTheDocument();
    expect(f.owner.isSourceCurrent()).toBe(true);
    expect(f.release).toHaveBeenCalledTimes(1);
    expect(f.owner.stopServing).not.toHaveBeenCalled();
    expect(f.owner.quitDesktop).not.toHaveBeenCalled();
    ui.unmount();
    expect(f.release).toHaveBeenCalledTimes(1);
  });

  it("retains the validated owner and disposer if liveness reentrantly replaces projection fields", async () => {
    const original = fixture(), replacement = fixture();
    const observed: LocalServeOwner = {
      ...original.owner,
      isSourceCurrent() {
        projection.owner = replacement.owner;
        projection.detachProjection = replacement.release;
        // The trusted provider's methods can be rebound during a callback, too.
        Object.assign(observed, { observeListener: replacement.owner.observeListener });
        return true;
      },
    };
    const projection = { ...original.projection, owner: observed };
    const ui = render(view(original.gateway));
    await original.resolve(projection);
    status("Not serving");
    expect(original.owner.observeListener).toHaveBeenCalledTimes(1);
    expect(replacement.owner.observeListener).not.toHaveBeenCalled();
    ui.unmount();
    expect(original.release).toHaveBeenCalledTimes(1);
    expect(replacement.release).not.toHaveBeenCalled();
  });

  it("rejects controls from the previous paint during reentrant projection cleanup", async () => {
    const f = fixture();
    render(view(f.gateway));
    await f.accepted();
    const retained = button("Serve locally");
    expect(retained).toBeEnabled();
    f.release.mockImplementation(() => {
      // Loss has already closed the action gate, but the old button can still
      // exist until React processes the display removal.
      fireEvent.click(retained);
    });
    f.lose();
    off();
    expect(f.release).toHaveBeenCalledTimes(1);
    expect(f.owner.startServing).not.toHaveBeenCalled();
  });

  it("keeps opaque acquisition failure at the unavailable default", async () => {
    const f = fixture();
    render(view(f.gateway));
    await f.reject();
    off();
    const [, signal] = f.acquire.mock.calls[0];
    expect(signal.aborted).toBe(true);
    expect(f.unwatch).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("fixture private projection failure")).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalled();
  });
});
