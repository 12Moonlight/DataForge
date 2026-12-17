import {
  desktopIpc,
  type LocalServeChatStreamEvent,
  type LocalServeCopyProfileReceipt,
  type LocalServeRevokeProfileReceipt,
  type LocalServeStatusSnapshot,
  type LocalServeToolProbeResult,
} from "./desktopIpc";
import type { Attempt, ChatEvent, ChatLease, Selection } from "./LocalChatShell";
import type { LocalServeOwner } from "./LocalServePanel";

export type LocalServingApi = Pick<
  typeof desktopIpc,
  | "localServeUnload"
  | "localServeChatSend"
  | "localServeChatCancel"
  | "localServeHttpStart"
  | "localServeHttpStop"
  | "localServeCopyProfile"
  | "localServeRevokeProfile"
  | "localServeProbeTools"
  | "localServeQuit"
>;

export type LocalServingSession = Readonly<{
  selection: Selection;
  ownerEpoch: number;
  owner: LocalServeOwner;
  chatLease: ChatLease;
  dispose: () => void;
}>;

function mapStreamEvent(
  raw: LocalServeChatStreamEvent,
  expectedEpoch: number,
  expectedAttempt: number,
  epochToken: object,
  attemptToken: object,
): ChatEvent | null {
  if (!raw || raw.epoch !== expectedEpoch || raw.attempt !== expectedAttempt) return null;
  switch (raw.type) {
    case "bound":
      return {
        type: "bound",
        epoch: epochToken,
        attempt: attemptToken,
        bindingId: raw.bindingId,
        turnId: raw.turnId,
        model: raw.model,
      };
    case "snapshot":
      return {
        type: "snapshot",
        epoch: epochToken,
        attempt: attemptToken,
        bindingId: raw.bindingId,
        turnId: raw.turnId,
        view: raw.view,
        ui_state: raw.ui_state,
      };
    case "owner":
      return {
        type: "owner",
        epoch: epochToken,
        attempt: attemptToken,
        reason: raw.reason,
        workerDone: raw.workerDone === true ? true : (false as never),
        drained: raw.drained === true ? true : (false as never),
      };
    case "revoked":
      return {
        type: "revoked",
        epoch: epochToken,
        attempt: attemptToken,
        bindingId: raw.bindingId,
        turnId: raw.turnId,
      };
  }
}

