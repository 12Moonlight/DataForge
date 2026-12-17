import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocalServeGateway, type NativeServeGateway } from "./LocalServeGateway";
import type { LocalServeOwner } from "./LocalServePanel";

const selection = { model: "df-" + "6".repeat(64), snapshotId: "9".repeat(64) };
const loopbackPort = 48191;
const serving = "Serving locally";
const stopped = "Local serving stopped";
const control = (name: string) => screen.getByRole("button", { name });
const visiblePort = () => screen.queryByText(String(loopbackPort));
const assertStatus = (value: string) => expect(screen.getByRole("status")).toHaveTextContent(value);
const view = (gateway: NativeServeGateway) => (
  <LocalServeGateway gateway={gateway} selection={selection} language="en" />
);

function pending<T>() {
  let resolve!: (result: T) => void;
  const confirmation = new Promise<T>(done => { resolve = done; });
  const ticket = {};
  return { resolve, confirmation, ticket };
}

function projectedDocument(action: "start" | "stop") {
  const documentEpoch = {}, ownerEpoch = {}, listenerEpoch = {};
  const watchListener = vi.fn(() => () => {});
  const listener = {
    ...selection, ownerEpoch, epoch: listenerEpoch, port: loopbackPort,
    isListening: () => true, watchLoss: watchListener,
  };
  const opening = pending<{ ownerEpoch: object; ticket: object; listener: typeof listener }>();
  const closing = pending<{ ownerEpoch: object; ticket: object; listenerEpoch: object;
    listenerClosed: true; portReleased: true }>();
  const startServing = vi.fn<LocalServeOwner["startServing"]>(() => ({
    ticket: opening.ticket, confirmation: opening.confirmation,
  }));
  const stopServing = vi.fn<LocalServeOwner["stopServing"]>(() => ({
    ticket: closing.ticket, confirmation: closing.confirmation,
  }));
  const quitDesktop = vi.fn(() => null);
  const observation: ReturnType<LocalServeOwner["observeListener"]> =
    action === "start" ? { kind: "idle" } : { kind: "serving", listener };
  const owner: LocalServeOwner = {
    ...selection, epoch: ownerEpoch, isSourceCurrent: () => true,
    watchSourceLoss: () => () => {}, observeListener: () => observation,
    startServing, stopServing, quitDesktop,
  };
  const detachProjection = vi.fn();
  const acquire = vi.fn<NativeServeGateway["acquireAdmittedOwner"]>(async () =>
    ({ documentEpoch, owner, detachProjection }));
  const gateway: NativeServeGateway = {
    documentEpoch, isCurrentDocument: () => true, watchDocumentLoss: () => () => {},
    acquireAdmittedOwner: acquire,
  };
  return {
    gateway, listener, acquire, startServing, stopServing, quitDesktop, watchListener, detachProjection,
    settle: () => action === "start"
      ? opening.resolve({ ownerEpoch, ticket: opening.ticket, listener })
      : closing.resolve({
          ownerEpoch, ticket: closing.ticket, listenerEpoch,
          listenerClosed: true, portReleased: true,
        }),
  };
}

afterEach(cleanup);

describe("Local Serve isolates pending host confirmations across native documents", () => {
  // The typed projections are fixtures, not an installed launcher or socket/clipboard authority.
  it.each(["start", "stop"] as const)(
    "does not settle the remounted document's pending %s with a matching old document reply",
    async action => {
      const a = projectedDocument(action), b = projectedDocument(action);
      expect(a.listener.port).toBe(b.listener.port);
      expect(a.listener.ownerEpoch).not.toBe(b.listener.ownerEpoch);
      expect(a.listener.epoch).not.toBe(b.listener.epoch);
      const isStart = action === "start";
      const initial = isStart ? "Not serving" : serving;
      const waiting = isStart ? "Starting local serving…" : "Waiting for listener closure…";
      const name = isStart ? "Serve locally" : "Stop serving";
      const first = render(view(a.gateway));
      await screen.findByText(initial);
      fireEvent.click(control(name));
      assertStatus(waiting);
      first.unmount();
      expect(a.acquire.mock.calls[0][1].aborted).toBe(true);
      expect(a.detachProjection).toHaveBeenCalledTimes(1);

      render(view(b.gateway));
      await screen.findByText(initial);
      if (!isStart) expect(visiblePort()).toBeVisible();
      fireEvent.click(control(name));
      assertStatus(waiting);
      expect(control("Serve locally")).toBeDisabled();
      expect(control("Stop serving")).toBeDisabled();
      expect(visiblePort()).not.toBeInTheDocument();

      // An exact, positive reply for A is still the wrong current document.
      await act(async () => a.settle());
      assertStatus(waiting);
      expect(visiblePort()).not.toBeInTheDocument();
      expect(b.detachProjection).not.toHaveBeenCalled();
      expect(a.watchListener).toHaveBeenCalledTimes(isStart ? 0 : 1);
      expect(b.watchListener).toHaveBeenCalledTimes(isStart ? 0 : 1);

      await act(async () => b.settle());
      assertStatus(isStart ? serving : stopped);
      if (isStart) {
        expect(visiblePort()).toBeVisible();
        expect(control("Stop serving")).toBeEnabled();
        for (const f of [a, b]) {
          expect(f.startServing).toHaveBeenCalledTimes(1);
          expect(f.stopServing).not.toHaveBeenCalled();
        }
      } else {
        expect(visiblePort()).not.toBeInTheDocument();
        expect(control("Serve locally")).toBeEnabled();
        for (const f of [a, b]) {
          expect(f.stopServing).toHaveBeenCalledExactlyOnceWith(f.listener);
          expect(f.startServing).not.toHaveBeenCalled();
        }
      }
      for (const f of [a, b]) expect(f.quitDesktop).not.toHaveBeenCalled();
    },
  );
});
