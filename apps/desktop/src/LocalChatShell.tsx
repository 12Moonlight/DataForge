import { useId, useLayoutEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent } from "react";

import type { LocalServeRuntimeTelemetry } from "./desktopIpc";

// Isolated presentation contract, NOT a native channel. The trusted parent owns admission,
// epoch/attempt identities and deadlines; never reconstruct these objects from JSON or props
// supplied by a web client. Snapshot events are already decoded display data, not raw SSE.
type Kind = "delta" | "stop" | "length" | "end" | "error";
type Frame = Readonly<{
  view: { receipt: number | null; kind: Kind | null; last_delta: string };
  ui_state: "receiving" | "wire_ended" | "wire_cut" | "interrupted" | "unconfirmed";
}>;
type Ids = { bindingId: string; turnId: string };
type Notice = Ids & (
  | { type: "bound"; model: string }
  | ({ type: "snapshot" } & Frame)
  | { type: "revoked" }
);
type Terminal = "stop" | "length";
export type ChatEvent = { epoch: object; attempt: object } & (Notice
  | { type: "owner"; reason: Terminal; workerDone: true; drained: true }
  | { type: "loss" });
type Ticket<T> = { ticket: object; confirmation: Promise<{ epoch: object; ticket: object } & T> };
export type Attempt = Readonly<{
  epoch: object;
  attempt: object;
  dispatch: (prompt: string, receive: (event: ChatEvent) => void) => void;
  cancel?: () => Ticket<{ attempt: object; cancelApplied: true; quiescent: true; readerRetired: true; drained: true }>;
}>;
export type Selection = Readonly<{ snapshotId: string; model: string }>;
export type ChatLease = Selection & Readonly<{
  epoch: object;
  contextTokens: number | null;
  runtimeTelemetry?: LocalServeRuntimeTelemetry | null;
  watchTelemetry?: (refresh: () => void) => () => void;
  residentBytes: number | null;
  vramBytes: number | null;
  canCancel: boolean;
  canRetry: boolean;
  canUnload: boolean;
  isCurrent: () => boolean;
  watchLoss: (lost: () => void) => () => void;
  // Each synchronous reservation must reverify the selection and yield a fresh, exclusive turn.
  reserve?: (previous: object | null) => Attempt | null;
  unload?: () => Ticket<{ workerExited: true; portClosed: true; invalidated: true }>;
}>;

const en = {
  title: "Local chat", unavailable: "No verified local chat session.", ready: "Ready",
  waiting: "Waiting for the first text", streaming: "Receiving", confirming: "Waiting for confirmation",
  done: "Reply complete", cut: "Token limit reached. The answer is incomplete.",
  unknown: "Reply unconfirmed", interrupted: "Stream interrupted", lost: "Session disconnected",
  stopping: "Cancelling…", cancelled: "Cancelled", cancelUnknown: "Cancellation unconfirmed",
  unloading: "Unloading…", unloaded: "Model unloaded", unloadUnknown: "Unload unconfirmed",
  prompt: "Message", answer: "Reply", send: "Send", retry: "Retry", cancel: "Cancel", unload: "Unload model",
  memory: "Measured RAM", video: "Measured VRAM", context: "Current context limit (tokens)", missing: "Unknown",
  fallback: "Runtime fallback detected", peak: "peak", free: "free",
  note: "Actions require a verified session and support for this turn.",
};
const vi: Record<keyof typeof en, string> = {
  title: "Chat trên máy", unavailable: "Chưa có phiên chat trên máy được xác minh.", ready: "Sẵn sàng",
  waiting: "Đang chờ nội dung đầu tiên", streaming: "Đang nhận", confirming: "Đang chờ xác nhận",
  done: "Đã trả lời", cut: "Đã chạm giới hạn, câu trả lời chưa đầy đủ.",
  unknown: "Chưa xác minh phản hồi", interrupted: "Luồng bị gián đoạn", lost: "Đã ngắt phiên",
  stopping: "Đang hủy…", cancelled: "Đã hủy", cancelUnknown: "Chưa xác nhận hủy",
  unloading: "Đang dỡ…", unloaded: "Đã dỡ mô hình", unloadUnknown: "Chưa xác nhận dỡ mô hình",
  prompt: "Tin nhắn", answer: "Câu trả lời", send: "Gửi", retry: "Thử lại", cancel: "Hủy", unload: "Dỡ mô hình",
  memory: "RAM đã đo", video: "VRAM đã đo", context: "Giới hạn ngữ cảnh hiện tại (token)", missing: "Chưa rõ",
  fallback: "Phát hiện cấu hình chạy thay thế", peak: "cao nhất", free: "còn trống",
  note: "Các thao tác cần phiên đã xác minh và phải được hỗ trợ cho lượt này.",
};
type Phase = "ready" | "waiting" | "streaming" | "confirming" | "done" | "cut" |
  "unknown" | "interrupted" | "lost" | "stopping" | "cancelled" | "cancelUnknown" |
  "unloading" | "unloaded" | "unloadUnknown";
