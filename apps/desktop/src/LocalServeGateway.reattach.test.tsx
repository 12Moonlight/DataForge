import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocalServeGateway, type NativeServeGateway } from "./LocalServeGateway";
import type { LocalServeOwner } from "./LocalServePanel";

// Composition fixture only: an already-authorized Owner is projected locally.
// No installed issuer, native device, worker, or socket is supplied here.
const selected = { model: "df-" + "d".repeat(64), snapshotId: "5".repeat(64) };
const modelPort = 49152;
const serving = "Serving locally";
const stopped = "Local serving stopped";
const status = (s: string) => expect(screen.getByRole("status")).toHaveTextContent(s);
const control = (name: string) => screen.getByRole("button", { name });
const port = () => screen.queryByText(String(modelPort));
const show = (gateway: NativeServeGateway) =>
  <LocalServeGateway gateway={gateway} selection={selected} language="en" chatView={<p>Chat here fixture</p>} />;

function attachedFixture() {
  const documentEpoch = {}, ownerEpoch = {}, listenerEpoch = {};
  const cleanupViews: ReturnType<typeof vi.fn>[] = [];
  const observerLoss: (() => void)[] = [];
  const retiredWatch = vi.fn();
  const listener = {
    ...selected, ownerEpoch, epoch: listenerEpoch, port: modelPort,
    isListening: vi.fn(() => true),
    watchLoss: vi.fn((lose: () => void) => { observerLoss.push(lose); return retiredWatch; }),
  };
  const ticket = {};
  let complete!: (proof: { ownerEpoch: object; ticket: object; listenerEpoch: object;
    listenerClosed: true; portReleased: true }) => void;
  const confirmation = new Promise<Parameters<typeof complete>[0]>(r => { complete = r; });
  const observeListener = vi.fn(() => ({ kind: "serving" as const, listener }));
  const startServing = vi.fn(() => null);
  const stopServing = vi.fn<LocalServeOwner["stopServing"]>(() => ({ ticket, confirmation }));
  const quitDesktop = vi.fn(() => null);
  const owner: LocalServeOwner = {
    ...selected, epoch: ownerEpoch, isSourceCurrent: () => true, watchSourceLoss: () => () => {},
    observeListener, startServing, stopServing, quitDesktop,
  };
  const acquire = vi.fn<NativeServeGateway["acquireAdmittedOwner"]>(async () => {
    const detachProjection = vi.fn();
    cleanupViews.push(detachProjection);
    return { documentEpoch, owner, detachProjection };
  });
  const gateway: NativeServeGateway = {
    documentEpoch, isCurrentDocument: () => true, watchDocumentLoss: () => () => {},
    acquireAdmittedOwner: acquire,
  };
  return { gateway, listener, acquire, cleanupViews, observerLoss, retiredWatch, observeListener,
    startServing, stopServing, quitDesktop,
    reportClosed: () => complete({ ownerEpoch, ticket, listenerEpoch, listenerClosed: true, portReleased: true }),
  };
}

afterEach(cleanup);

describe("Local Serve observes current listener across view reattachment", () => {
  it("reuses the verified listener on the same document; only explicit Stop requests its closure", async () => {
    const f = attachedFixture();
    const first = render(show(f.gateway));
    await screen.findByText(serving);
    status(serving);
    expect(port()).toBeVisible();
    expect(f.observeListener).toHaveBeenCalledTimes(1);
    expect(control("Serve locally")).toBeDisabled();
    fireEvent.click(control("Chat here"));
    expect(screen.getByText("Chat here fixture")).toBeVisible();
    fireEvent.click(control("Close chat"));
    expect(screen.queryByText("Chat here fixture")).not.toBeInTheDocument();
    status(serving);
    expect(f.cleanupViews[0]).not.toHaveBeenCalled();

    first.unmount();
    expect(f.cleanupViews[0]).toHaveBeenCalledTimes(1);
    expect(f.acquire.mock.calls[0][1].aborted).toBe(true);
    expect(f.retiredWatch).toHaveBeenCalledTimes(1);
    expect(f.startServing).not.toHaveBeenCalled();
    expect(f.stopServing).not.toHaveBeenCalled();
    expect(f.quitDesktop).not.toHaveBeenCalled();

    render(show(f.gateway)); // Same trusted document, Owner and existing listener.
    await screen.findByText(serving);
    expect(port()).toBeVisible();
    expect(f.observeListener).toHaveBeenCalledTimes(2);
    expect(f.cleanupViews[1]).not.toHaveBeenCalled();
    expect(f.startServing).not.toHaveBeenCalled();
    act(f.observerLoss[0]); // Queued callback from the disposed first view.
    status(serving);
    expect(port()).toBeVisible();

    fireEvent.click(control("Stop serving"));
    expect(f.stopServing).toHaveBeenCalledExactlyOnceWith(f.listener);
    status("Waiting for listener closure…");
    expect(port()).not.toBeInTheDocument();
    f.listener.isListening.mockReturnValue(false);
    act(f.observerLoss[1]);
    status("Waiting for listener closure…");
    expect(screen.queryByText(stopped)).not.toBeInTheDocument();
    await act(async () => f.reportClosed());
    status(stopped);
    expect(f.startServing).not.toHaveBeenCalled();
    expect(f.quitDesktop).not.toHaveBeenCalled();
    expect(f.cleanupViews[1]).not.toHaveBeenCalled();
  });

  it("does not show a live Owner's unverified existing listener or claim a Stop", async () => {
    const f = attachedFixture();
    f.listener.isListening.mockReturnValue(false);
    render(show(f.gateway));
    await screen.findByText("Local serving state unconfirmed");
    expect(port()).not.toBeInTheDocument();
    expect(control("Chat here")).toBeDisabled();
    expect(control("Serve locally")).toBeDisabled();
    expect(control("Stop serving")).toBeDisabled();
    expect(control("Quit Desktop")).toBeDisabled();
    expect(f.startServing).not.toHaveBeenCalled();
    expect(f.stopServing).not.toHaveBeenCalled();
    expect(f.quitDesktop).not.toHaveBeenCalled();
  });
});
