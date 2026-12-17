import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalChatShell, type Attempt, type ChatEvent, type ChatLease } from "./LocalChatShell";

// Decoded UI notices only: no loader, transport, native approval or real clock.
const pick = { model: "df-" + "d".repeat(64), snapshotId: "c".repeat(64) };
const ids = { bindingId: "a".repeat(32), turnId: "1".repeat(32) };
const text = {
  en: {
    unavailable: "No verified local chat session.", lost: "Session disconnected", ready: "Ready",
    wait: "Waiting for the first text", live: "Receiving", pending: "Waiting for confirmation",
    held: "Reply unconfirmed", answer: "Reply", message: "Message", send: "Send", retry: "Retry",
    cancel: "Cancel", cancelling: "Cancelling…", cancelFailed: "Cancellation unconfirmed",
    unload: "Unload model", unloading: "Unloading…", unloadFailed: "Unload unconfirmed",
  },
  vi: {
    unavailable: "Chưa có phiên chat trên máy được xác minh.", lost: "Đã ngắt phiên", ready: "Sẵn sàng",
    wait: "Đang chờ nội dung đầu tiên", live: "Đang nhận", pending: "Đang chờ xác nhận",
    held: "Chưa xác minh phản hồi", answer: "Câu trả lời", message: "Tin nhắn", send: "Gửi", retry: "Thử lại",
    cancel: "Hủy", cancelling: "Đang hủy…", cancelFailed: "Chưa xác nhận hủy",
    unload: "Dỡ mô hình", unloading: "Đang dỡ…", unloadFailed: "Chưa xác nhận dỡ mô hình",
  },
};

function synthetic() {
  const epoch = {}, attempt = {};
  const identity = { epoch, attempt };
  let deliver: (e: ChatEvent) => void = () => { throw Error("not dispatched"); };
  let loss = () => {};
  const unwatch = vi.fn();
  const dispatch = vi.fn((_prompt: string, sink: (e: ChatEvent) => void) => { deliver = sink; });
  let reject!: (error: Error) => void;
  const fail = vi.fn(() => ({
    ticket: {}, confirmation: new Promise<never>((_, no) => { reject = no; }),
  }));
  const reserve = vi.fn((_last: object | null): Attempt | null => ({
    ...identity, dispatch, cancel: fail,
  }));
  const lease: ChatLease = {
    ...pick, epoch, contextTokens: 512, residentBytes: null, vramBytes: null,
    canRetry: true, canCancel: true, canUnload: true, reserve, unload: fail,
    isCurrent: () => true,
    watchLoss: fn => { loss = fn; return unwatch; },
  };
  const emit = (event: ChatEvent) => act(() => deliver(event));
  const frame = (receipt: number, kind: "delta" | "stop" | "end", last_delta: string): ChatEvent => ({
    ...identity, ...ids, type: "snapshot", view: { receipt, kind, last_delta },
    ui_state: kind === "end" ? "wire_ended" : "receiving",
  });
  return {
    lease, reserve, dispatch, fail, unwatch, identity, emit, frame,
    bind: () => emit({ ...identity, ...ids, type: "bound", model: pick.model }),
    delta: (receipt = 1, part = "Chào") => emit(frame(receipt, "delta", part)),
    lose: () => act(() => loss()),
    denied: async () => { await act(async () => reject(Error("fixture-private-detail"))); },
  };
}