type Display = { lease: ChatLease; phase: Phase; input: string; answer: string; cancel: boolean };
const id = (v: unknown) => typeof v === "string" && /^[a-f0-9]{32}$/.test(v);
const identity = (v: unknown): v is object => v !== null && typeof v === "object";
const nonblank = (s: string) => /[^\p{White_Space}\u001c-\u001f]/u.test(s);
function bytes(text: string, max: number) {
  if (!text || text.length > max || /[\0\uD800-\uDFFF]/u.test(text)) return -1;
  const n = new TextEncoder().encode(text).length;
  return n <= max ? n : -1;
}
function live(s: ChatLease) {
  try { return s.isCurrent() === true; } catch { return false; }
}
function selected(s: ChatLease | null, picked: Selection): s is ChatLease {
  return !!s && identity(s.epoch) && typeof s.watchLoss === "function" &&
    typeof s.model === "string" && typeof s.snapshotId === "string" &&
    /^df-(?!0{64}$)[a-f0-9]{64}$/.test(s.model) && /^[a-f0-9]{64}$/.test(s.snapshotId) &&
    s.model === picked.model && s.snapshotId === picked.snapshotId;
}
const settled = (p: Phase | "unavailable") => p === "done" || p === "cut" || p === "cancelled";
const receiving = (p: Phase) => p === "waiting" || p === "streaming" || p === "confirming";

// Presentation only. Both reasons must already belong to this turn; neither
// a display End nor an independent owner drain can settle a reply on its own.
function replyPhase(ended: Terminal | null, drained: Terminal | null) {
  if (!ended || !drained) return "confirming";
  if (ended !== drained) return "unknown";
  return ended === "length" ? "cut" : "done";
}

type TurnHistory = Selection & { used: WeakSet<object>; startedTickets: WeakSet<object> };