export function createLocalServingSession(
  selection: Selection,
  status: LocalServeStatusSnapshot,
  api: LocalServingApi = desktopIpc,
): LocalServingSession {
  if (
    !status.loaded ||
    status.ownerEpoch <= 0 ||
    status.snapshotId !== selection.snapshotId ||
    status.model !== selection.model
  ) {
    throw new Error("Local serving status does not match verified selection.");
  }

  const ownerEpochNum = status.ownerEpoch;
  const ownerEpochToken = {};
  let sourceCurrent = true;
  let workerAlive = true;
  let nextAttemptId = 0;

  const sourceLossWatchers = new Set<() => void>();
  type ListenerRecord = {
    listener: NonNullable<LocalServeOwner["observeListener"] extends () => infer R
      ? R extends { kind: "serving"; listener: infer L } ? L : never
      : never>;
    epochNum: number;
    alive: boolean;
    watchers: Set<() => void>;
  };
  let activeListener: ListenerRecord | null = null;

  function retireActiveListener() {
    if (!activeListener) return;
    const target = activeListener;
    activeListener = null;
    if (!target.alive) return;
    target.alive = false;
    for (const notify of [...target.watchers]) {
      try { notify(); } catch { /* ignore watcher failure */ }
    }
    target.watchers.clear();
  }

  function retireOwner() {
    if (!sourceCurrent) return;
    sourceCurrent = false;
    retireActiveListener();
    for (const notify of [...sourceLossWatchers]) {
      try { notify(); } catch { /* ignore watcher failure */ }
    }
    sourceLossWatchers.clear();
  }

  function registerListener(port: number, listenerEpochNum: number): ListenerRecord {
    retireActiveListener();
    const watchers = new Set<() => void>();
    const record: ListenerRecord = {
      epochNum: listenerEpochNum,
      alive: true,
      watchers,
      listener: {
        ...selection,
        ownerEpoch: ownerEpochToken,
        epoch: {},
        port,
        isListening: () => sourceCurrent && record.alive,
        watchLoss: (lost: () => void) => {
          if (!sourceCurrent || !record.alive) return () => {};
          watchers.add(lost);
          return () => { watchers.delete(lost); };
        },
      },
    };
    activeListener = record;
    return record;
  }

  if (status.httpServing && status.httpPort != null && status.listenerEpoch != null) {
    registerListener(status.httpPort, status.listenerEpoch);
  }

  let telemetry = status.runtimeTelemetry;
  const telemetryWatchers = new Set<() => void>();
  const chatLease: ChatLease = {
    get runtimeTelemetry() { return telemetry; },
    watchTelemetry: (refresh) => {
      telemetryWatchers.add(refresh);
      return () => { telemetryWatchers.delete(refresh); };
    },
    ...selection,
    epoch: ownerEpochToken,
    contextTokens: status.contextTokens,
    residentBytes: status.residentBytes,
    vramBytes: status.vramBytes,
    canCancel: true,
    canRetry: true,
    canUnload: true,
    isCurrent: () => sourceCurrent,
    watchLoss: (lost: () => void) => {
      if (!sourceCurrent) return () => {};
      sourceLossWatchers.add(lost);
      return () => { sourceLossWatchers.delete(lost); };
    },
    reserve: (): Attempt | null => {
      if (!sourceCurrent || !workerAlive) return null;
      const attemptId = ++nextAttemptId;
      const attemptToken = {};
      return {
        epoch: ownerEpochToken,
        attempt: attemptToken,
        dispatch: (prompt: string, receive: (event: ChatEvent) => void) => {
          let sawOwner = false;
          void api
            .localServeChatSend(
              { ownerEpoch: ownerEpochNum, snapshotId: selection.snapshotId, prompt, attemptId },
              (raw) => {
                const mapped = mapStreamEvent(raw, ownerEpochNum, attemptId, ownerEpochToken, attemptToken);
                if (!mapped) return;
                if (mapped.type === "owner") sawOwner = true;
                receive(mapped);
              },
            )
            .then((outcome) => {
              if (sourceCurrent && workerAlive && attemptId === nextAttemptId &&
                  outcome?.ownerEpoch === ownerEpochNum && outcome.attempt === attemptId &&
                  outcome.completed && !outcome.cancelled && outcome.runtimeTelemetry !== undefined) {
                telemetry = outcome.runtimeTelemetry;
                telemetryWatchers.forEach((refresh) => refresh());
              }
              if (!sawOwner && !outcome?.cancelled && !outcome?.completed) {
                receive({ type: "loss", epoch: ownerEpochToken, attempt: attemptToken });
              }
            })
            .catch(() => {
              receive({ type: "loss", epoch: ownerEpochToken, attempt: attemptToken });
            });
        },
        cancel: () => {
          const ticket = {};
          const confirmation = api
            .localServeChatCancel(ownerEpochNum, attemptId)
            .then((receipt) => {
              if (
                receipt.ownerEpoch !== ownerEpochNum ||
                receipt.attempt !== attemptId ||
                receipt.cancelApplied !== true ||
                receipt.quiescent !== true ||
                receipt.readerRetired !== true ||
                receipt.drained !== true
              ) {
                throw new Error("Local chat cancellation was not confirmed by owner.");
              }
              return {
                epoch: ownerEpochToken,
                ticket,
                attempt: attemptToken,
                cancelApplied: true as const,
                quiescent: true as const,
                readerRetired: true as const,
                drained: true as const,
              };
            });
          return { ticket, confirmation };
        },
      };
    },
    unload: () => {
      const ticket = {};
      const confirmation = api.localServeUnload().then((receipt) => {
        if (
          receipt.ownerEpoch !== ownerEpochNum ||
          receipt.workerExited !== true ||
          receipt.portClosed !== true ||
          receipt.invalidated !== true
        ) {
          throw new Error("Model unload was not confirmed by owner.");
        }
        retireActiveListener();
        workerAlive = false;
        return {
          epoch: ownerEpochToken,
          ticket,
          workerExited: true as const,
          portClosed: true as const,
          invalidated: true as const,
        };
      });
      return { ticket, confirmation };
    },
  };

  const owner: LocalServeOwner = {
    ...selection,
    epoch: ownerEpochToken,
    isSourceCurrent: () => sourceCurrent,
    watchSourceLoss: (lost: () => void) => {
      if (!sourceCurrent) return () => {};
      sourceLossWatchers.add(lost);
      return () => { sourceLossWatchers.delete(lost); };
    },
    observeListener: () => {
      if (!sourceCurrent) return { kind: "unconfirmed" };
      if (activeListener && activeListener.alive) {
        return { kind: "serving", listener: activeListener.listener };
      }
      return { kind: "idle" };
    },
    startServing: () => {
      if (!sourceCurrent || !workerAlive) return null;
      const ticket = {};
      const confirmation = api.localServeHttpStart(ownerEpochNum).then((snap) => {
        if (!sourceCurrent || snap.ownerEpoch !== ownerEpochNum || snap.listening !== true) {
          throw new Error("HTTP listener startup did not match active owner epoch.");
        }
        const record = registerListener(snap.port, snap.listenerEpoch);
        return {
          ownerEpoch: ownerEpochToken,
          ticket,
          listener: record.listener,
        };
      });
      return { ticket, confirmation };
    },
    stopServing: (listener) => {
      if (!sourceCurrent || !activeListener || activeListener.listener !== listener) return null;
      const ticket = {};
      const targetEpochNum = activeListener.epochNum;
      const confirmation = api
        .localServeHttpStop(ownerEpochNum, targetEpochNum)
        .then((receipt) => {
          if (
            receipt.ownerEpoch !== ownerEpochNum ||
            receipt.listenerClosed !== true ||
            receipt.portReleased !== true
          ) {
            throw new Error("HTTP listener shutdown was not confirmed by owner.");
          }
          retireActiveListener();
          return {
            ownerEpoch: ownerEpochToken,
            ticket,
            listenerEpoch: listener.epoch,
            listenerClosed: true as const,
            portReleased: true as const,
          };
        });
      return { ticket, confirmation };
    },
    quitDesktop: (listener) => {
      if (!sourceCurrent) return null;
      const ticket = {};
      const confirmation = api.localServeQuit().then((receipt) => {
        if (
          receipt.ownerEpoch !== ownerEpochNum ||
          receipt.listenerClosed !== true ||
          receipt.portReleased !== true ||
          receipt.workerExited !== true ||
          receipt.ownerRetired !== true
        ) {
          throw new Error("Desktop worker shutdown was not confirmed by owner.");
        }
        retireActiveListener();
        workerAlive = false;
        return {
          ownerEpoch: ownerEpochToken,
          ticket,
          listenerEpoch: listener ? listener.epoch : null,
          listenerClosed: true as const,
          portReleased: true as const,
          workerExited: true as const,
          ownerRetired: true as const,
        };
      });
      return { ticket, confirmation };
    },
    copyProfile: (): Promise<LocalServeCopyProfileReceipt> => {
      if (!sourceCurrent || !workerAlive) {
        return Promise.reject(new Error("Owner session is no longer active."));
      }
      return api.localServeCopyProfile(ownerEpochNum);
    },
    revokeProfile: (profileId?: string): Promise<LocalServeRevokeProfileReceipt> => {
      return api.localServeRevokeProfile(profileId);
    },
    probeTools: (): Promise<LocalServeToolProbeResult> => {
      if (!sourceCurrent || !workerAlive) {
        return Promise.reject(new Error("Owner session is no longer active."));
      }
      return api.localServeProbeTools(ownerEpochNum);
    },
  };

  return {
    selection,
    ownerEpoch: ownerEpochNum,
    owner,
    chatLease,
    dispose: retireOwner,
  };
}