const advance = (milliseconds: number) => act(() => { vi.advanceTimersByTime(milliseconds); });
beforeEach(() => { vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] }); });
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe.each(["en", "vi"] as const)("LocalChatShell recovery · %s", language => {
  const c = text[language];
  const shell = (session: ChatLease | null) =>
    <LocalChatShell language={language} selection={pick} session={session} />;
  const status = (expected: string) => expect(screen.getByRole("status").textContent).toBe(expected);
  const button = (name: string) => screen.getByRole("button", { name });
  const input = () => screen.getByRole("textbox", { name: c.message });
  const reply = () => screen.getByRole("region", { name: c.answer }).textContent;
  const type = (value: string) => fireEvent.change(input(), { target: { value } });
  const send = () => { type("test-input"); fireEvent.click(button(c.send)); };
  function held(expected: string) {
    status(expected);
    expect(input()).toBeDisabled();
    for (const label of [c.send, c.cancel, c.retry, c.unload]) expect(button(label)).toBeDisabled();
  }
  function ready() {
    status(c.ready);
    expect(input()).toHaveValue("");
    expect(input()).toBeEnabled();
    expect(reply()).toBe("");
    expect(button(c.send)).toBeDisabled();
    expect(button(c.retry)).toBeDisabled();
  }
  function start() {
    const f = synthetic();
    const ui = render(shell(f.lease));
    send();
    expect(f.dispatch).toHaveBeenCalledTimes(1);
    return { ...f, ui };
  }

  it("missing or refused load stays inert until the parent provides a fresh lease", () => {
    const bad = synthetic(), fresh = synthetic();
    const ui = render(shell(null));
    status(c.unavailable);
    ui.rerender(shell({ ...bad.lease, isCurrent: () => false }));
    status(c.lost);
    expect(screen.queryByRole("button")).toBeNull();
    ui.rerender(shell(fresh.lease));
    ready();
    expect(bad.reserve).not.toHaveBeenCalled();
    expect(fresh.reserve).not.toHaveBeenCalled();
    send();
    expect(fresh.reserve).toHaveBeenCalledTimes(1);
    expect(fresh.reserve).toHaveBeenCalledWith(null);
  });

  it("failed reservation cannot dispatch or replay the old draft on replacement", () => {
    const rejected = synthetic(), fresh = synthetic();
    rejected.reserve.mockReturnValueOnce(null);
    const ui = render(shell(rejected.lease));
    send();
    held(c.held);
    expect(rejected.dispatch).not.toHaveBeenCalled();
    ui.rerender(shell(fresh.lease));
    ready();
    expect(fresh.reserve).not.toHaveBeenCalled();
    expect(rejected.unwatch).toHaveBeenCalledTimes(1);
  });

  it("keeps a typed, unsent draft when fresh telemetry refreshes the same live lease", () => {
    const f = synthetic();
    const ui = render(shell(f.lease));
    const draft = "Chào, hỏi tiếp";
    type(draft);
    const refresh = { ...f.lease, residentBytes: 2048, contextTokens: 1024 };
    ui.rerender(shell(refresh));
    status(c.ready);
    expect(input()).toHaveValue(draft);
    expect(reply()).toBe("");
    expect(f.reserve).not.toHaveBeenCalled();
    expect(f.dispatch).not.toHaveBeenCalled();

    fireEvent.click(button(c.send));
    expect(f.reserve).toHaveBeenCalledExactlyOnceWith(null);
    expect(f.dispatch).toHaveBeenCalledExactlyOnceWith(draft, expect.any(Function));
  });

  it("drops the draft if the old lease stops being current during the handoff", () => {
    const f = synthetic();
    let oldCurrent = true;
    const original = { ...f.lease, isCurrent: () => oldCurrent };
    const ui = render(shell(original));
    type("previous authorization");
    oldCurrent = false;
    ui.rerender(shell({ ...f.lease }));
    ready();
  });

  it("synchronous source loss during draft capture retires the epoch", () => {
    const f = synthetic(), fresh = synthetic();
    let loss = () => {};
    let withdraw = false;
    const original = { ...f.lease, isCurrent: () => {
      if (withdraw) loss();
      return true;
    }, watchLoss: (lost: () => void) => { loss = lost; return f.unwatch; } };
    const ui = render(shell(original));
    type("before source loss");
    withdraw = true;
    ui.rerender(shell({ ...f.lease }));
    status(c.unavailable);
    ui.rerender(shell(fresh.lease));
    ready();
  });

  it.each(["detached", "fresh epoch", "lost", "changed selection"] as const)(
    "never transfers an unsent draft to or through a %s session", scenario => {
      const f = synthetic(), fresh = synthetic();
      const ui = render(shell(f.lease));
      const draft = "old unsent draft";
      type(draft);
      switch (scenario) {
        case "detached":
          ui.rerender(shell(null));
          status(c.unavailable);
          ui.rerender(shell({ ...f.lease }));
          break;
        case "lost":
          ui.rerender(shell({ ...f.lease, isCurrent: () => false }));
          status(c.lost);
          ui.rerender(shell({ ...f.lease }));
          status(c.unavailable);
          ui.rerender(shell(fresh.lease));
          break;
        case "fresh epoch":
          ui.rerender(shell(fresh.lease));
          break;
        case "changed selection": {
          const replacement = { ...f.lease, snapshotId: "e".repeat(64) };
          ui.rerender(<LocalChatShell language={language} selection={replacement} session={replacement} />);
          status(c.unavailable);
          ui.rerender(shell(fresh.lease));
          break;
        }
      }
      ready();
      expect(f.reserve).not.toHaveBeenCalled();
      expect(fresh.reserve).not.toHaveBeenCalled();
    },
  );

  it("late Bind does not extend the first-text budget from dispatch", () => {
    const f = start();
    advance(3_999);
    f.bind();
    advance(56_000);
    status(c.wait);
    advance(1);
    f.delta();
    held(c.held);
    expect(reply()).toBe("");
    expect(f.fail).not.toHaveBeenCalled();
  });

  it("receipt replay cannot keep a silent stream alive", () => {
    const f = start();
    f.bind(); f.delta();
    advance(29_999);
    f.delta();
    status(c.live);
    advance(1);
    f.delta(2, "late");
    held(c.held);
    expect(reply()).toBe("Chào");
    expect(f.reserve).toHaveBeenCalledTimes(1);
  });

  it("fresh deltas cannot keep a turn alive beyond the total budget", () => {
    const f = start();
    f.bind(); f.delta(1, ".");
    for (let n = 2; n <= 7; n++) {
      advance(29_000);
      f.delta(n, ".");
    }
    advance(5_999);
    status(c.live);
    advance(1);
    held(c.held);
    expect(reply()).toBe(".......");
    expect(f.dispatch).toHaveBeenCalledTimes(1);
  });

  it("END does not restart the confirmation clock or prove worker completion", () => {
    const f = start();
    f.bind(); f.delta();
    f.emit(f.frame(2, "stop", "Chào"));
    advance(4_999);
    f.emit(f.frame(3, "end", "Chào"));
    status(c.pending);
    advance(1);
    held(c.held);
    expect(f.fail).not.toHaveBeenCalled();
  });

  it("loss during confirmation clears the view; old timers and events cannot affect a new turn", () => {
    const a = start(), b = synthetic();
    a.bind(); a.delta();
    a.emit(a.frame(2, "stop", "Chào"));
    a.emit(a.frame(3, "end", "Chào"));
    status(c.pending);
    a.emit({ ...a.identity, type: "loss" });
    status(c.lost);
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(document.body.textContent).not.toContain("Chào");
    a.ui.rerender(shell(b.lease));
    ready(); send(); b.bind(); b.delta(1, "Xin");
    a.lose(); a.delta(4, "old callback");
    b.emit(a.frame(2, "delta", "old delivery on current sink"));
    b.emit({ ...a.identity, ...ids, type: "revoked" });
    advance(5_000);
    status(c.live);
    expect(reply()).toBe("Xin");
    expect(a.unwatch).toHaveBeenCalledTimes(1);
    expect(b.reserve).toHaveBeenCalledTimes(1);
  });

  for (const action of ["cancel", "unload"] as const) {
    it(action + " failure is localized and only a fresh session restores controls", async () => {
      const first = synthetic(), fresh = synthetic();
      const ui = render(shell(first.lease));
      if (action === "cancel") { send(); first.bind(); first.delta(); }
      fireEvent.click(button(c[action]));
      status(action === "cancel" ? c.cancelling : c.unloading);
      await first.denied();
      held(action === "cancel" ? c.cancelFailed : c.unloadFailed);
      expect(document.body.textContent).not.toContain("fixture-private-detail");
      expect(first.fail).toHaveBeenCalledTimes(1);
      ui.rerender(shell(fresh.lease));
      ready();
      expect(fresh.reserve).not.toHaveBeenCalled();
      expect(fresh.fail).not.toHaveBeenCalled();
      send();
      expect(fresh.dispatch).toHaveBeenCalledTimes(1);
    });

    it(action + " loses its lease before rejection: old loss and errors cannot reclaim the view", async () => {
      const first = synthetic(), fresh = synthetic();
      const ui = render(shell(first.lease));
      if (action === "cancel") { send(); first.bind(); }
      fireEvent.click(button(c[action]));
      first.lose();
      status(c.lost);
      expect(screen.queryByRole("button")).toBeNull();
      ui.rerender(shell(fresh.lease));
      type("next draft");
      await first.denied();
      first.lose();
      advance(15_000);
      status(c.ready);
      expect(input()).toHaveValue("next draft");
      expect(button(c.send)).toBeEnabled();
      expect(fresh.reserve).not.toHaveBeenCalled();
      expect(first.fail).toHaveBeenCalledTimes(1);
    });
  }
});