// Separate display terminal and owner drain. A timer can only remove permission or hold, never grant it.
function controller(s: ChatLease, history: TurnHistory, draft: string, publish: (display: Display) => void) {
  const { used, startedTickets } = history;
  let d: Display = { lease: s, phase: "ready", input: draft, answer: "", cancel: false };
  let disposed = false;
  let turn: Attempt | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let due = 0;
  let unwatch = () => {};
  const report = (phase: Phase) => {
    if (disposed) return;
    if (!receiving(phase) && phase !== "stopping" && phase !== "unloading") clearTimeout(timer);
    d = { ...d, phase };
    publish({ ...d });
  };
  const lost = () => {
    if (disposed || d.phase === "unloaded") return;
    d.input = d.answer = "";
    turn = null;
    report("lost");
  };
  function arm(at: number, failure: Phase) {
    clearTimeout(timer);
    due = at;
    timer = setTimeout(() => report(failure), Math.max(0, Math.ceil(at - performance.now())));
  }
  const closed = () => disposed || d.phase === "lost" || d.phase === "unloaded";
  const current = () => {
    if (closed()) return false;
    if (live(s)) return !closed(); // A synchronous loss during validation wins.
    lost();
    return false;
  };
  function listen() {
    if (!current()) return;
    try {
      unwatch = s.watchLoss(lost);
      if (typeof unwatch !== "function" || !current()) return lost();
      report("ready");
    } catch { lost(); }
  }
  function start(retry: boolean) {
    if (!current() || !s.reserve || !nonblank(d.input) || bytes(d.input, 65536) < 0) return;
    if (retry ? !(settled(d.phase) && s.canRetry === true && turn) : d.phase !== "ready") return;
    const previous = turn?.attempt ?? null;
    d = { ...d, cancel: false };
    report("waiting");
    let a: Attempt | null;
    try { a = s.reserve(previous); } catch { a = null; }
    if (!current()) return;
    if (!a || a.epoch !== s.epoch || !identity(a.attempt) || used.has(a.attempt)) return report("unknown");
    used.add(a.attempt);
    turn = a;
    let bound: Ids | null = null;
    let receipt = 0, length = 0;
    let last: Kind | null = null, text = "";
    let ended: Terminal | null = null, drained: Terminal | null = null;
    const began = performance.now();
    const budget = (ms: number) => arm(Math.min(began + 180000, performance.now() + ms), "unknown");
    d = { ...d, answer: "", cancel: s.canCancel === true && typeof a.cancel === "function" };
    report("waiting");
    budget(4000);
    function confirm() {
      const phase = replyPhase(ended, drained);
      if (phase === "confirming") arm(Math.min(due, performance.now() + 5000), "unknown");
      report(phase);
    }
    function receive(e: ChatEvent) {
      if (disposed || turn !== a || !a || !e || e.epoch !== s.epoch || e.attempt !== a.attempt) return;
      if (e.type === "loss") return lost();
      if (e.type === "revoked") {
        if (!bound || (bound.bindingId === e.bindingId && bound.turnId === e.turnId)) lost();
        else if (receiving(d.phase)) report("unknown");
        return;
      }
      if (!receiving(d.phase) || !current()) return;
      if (performance.now() >= due) return report("unknown");
      if (e.type === "owner") {
        if (drained || e.workerDone !== true || e.drained !== true ||
            (e.reason !== "stop" && e.reason !== "length")) return report("unknown");
        drained = e.reason;
        return confirm();
      }
      if (e.type === "bound") {
        if (bound || e.model !== s.model || !id(e.bindingId) || !id(e.turnId)) return report("unknown");
        bound = { bindingId: e.bindingId, turnId: e.turnId };
        if (!drained) arm(began + 60000, "unknown");
        return;
      }
      if (e.type !== "snapshot" || !bound || !e.view || e.bindingId !== bound.bindingId ||
          e.turnId !== bound.turnId) return report("unknown");
      const { receipt: n, kind, last_delta: part } = e.view;
      const phase = e.ui_state;
      if (typeof part !== "string") return report("unknown");
      if (n === (receipt || null) && kind === last && text === part) {
        if (phase === "interrupted") return report("interrupted");
        if (phase === (ended ? ended === "stop" ? "wire_ended" : "wire_cut" : "receiving")) return;
        return report("unknown");
      }
      if (ended || n !== receipt + 1 || receipt >= 4098 || (kind !== "delta" && part !== text))
        return report("unknown");
      if (phase === "interrupted") return report("interrupted");
      if (kind === "end") {
        if (!nonblank(d.answer) || !((last === "stop" && phase === "wire_ended") ||
            (last === "length" && phase === "wire_cut"))) return report("unknown");
        ended = last;
      } else if (phase !== "receiving" || last === "stop" || last === "length") {
        return report("unknown");
      } else if (kind === "delta") {
        const size = bytes(part, 65536);
        if (size < 0 || n > 4096 || length + size > 262144) return report("unknown");
        length += size;
        d.answer += part;
        if (!drained) budget(30000);
        report(drained ? "confirming" : "streaming");
      } else if (kind === "stop" || kind === "length") {
        if (!drained) budget(5000);
        report("confirming");
      } else return report("unknown");
      receipt = n;
      last = kind;
      text = part;
      if (ended) confirm();
    }
    try { a.dispatch(d.input, receive); } catch { if (turn === a && receiving(d.phase)) report("unknown"); }
  }

  async function cancel() {
    const a = turn;
    if (!current() || !a?.cancel || !d.cancel || !["waiting", "streaming"].includes(d.phase)) return;
    if (performance.now() >= due) return report("unknown");
    report("stopping");
    arm(performance.now() + 5000, "cancelUnknown");
    try {
      const job = a.cancel();
      const ticket = job.ticket;
      const fresh = identity(ticket) && !startedTickets.has(ticket);
      if (fresh) startedTickets.add(ticket);
      const result = await job.confirmation;
      if (!current() || a !== turn || d.phase !== "stopping") return;
      if (performance.now() < due && fresh && result.ticket === ticket &&
          result.epoch === s.epoch && result.attempt === a.attempt && result.cancelApplied === true &&
          result.quiescent === true && result.readerRetired === true && result.drained === true)
        return report("cancelled");
    } catch { /* Never use local loss or a rejected promise as an acknowledgement. */ }
    if (current() && turn === a && d.phase === "stopping") report("cancelUnknown");
  }
  const unloading = () => !disposed && d.phase === "unloading";
  async function unload() {
    if (!current() || s.canUnload !== true || !s.unload || !(d.phase === "ready" || settled(d.phase))) return;
    turn = null;
    report("unloading");
    arm(performance.now() + 15000, "unloadUnknown");
    try {
      const job = s.unload();
      const ticket = job.ticket;
      const fresh = identity(ticket) && !startedTickets.has(ticket);
      if (fresh) startedTickets.add(ticket);
      const result = await job.confirmation;
      if (!unloading()) return;
      if (performance.now() < due && fresh && result.ticket === ticket &&
          result.epoch === s.epoch && result.workerExited === true && result.portClosed === true &&
          result.invalidated === true) {
        d.input = d.answer = "";
        return report("unloaded");
      }
    } catch { /* An unknown exit is not a successful unload. */ }
    if (unloading()) report("unloadUnknown");
  }
  return {
    listen, start, cancel, unload,
    unsentDraft: () => !disposed && d.input && d.phase === "ready" && live(s) && d.phase === "ready" ? d.input : "",
    edit: (value: string) => {
      if (current() && d.phase === "ready") {
        d.input = value;
        report("ready");
      }
    },
    dispose: () => {
      disposed = true;
      turn = null;
      clearTimeout(timer);
      try { unwatch(); } catch { /* Local disposal cannot attest native cleanup. */ }
    },
  };
}

