import { useLayoutEffect, useState, type ReactNode } from "react";
import type { Selection } from "./LocalChatShell";
import { LocalServePanel, type LocalServeOwner } from "./LocalServePanel";

type OwnerProjection = Readonly<{
  documentEpoch: object;
  owner: LocalServeOwner;
  // Release this request's display subscription only. Never close an HTTP
  // listener, shut down the Owner, stop the worker or acknowledge cleanup.
  detachProjection: () => void;
}>;

// Trusted composition only, not an IPC payload or a renderer authorization
// check. The eventual native producer must already have authenticated the exact
// generative Owner, document, and selected file before returning a callable
// projection; each action is still authorized by the host. Neither a diagnostic
// Ready, a bound display mailbox, nor a runner-only HTTP attachment is a producer.
// No producer, command, or global object is registered by this module.
export type NativeServeGateway = Readonly<{
  documentEpoch: object;
  isCurrentDocument: () => boolean;
  watchDocumentLoss: (lost: () => void) => () => void;
  acquireAdmittedOwner: (selection: Selection, view: AbortSignal) => Promise<OwnerProjection | null>;
}>;

type Props = Readonly<{
  gateway?: NativeServeGateway | null;
  selection: Selection;
  language: "en" | "vi";
  chatView?: ReactNode;
  toolbar?: HTMLElement | null;
  modelName?: string;
}>;
type Granted = Selection & {
  gateway: NativeServeGateway;
  documentEpoch: object;
  request: object;
  owner: LocalServeOwner;
};

const object = (x: unknown): x is object => !!x && typeof x === "object" && !Array.isArray(x);
const matches = (a: Selection, b: Selection) => a.model === b.model && a.snapshotId === b.snapshotId;
function requestable(picked: Selection) {
  return typeof picked.model === "string" && picked.model.length === 67 &&
    /^df-(?!0{64}$)[a-f0-9]{64}$/.test(picked.model) &&
    typeof picked.snapshotId === "string" && picked.snapshotId.length === 64 &&
    /^[a-f0-9]{64}$/.test(picked.snapshotId);
}
function usable(gateway: NativeServeGateway | null): gateway is NativeServeGateway {
  return !!gateway && object(gateway.documentEpoch) && typeof gateway.isCurrentDocument === "function" &&
    typeof gateway.watchDocumentLoss === "function" && typeof gateway.acquireAdmittedOwner === "function";
}
function captureOwner(owner: LocalServeOwner, picked: Selection): LocalServeOwner | null {
  if (!owner) return null;
  const { model, snapshotId, epoch, isSourceCurrent, watchSourceLoss, observeListener,
    startServing, stopServing, quitDesktop, copyProfile, revokeProfile, probeTools } = owner;
  if (!object(epoch) || !matches({ model, snapshotId }, picked) ||
      typeof isSourceCurrent !== "function" || typeof watchSourceLoss !== "function" ||
      typeof observeListener !== "function" || typeof startServing !== "function" ||
      typeof stopServing !== "function" || typeof quitDesktop !== "function" ||
      isSourceCurrent.call(owner) !== true) return null;
  // Keep the exact methods inspected before the liveness callback. Reentrant
  // code may change the source's current projection or its mutable properties.
  return {
    model, snapshotId, epoch,
    copyProfile: copyProfile?.bind(owner),
    revokeProfile: revokeProfile?.bind(owner),
    probeTools: probeTools?.bind(owner),
    isSourceCurrent: () => isSourceCurrent.call(owner),
    watchSourceLoss: lost => watchSourceLoss.call(owner, lost),
    observeListener: () => observeListener.call(owner),
    startServing: () => startServing.call(owner),
    stopServing: listener => stopServing.call(owner, listener),
    quitDesktop: listener => quitDesktop.call(owner, listener),
  };
}
function retire(off?: () => void) {
  try { off?.(); } catch { /* Former presentation callbacks never grant state. */ }
}

export function LocalServeGateway({ gateway = null, selection, language, chatView, toolbar, modelName }: Props) {
  const [grant, setGrant] = useState<Granted | null>(null);
  const { model, snapshotId } = selection;
  const documentEpoch = gateway?.documentEpoch;

  useLayoutEffect(() => {
    setGrant(null);
    const picked = Object.freeze({ model, snapshotId });
    if (!usable(gateway) || !object(documentEpoch) || !requestable(picked)) return;
    const source = gateway, epoch = documentEpoch;
    const request = {};
    const abort = new AbortController();
    let ended = false;
    let unwatch: (() => void) | undefined;
    let detach: (() => void) | undefined;

    function close(visible: boolean) {
      if (ended) return;
      ended = true;
      abort.abort();
      retire(unwatch);
      retire(detach);
      if (visible) setGrant(before => before?.request === request ? null : before);
    }
    function current() {
      if (ended) return false;
      try {
        if (source.documentEpoch !== epoch || source.isCurrentDocument() !== true) close(true);
      } catch {
        close(true);
      }
      return !ended;
    }
    function bind(owner: LocalServeOwner): LocalServeOwner {
      function live() {
        if (!current()) return false;
        try { return owner.isSourceCurrent() === true && current(); } catch { close(true); return false; }
      }
      return {
        copyProfile: owner.copyProfile && (() => live() ? owner.copyProfile!() : Promise.reject()),
        revokeProfile: owner.revokeProfile && (id => live() ? owner.revokeProfile!(id) : Promise.reject()),
        probeTools: owner.probeTools && (() => live() ? owner.probeTools!() : Promise.reject()),
        ...picked, epoch: owner.epoch, isSourceCurrent: live,
        watchSourceLoss: lost => owner.watchSourceLoss(lost),
        observeListener: () => live() ? owner.observeListener() : { kind: "unconfirmed" },
        // Once the document is gone, even a callback from the previous paint
        // is inert. The host independently authorizes the exact operation.
        startServing: () => live() ? owner.startServing() : null,
        stopServing: listener => live() ? owner.stopServing(listener) : null,
        quitDesktop: listener => live() ? owner.quitDesktop(listener) : null,
      };
    }
    async function acquire() {
      if (!current()) return;
      try {
        const projection = await source.acquireAdmittedOwner(picked, abort.signal);
        if (!projection) { close(true); return; }
        // Even if the bridge ignores cancellation, release a late view and do
        // not let its owner or listener replace that of the next request.
        const { owner: observed, documentEpoch: observedEpoch, detachProjection } = projection;
        const off = typeof detachProjection === "function" ? () => detachProjection.call(projection) : undefined;
        let accepted = false;
        try {
          const owner = observedEpoch === epoch && off && current() ? captureOwner(observed, picked) : null;
          if (owner && current()) {
            detach = off;
            accepted = true;
            setGrant({ ...picked, documentEpoch: epoch, gateway: source, request, owner: bind(owner) });
          }
        } finally {
          if (!accepted) { close(true); retire(off); }
        }
      } catch {
        close(true);
      }
    }

    try {
      // Enroll loss before requesting; a callback can fire synchronously.
      const off = source.watchDocumentLoss(() => close(true));
      if (typeof off !== "function") { close(true); return; }
      if (ended) { retire(off); return; }
      unwatch = off;
      void acquire();
    } catch {
      close(true);
    }
    return () => close(false);
  }, [gateway, documentEpoch, model, snapshotId]);

  const owner = grant && grant.gateway === gateway && grant.documentEpoch === documentEpoch && matches(grant, selection)
    ? grant.owner : null;
  return <LocalServePanel toolbar={toolbar} modelName={modelName} language={language} selection={selection} owner={owner} chatView={chatView} />;
}