const noSubscription = () => () => {};

function RuntimeStrip({ lease, copy }: { lease: ChatLease; copy: typeof en }) {
  const t = useSyncExternalStore(lease.watchTelemetry ?? noSubscription, () => lease.runtimeTelemetry);
  const label = (value?: string) => value && value !== "unknown" ? value : copy.missing;
  const metric = (value: number | null | undefined, unit: string) =>
    typeof value === "number" && Number.isFinite(value) && value >= 0 ? `${+value.toFixed(2)} ${unit}` : copy.missing;
  const changes = [
    t?.backendFallbackDetected && `Backend ${label(t.backendRequested)} → ${label(t.backendActual)}`,
    t?.kvCacheFallbackDetected && `KV Cache ${label(t.kvCacheDtypeRequested)} → ${label(t.kvCacheDtypeActual)}`,
  ].filter(Boolean);
  return <>
    <dl>
      <dt>Backend / KV Cache</dt><dd>{label(t?.backendActual)} / {label(t?.kvCacheDtypeActual)}</dd>
      <dt>TTFT / Decode</dt><dd>{metric(t?.ttftMs, "ms")} / {metric(t?.decodeTokPerS, "tok/s")}</dd>
      <dt>VRAM ({copy.peak} / {copy.free})</dt>
      <dd>{metric(t?.memoryStatus === "measured" ? t.peakVramMb : null, "MB")} / {metric(t?.memoryStatus === "measured" ? t.freeVramMb : null, "MB")}</dd>
    </dl>
    {changes.length > 0 && <p role="alert" className="wvi-notice">
      <strong>{copy.fallback}</strong> · {changes.join(" · ")}{t?.fallbackReason && ` · ${t.fallbackReason}`}
    </p>}
  </>;
}

type Props = { language: "en" | "vi"; selection: Selection; session: ChatLease | null; previewLabel?: string };
export function LocalChatShell({ language, selection, session, previewLabel }: Props) {
  const copy = language === "vi" ? vi : en;
  const explanation = useId();
  const [display, update] = useState<Display | null>(null);
  const ref = useRef<ReturnType<typeof controller> | null>(null);
  // A props refresh is not a new session. Remember blocked epochs for this
  // mounted shell only; the parent still owns admission across remounts.
  const retiredEpochs = useRef(new WeakSet<object>());
  const histories = useRef(new WeakMap<object, TurnHistory>());
  // One adjacent controller replacement only. Never retain a draft through a
  // missing view, a different file/epoch, or an already-submitted operation.
  const draftHandoff = useRef<{ history: TurnHistory; input: string } | null>(null);
  const lease = selected(session, selection) ? session : null;
  useLayoutEffect(() => {
    const pendingDraft = draftHandoff.current;
    draftHandoff.current = null;
    if (!lease || retiredEpochs.current.has(lease.epoch)) { update(null); return; }
    const epoch = lease.epoch;
    let unresolvedAction = false;
    // A settled controller can detach, but its attempt and ticket identities
    // remain consumed for this epoch even when telemetry replaces the lease.
    let history = histories.current.get(epoch);
    if (!history) {
      history = {
        model: lease.model, snapshotId: lease.snapshotId,
        used: new WeakSet<object>(), startedTickets: new WeakSet<object>(),
      };
      histories.current.set(epoch, history);
    } else if (history.model !== lease.model || history.snapshotId !== lease.snapshotId) {
      // Even mutually consistent props cannot move this epoch to a new file.
      retiredEpochs.current.add(epoch);
      update(null);
      return;
    }
    const scopeHistory = history;
    const initialDraft = pendingDraft && pendingDraft.history === scopeHistory ? pendingDraft.input : "";
    const scope = controller(lease, scopeHistory, initialDraft, next => {
      if (next.phase === "lost" || next.phase === "unloaded") retiredEpochs.current.add(epoch);
      // A replacement controller can start idle only if the last one was
      // idle or settled. A partial reply, timer or missing witness is not idle.
      unresolvedAction = next.phase !== "ready" && !settled(next.phase);
      update(next);
    });
    ref.current = scope;
    scope.listen();
    return () => {
      ref.current = null;
      // Confirmation belongs to this controller. On detach, neither telemetry
      // nor its late result can reauthorize controls for an unresolved action.
      if (unresolvedAction) retiredEpochs.current.add(epoch);
      else {
        const input = scope.unsentDraft();
        if (input && !retiredEpochs.current.has(epoch)) draftHandoff.current = { history: scopeHistory, input };
      }
      scope.dispose();
    };
  }, [lease, lease?.epoch, lease?.model, lease?.snapshotId]);
  // Only the verified readiness row opts into an inert preview. No fake session,
  // example transcript, event listener or action is installed by opening it.
  const preview = session === null && !!previewLabel;
  const state = lease && display?.lease === lease ? display : null;
  if (!state && !preview) return <p role="status">{copy.unavailable}</p>;
  const phase = state?.phase ?? "unavailable";
  const answer = state?.answer ?? "";
  const input = state?.input ?? "";
  if (phase === "lost" || phase === "unloaded") return <p role="status">{copy[phase]}</p>;
  const memory = (n: number | null) => n !== null && Number.isSafeInteger(n) && n >= 0
    ? n.toLocaleString(language === "vi" ? "vi-VN" : "en-US") + " B" : copy.missing;
  const limit = lease?.contextTokens ?? null;
  const canWrite = phase === "ready" && typeof lease?.reserve === "function";
  const holdKeys = (e: KeyboardEvent) => {
    if ((e.repeat || e.nativeEvent.isComposing) && (e.key === "Enter" || e.key === " ")) e.preventDefault();
  };
  return (
    <section aria-label={preview ? previewLabel : copy.title} className="hf-stack" style={{ overflowWrap: "anywhere" }}>
      <h3>{copy.title}</h3>
      <code>{selection.model}</code>
      <dl>
        <dt>{copy.context}</dt><dd>{limit !== null && Number.isSafeInteger(limit) && limit > 0 ? limit : copy.missing}</dd>
        <dt>{copy.memory}</dt><dd>{memory(lease?.residentBytes ?? null)}</dd>
        <dt>{copy.video}</dt><dd>{memory(lease?.vramBytes ?? null)}</dd>
      </dl>
      {state && <RuntimeStrip lease={state.lease} copy={copy} />}
      <label>{copy.prompt}
        <textarea value={input} disabled={!canWrite} aria-describedby={explanation} maxLength={65536}
          onChange={preview ? undefined : (e) => ref.current?.edit(e.currentTarget.value)} />
      </label>
      <p id={explanation} role={preview ? undefined : "status"}>{copy[phase]}</p>
      <div role="region" aria-label={copy.answer} style={{ whiteSpace: "pre-wrap" }}>{answer}</div>
      <div className="d5-actions" onKeyDown={preview ? undefined : holdKeys}>
        <button type="button" aria-describedby={explanation} disabled={!canWrite || !nonblank(input) || bytes(input, 65536) < 0}
          onClick={preview ? undefined : () => ref.current?.start(false)}>{copy.send}</button>
        <button type="button" aria-describedby={explanation} disabled={!state?.cancel || (phase !== "waiting" && phase !== "streaming")}
          onClick={preview ? undefined : () => void ref.current?.cancel()}>{copy.cancel}</button>
        <button type="button" aria-describedby={explanation} disabled={!settled(phase) || lease?.canRetry !== true || !lease.reserve}
          onClick={preview ? undefined : () => ref.current?.start(true)}>{copy.retry}</button>
        <button type="button" aria-describedby={explanation} disabled={!(phase === "ready" || settled(phase)) || lease?.canUnload !== true || !lease.unload}
          onClick={preview ? undefined : () => void ref.current?.unload()}>{copy.unload}</button>
      </div>
      {!preview && <small>{copy.note}</small>}
    </section>
  );
}
