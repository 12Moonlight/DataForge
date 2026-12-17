import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalChatShell, type Attempt, type ChatEvent, type ChatLease } from "./LocalChatShell";

const pick = { model: "df-" + "d".repeat(64), snapshotId: "c".repeat(64) };
const ids = { bindingId: "a".repeat(32), turnId: "1".repeat(32) };
const bound = { type: "bound", ...ids, model: pick.model } as const;
const revoked = { type: "revoked", ...ids } as const;
type Packet = ChatEvent extends infer T ? T extends object ? Omit<T, "attempt" | "epoch"> : never : never;
type Image = Extract<Packet, { type: "snapshot" }>;
function frame(receipt: number | null, kind: Image["view"]["kind"], last_delta = "Chào",
    ui_state: Image["ui_state"] = "receiving"): Image {
  return { type: "snapshot", ...ids, ui_state, view: { receipt, kind, last_delta } };
}
const d1 = frame(1, "delta");
const proof = (reason: "stop" | "length"): Packet => ({ type: "owner", workerDone: true, drained: true, reason });
const end = (receipt = 3, text = "Chào") => frame(receipt, "end", text, "wire_ended");

function deferred() {
  let finish!: (value: unknown) => void;
  const promise = new Promise<unknown>(resolve => { finish = resolve; });
  return { finish, promise };
}
function fixture() {
  const epoch = {};
  let lost = () => {};
  const cancelDone = deferred(), unloadDone = deferred();
  const cancelId = {}, unloadId = {};
  const valid = vi.fn(() => true);
  const cancel = vi.fn(() => ({ ticket: cancelId, confirmation: cancelDone.promise }));
  const unload = vi.fn(() => ({ ticket: unloadId, confirmation: unloadDone.promise }));
  const send = vi.fn();
  const turns: { attempt: object; emit: (...packets: Packet[]) => void }[] = [];
  const next = vi.fn(() => ({}));
  const reserve = vi.fn((_previous: object | null): Attempt => {
    const attempt = next();
    return { epoch, attempt, cancel: cancel as Attempt["cancel"],
      dispatch(input, push) {
        send(input);
        turns.push({ attempt, emit: (...packets) => act(() => {
          for (const packet of packets) push({ epoch, attempt, ...packet } as ChatEvent);
        }) });
      } };
  });
  const session: ChatLease = {
    ...pick, epoch, contextTokens: 2048, residentBytes: 123456, vramBytes: null,
    canCancel: true, canRetry: true, canUnload: true, isCurrent: valid,
    watchLoss: f => { lost = f; return () => { lost = () => {}; }; },
    reserve, unload: unload as ChatLease["unload"],
  };
  return { session, turns, cancel, unload, send, reserve, next, valid,
    lose: () => act(() => lost()),
    cancelProof: (diff: object = {}) => act(async () => cancelDone.finish({
      epoch, ticket: cancelId, attempt: turns[0].attempt, cancelApplied: true, quiescent: true,
      readerRetired: true, drained: true, ...diff,
    })),
    unloadProof: (diff: object = {}) => act(async () => unloadDone.finish({
      epoch, ticket: unloadId, workerExited: true, portClosed: true, invalidated: true, ...diff,
    })),
  };
}
const shell = (session: ChatLease | null, language: "vi" | "en" = "vi") =>
  <LocalChatShell session={session} selection={pick} language={language} />;
const button = (name: string) => screen.getByRole("button", { name });
const click = (name: string) => fireEvent.click(button(name));
const answer = () => screen.getByRole("region", { name: "Câu trả lời" }).textContent;
const status = () => screen.getByRole("status").textContent;
function send() {
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Xin chào!" } });
  click("Gửi");
}
function started() {
  const f = fixture();
  const ui = render(shell(f.session));
  send();
  return { ...f, ui, emit: f.turns[0].emit };
}
beforeEach(() => { vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] }); });
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe("No host by default; synthetic UI only", () => {
  it("denies missing, changed, no-longer-current and throwing leases", () => {
    const f = fixture();
    const ui = render(shell(null));
    expect(status()).toMatch(/Chưa có phiên/);
    for (const s of [{ ...f.session, model: "df-" + "a".repeat(64) },
                     { ...f.session, snapshotId: "b".repeat(64) },
                     { ...f.session, isCurrent: () => false },
                     { ...f.session, isCurrent: () => { throw Error("private"); } }]) {
      ui.rerender(shell(s));
      expect(screen.queryByRole("button")).toBeNull();
      expect(document.body.textContent).not.toContain("private");
    }
    expect(f.reserve).not.toHaveBeenCalled();
  });
  it("shows unknown runtime measurements without inferring fallback", () => {
    render(shell(fixture().session, "en"));
    for (const label of ["Backend / KV Cache", "TTFT / Decode", "VRAM (peak / free)"]) {
      expect(screen.getByText(label).nextElementSibling).toHaveTextContent("Unknown / Unknown");
    }
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows measured rates and explains a silent KV fallback", () => {
    render(shell({ ...fixture().session, runtimeTelemetry: {
      backendRequested: "metal", backendActual: "metal", kvCacheDtypeRequested: "q8_0", kvCacheDtypeActual: "f16",
      gpuLayersRequested: null, gpuLayersActual: null, contextRequested: 2048, contextActual: null,
      chatTemplateSource: "unknown", ttftMs: 112, prefillTokPerS: null, decodeTokPerS: 9.75,
      peakRssMb: null, peakVramMb: 155, freeVramMb: 420, memoryStatus: "measured",
      backendFallbackDetected: false, kvCacheFallbackDetected: true, fallbackReason: "Unsupported cache type",
    } }, "en"));
    expect(screen.getByText("metal / f16")).toBeVisible();
    expect(screen.getByText("112 ms / 9.75 tok/s")).toBeVisible();
    expect(screen.getByText("155 MB / 420 MB")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("KV Cache q8_0 → f16 · Unsupported cache type");
  });

  it("does not infer sizes from a profile, fit or file and supports locale change", () => {
    const f = fixture();
    const ui = render(shell(f.session));
    expect(screen.getByText(pick.model)).toBeVisible();
    expect(screen.getByText("2048")).toBeVisible();
    expect(screen.getByText("123.456 B")).toBeVisible();
    expect(screen.getByText("Chưa rõ")).toBeVisible();
    expect(document.body.textContent).not.toMatch(/4096|512|4[.,]096/);
    ui.rerender(shell({ ...f.session, contextTokens: null, residentBytes: null, vramBytes: 0 }, "en"));
    expect(screen.getAllByText("Unknown")).toHaveLength(2);
    expect(screen.getByText("0 B")).toBeVisible();
    expect(status()).toBe("Ready");
    expect(f.reserve).not.toHaveBeenCalled();
  });
  it("disables unsupported actions; never sends a blank, NUL, lone surrogate or oversized input", () => {
    const f = fixture();
    render(shell({ ...f.session, canUnload: false, canCancel: false, canRetry: false }));
    for (const value of ["   ", "\u0085", "\0", "\uD800", "ơ".repeat(32769)]) {
      fireEvent.change(screen.getByRole("textbox"), { target: { value } });
      expect(button("Gửi")).toBeDisabled();
    }
    expect(button("Dỡ mô hình")).toBeDisabled();
    send(); click("Gửi");
    expect(f.send).toHaveBeenCalledTimes(1);
    expect(button("Hủy")).toBeDisabled();
    f.turns[0].emit(bound, d1, frame(2, "stop"), end(), proof("stop"));
    expect(button("Thử lại")).toBeDisabled();
  });
  it("ignores held activation and composition", () => {
    render(shell(fixture().session));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "a" } });
    expect(fireEvent.keyDown(button("Gửi"), { key: "Enter", isComposing: true })).toBe(false);
    expect(fireEvent.keyDown(button("Gửi"), { key: " ", repeat: true })).toBe(false);
    expect(status()).toBe("Sẵn sàng");
  });
  it("C01: receipt replay is idempotent and display END needs owner proof", () => {
    const f = started();
    f.emit(bound, frame(null, null, ""), d1, d1, frame(2, "stop"), end(), end());
    expect(answer()).toBe("Chào");
    expect(status()).toBe("Đang chờ xác nhận");
    expect(button("Thử lại")).toBeDisabled();
    f.emit(proof("stop"));
    expect(status()).toBe("Đã trả lời");
    expect(button("Thử lại")).toBeEnabled();
    expect(f.send).toHaveBeenCalledTimes(1);
  });
  it("C02: earlier drain, same text distinct receipt, trailing whitespace, length", () => {
    const f = started();
    f.emit(bound, d1, frame(2, "delta"), frame(3, "delta", " "), proof("length"));
    expect(status()).toBe("Đang chờ xác nhận");
    f.emit(frame(4, "length", " "), frame(5, "end", " ", "wire_cut"));
    expect(answer()).toBe("ChàoChào ");
    expect(status()).toMatch(/chưa đầy đủ/);
  });
  describe.each(["display first", "owner first"] as const)("Terminal confirmation: %s", order => {
    it.each([
      ["stop", "stop", "Đã trả lời", "Reply complete"],
      ["length", "length", "Đã chạm giới hạn, câu trả lời chưa đầy đủ.", "Token limit reached. The answer is incomplete."],
      ["stop", "length", "Chưa xác minh phản hồi", "Reply unconfirmed"],
      ["length", "stop", "Chưa xác minh phản hồi", "Reply unconfirmed"],
    ] as const)("display %s and owner %s need both witnesses, without granting actions", (display, owner, viLabel, enLabel) => {
      const f = fixture();
      const session = { ...f.session, canCancel: false, canRetry: false, canUnload: false };
      const ui = render(shell(session));
      send();
      const { emit } = f.turns[0];
      const wire = frame(3, "end", "Chào", display === "stop" ? "wire_ended" : "wire_cut");
      const [first, second] = order === "display first" ? [wire, proof(owner)] : [proof(owner), wire];
      emit(bound, d1, frame(2, display), first);
      expect(status()).toBe("Đang chờ xác nhận");
      act(() => { vi.advanceTimersByTime(4_999); });
      emit(second);
      expect(status()).toBe(viLabel);
      expect(answer()).toBe("Chào");
      ui.rerender(shell(session, "en"));
      expect(status()).toBe(enLabel);
      for (const action of ["Send", "Cancel", "Retry", "Unload model"]) expect(button(action)).toBeDisabled();
      expect(f.send).toHaveBeenCalledTimes(1);
      expect(f.reserve).toHaveBeenCalledTimes(1);
    });

    it("does not reopen confirmation at the existing 5 s deadline", () => {
      const f = started();
      const [first, second] = order === "display first" ? [end(), proof("stop")] : [proof("stop"), end()];
      f.emit(bound, d1, frame(2, "stop"), first);
      act(() => { vi.advanceTimersByTime(5_000); });
      f.emit(second);
      expect(status()).toBe("Chưa xác minh phản hồi");
      expect(button("Thử lại")).toBeDisabled();
      expect(f.send).toHaveBeenCalledTimes(1);
    });
  });

  it("C03/C11: interrupted same receipt freezes; no completion after loss", () => {
    const f = started();
    f.emit(bound, d1, frame(1, "delta", "Chào", "interrupted"), end(), proof("stop"));
    expect(status()).toBe("Luồng bị gián đoạn");
    expect(answer()).toBe("Chào");
  });
  const bad: [string, Packet[]][] = [
    ["C04 missing reason", [frame(2, "end", "Chào", "unconfirmed")]],
    ["receipt gap", [frame(3, "delta")]],
    ["changed duplicate", [frame(1, "delta", "Oops")]],
    ["wrong binding", [{ ...frame(2, "delta"), bindingId: "b".repeat(32) }]],
    ["wrong turn", [{ ...frame(2, "delta"), turnId: "2".repeat(32) }]],
    ["rebind", [bound]],
    ["text after reason", [frame(2, "stop"), frame(3, "delta", "extra")]],
    ["terminal mismatch", [frame(2, "stop"), end(), proof("length")]],
    ["changed terminal text", [frame(2, "stop", "abc")]],
    ["invalid length", [frame(2, "delta", "ơ".repeat(32769))]],
    ["NUL", [frame(2, "delta", "\0")]],
    ["surrogate", [frame(2, "delta", "\udfff")]],
  ];
  it.each(bad)("%s is held, no new action or leaked text", (_, frames) => {
    const f = started();
    f.emit(bound, d1, ...frames);
    expect(status()).toBe("Chưa xác minh phản hồi");
    expect(answer()).toBe("Chào");
    expect(button("Thử lại")).toBeDisabled();
  });
  it("pre-bound text fails closed", () => {
    const f = started();
    f.emit(d1, bound);
    expect(answer()).toBe("");
    expect(status()).toBe("Chưa xác minh phản hồi");
  });
  it("UTF-8 aggregate over 256 KiB is held", () => {
    const f = started();
    const part = "ơ".repeat(32768);
    f.emit(bound, ...[1,2,3,4,5].map(n => frame(n, "delta", part)));
    expect(answer()?.length).toBe(part.length * 4);
    expect(status()).toBe("Chưa xác minh phản hồi");
  });
  it("whitespace-only turns cannot complete", () => {
    const f = started();
    const blank = "\u001f\u0085";
    f.emit(bound, frame(1, "delta", blank), frame(2, "stop", blank), end(3, blank), proof("stop"));
    expect(status()).toBe("Chưa xác minh phản hồi");
  });
  it("C10: idle with no terminal proof, or missing Bind, holds at the deadline", () => {
    const f = started();
    f.emit(bound, d1);
    expect(status()).toBe("Đang nhận");
    act(() => vi.advanceTimersByTime(30000));
    f.emit(frame(2, "stop"), end(), proof("stop"));
    expect(status()).toBe("Chưa xác minh phản hồi");
    f.ui.unmount();
    const g = started();
    act(() => vi.advanceTimersByTime(4000));
    g.emit(bound, d1);
    expect(answer()).toBe("");
  });

  it("C05: cancelled UI intent plus interruption is not proof; late acknowledgement held", async () => {
    const f = started();
    f.emit(bound, d1);
    click("Hủy"); click("Hủy");
    f.emit(frame(1, "delta", "Chào", "interrupted"), frame(2, "delta", "late"));
    expect(f.cancel).toHaveBeenCalledTimes(1);
    expect(status()).toBe("Đang hủy…");
    expect(answer()).toBe("Chào");
    act(() => vi.advanceTimersByTime(5000));
    await f.cancelProof();
    expect(status()).toBe("Chưa xác nhận hủy");
    expect(button("Thử lại")).toBeDisabled();
  });
  it.each(["epoch", "ticket", "attempt", "cancelApplied", "readerRetired", "drained", "quiescent"])(
    "rejects missing or different cancellation evidence: %s", async field => {
      const f = started();
      click("Hủy");
      await f.cancelProof({ [field]: null });
      expect(status()).toBe("Chưa xác nhận hủy");
      expect(button("Thử lại")).toBeDisabled();
    });
  it("C06: exact cancellation, explicit retry once with original user input, late callback ignored", async () => {
    const f = started();
    f.emit(bound, d1);
    click("Hủy");
    await f.cancelProof();
    expect(status()).toBe("Đã hủy");
    expect(f.reserve).toHaveBeenCalledTimes(1);
    click("Thử lại"); click("Thử lại");
    expect(f.reserve.mock.calls[1][0]).toBe(f.turns[0].attempt);
    expect(f.send.mock.calls).toEqual([["Xin chào!"], ["Xin chào!"]]);
    f.turns[1].emit(bound, frame(1, "delta", "Xin"));
    f.emit(frame(2, "delta", "old"), revoked, proof("stop"));
    expect(answer()).toBe("Xin");
    expect(status()).toBe("Đang nhận");
  });
  it("refuses a retry reservation returning the same attempt", () => {
    const f = started();
    f.emit(bound, d1, frame(2, "stop"), end(), proof("stop"));
    f.next.mockReturnValue(f.turns[0].attempt);
    click("Thử lại");
    expect(f.send).toHaveBeenCalledTimes(1);
    expect(status()).toBe("Chưa xác minh phản hồi");
  });
  it("C07: replacement including A→B→A with same model/ids ignores old callbacks", () => {
    const f = started();
    f.emit(bound, d1, revoked);
    const b = fixture();
    f.ui.rerender(shell(b.session));
    send();
    const other = { bindingId: "b".repeat(32), turnId: "2".repeat(32) };
    b.turns[0].emit({ ...bound, ...other }, { ...frame(1, "delta", "Xin"), ...other });
    f.emit(frame(2, "delta", "Cũ"), end(), revoked);
    expect(answer()).toBe("Xin");
    expect(status()).toBe("Đang nhận");
    const fresh = fixture();
    f.ui.rerender(shell(fresh.session));
    send();
    fresh.turns[0].emit(bound, frame(1, "delta", "Mới"));
    f.emit(d1, revoked);
    b.turns[0].emit({ type: "loss" });
    expect(answer()).toBe("Mới");
  });
  it("C08/C09: revoke wipes text; no inference of unloaded from display loss", () => {
    const f = started();
    f.emit(bound, d1, revoked);
    expect(status()).toBe("Đã ngắt phiên");
    expect(document.body.textContent).not.toContain("Chào");
    expect(document.body.textContent).not.toContain(pick.model);
    expect(screen.queryByRole("button")).toBeNull();
    expect(f.unload).not.toHaveBeenCalled();
  });
  it("requires explicit idle unload, exit + closed port + invalidation from the exact ticket", async () => {
    const f = started();
    f.emit(bound, d1);
    expect(button("Dỡ mô hình")).toBeDisabled();
    f.emit(frame(2, "stop"), end(), proof("stop"));
    click("Dỡ mô hình"); click("Dỡ mô hình");
    expect(button("Thử lại")).toBeDisabled();
    expect(status()).toBe("Đang dỡ…");
    expect(f.unload).toHaveBeenCalledTimes(1);
    await f.unloadProof();
    expect(status()).toBe("Đã dỡ mô hình");
    expect(document.body.textContent).not.toContain("Chào");
  });
  it.each(["workerExited", "portClosed", "invalidated", "ticket", "epoch"])(
    "does not confirm unload without %s", async key => {
      const f = fixture();
      render(shell(f.session));
      click("Dỡ mô hình");
      await f.unloadProof({ [key]: false });
      expect(status()).toBe("Chưa xác nhận dỡ mô hình");
      expect(button("Gửi")).toBeDisabled();
    });
  it("old or revoked unload proof cannot change successor", async () => {
    const f = fixture(), next = fixture();
    const ui = render(shell(f.session));
    click("Dỡ mô hình");
    f.lose();
    expect(status()).toBe("Đã ngắt phiên");
    ui.rerender(shell(next.session));
    await f.unloadProof();
    expect(status()).toBe("Sẵn sàng");
  });
  it.each(["revoked", "watcher", "unloaded"] as const)(
    "a refreshed lease object cannot revive an epoch after %s", async reason => {
      const f = fixture();
      const ui = render(shell(f.session));
      if (reason === "unloaded") {
        click("Dỡ mô hình");
        await f.unloadProof();
        expect(status()).toBe("Đã dỡ mô hình");
      } else {
        send();
        f.turns[0].emit(bound, d1);
        if (reason === "revoked") f.turns[0].emit(revoked);
        else f.lose();
        expect(status()).toBe("Đã ngắt phiên");
      }

      // Exact same model and epoch. A delayed telemetry refresh is not a new lease,
      // even if its cached isCurrent() still says true.
      const watchLoss = vi.fn(f.session.watchLoss);
      ui.rerender(shell({ ...f.session, residentBytes: 456, watchLoss }, "en"));
      expect(status()).toBe("No verified local chat session.");
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(screen.queryByRole("button")).toBeNull();
      expect(document.body.textContent).not.toContain("Chào");
      expect(watchLoss).not.toHaveBeenCalled();

      const next = fixture();
      ui.rerender(shell(next.session));
      expect(status()).toBe("Sẵn sàng");
      send();
      expect(next.send).toHaveBeenCalledTimes(1);
      expect(f.send).toHaveBeenCalledTimes(reason === "unloaded" ? 0 : 1);
    },
  );

  it.each([
    ["cancel", "pending"], ["cancel", "unconfirmed"],
    ["unload", "pending"], ["unload", "unconfirmed"],
  ] as const)("a detached %s (%s) cannot reopen the same epoch", async (action, phase) => {
    const f = fixture();
    const ui = render(shell(f.session));
    const cancelling = action === "cancel";
    if (cancelling) { send(); f.turns[0].emit(bound, d1); }
    click(cancelling ? "Hủy" : "Dỡ mô hình");
    const finish = (ok: boolean) => cancelling
      ? f.cancelProof({ drained: ok }) : f.unloadProof({ portClosed: ok });
    if (phase === "unconfirmed") {
      await finish(false);
      expect(status()).toBe(cancelling ? "Chưa xác nhận hủy" : "Chưa xác nhận dỡ mô hình");
    } else {
      expect(status()).toBe(cancelling ? "Đang hủy…" : "Đang dỡ…");
    }

    const watchLoss = vi.fn(f.session.watchLoss);
    ui.rerender(shell({ ...f.session, residentBytes: 456, watchLoss }, "en"));
    expect(status()).toBe("No verified local chat session.");
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(document.body.textContent).not.toContain("Chào");
    expect(watchLoss).not.toHaveBeenCalled();
    if (phase === "pending") await finish(true);
    act(() => vi.advanceTimersByTime(15000));
    ui.rerender(shell(f.session));
    expect(screen.queryByRole("button")).toBeNull();
    expect(cancelling ? f.cancel : f.unload).toHaveBeenCalledTimes(1);

    const fresh = fixture();
    ui.rerender(shell(fresh.session));
    send();
    expect(fresh.send).toHaveBeenCalledTimes(1);
    expect(f.send).toHaveBeenCalledTimes(cancelling ? 1 : 0);
  });

  it.each([
    ["waiting", "Đang chờ nội dung đầu tiên"],
    ["streaming", "Đang nhận"],
    ["display only", "Đang chờ xác nhận"],
    ["owner only", "Đang chờ xác nhận"],
    ["timed out", "Chưa xác minh phản hồi"],
    ["interrupted", "Luồng bị gián đoạn"],
  ] as const)("a detached reply (%s) cannot reopen the same epoch", (phase, label) => {
    const f = started();
    if (phase !== "waiting") f.emit(bound, d1);
    if (phase === "display only") f.emit(frame(2, "stop"), end());
    if (phase === "owner only") f.emit(proof("stop"));
    if (phase === "timed out") act(() => { vi.advanceTimersByTime(30_000); });
    if (phase === "interrupted") f.emit(frame(1, "delta", "Chào", "interrupted"));
    expect(status()).toBe(label);

    f.ui.rerender(shell({ ...f.session, residentBytes: 456 }, "en"));
    expect(status()).toBe("No verified local chat session.");
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(document.body.textContent).not.toContain("Chào");
    if (phase === "waiting") f.emit(bound, d1);
    if (phase !== "display only") f.emit(frame(2, "stop"), end());
    if (phase !== "owner only") f.emit(proof("stop"));
    f.ui.rerender(shell(f.session));
    expect(status()).toBe("Chưa có phiên chat trên máy được xác minh.");
    expect(f.reserve).toHaveBeenCalledTimes(1);
    expect(f.cancel).not.toHaveBeenCalled();
    expect(f.unload).not.toHaveBeenCalled();

    const fresh = fixture();
    f.ui.rerender(shell(fresh.session));
    send();
    expect(fresh.send).toHaveBeenCalledTimes(1);
    expect(f.send).toHaveBeenCalledTimes(1);
  });

  it("does not retire a reply already settled before the lease refresh", () => {
    const f = started();
    f.emit(bound, d1, frame(2, "stop"), end(), proof("stop"));
    expect(status()).toBe("Đã trả lời");
    f.ui.rerender(shell({ ...f.session, residentBytes: 456 }, "en"));
    expect(status()).toBe("Ready");
    expect(screen.getByRole("textbox")).toBeEnabled();
    expect(f.reserve).toHaveBeenCalledTimes(1);
  });

  it.each(["model", "snapshot"] as const)(
    "a telemetry refresh cannot silently rebind a live epoch to another %s", field => {
      const f = fixture();
      const ui = render(shell(f.session));
      expect(status()).toBe("Sẵn sàng");
      const selected = field === "model"
        ? { ...pick, model: "df-" + "a".repeat(64) }
        : { ...pick, snapshotId: "b".repeat(64) };
      const watchLoss = vi.fn(f.session.watchLoss);
      // Both new props agree and the old lease still says current. The epoch
      // itself never moved to a newly authorized snapshot.
      ui.rerender(<LocalChatShell selection={selected} language="en"
        session={{ ...f.session, ...selected, watchLoss }} />);
      expect(status()).toBe("No verified local chat session.");
      expect(watchLoss).not.toHaveBeenCalled();
      expect(screen.queryByRole("button")).toBeNull();
      ui.rerender(shell(f.session));
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(f.reserve).not.toHaveBeenCalled();

      const fresh = fixture();
      ui.rerender(<LocalChatShell selection={selected} language="vi"
        session={{ ...fresh.session, ...selected }} />);
      send();
      expect(fresh.send).toHaveBeenCalledTimes(1);
    },
  );

  it("a telemetry refresh after settlement cannot reuse a consumed attempt", () => {
    const f = started();
    f.emit(bound, d1, frame(2, "stop"), end(), proof("stop"));
    f.ui.rerender(shell({ ...f.session, residentBytes: 456 }));
    expect(status()).toBe("Sẵn sàng");
    f.next.mockReturnValueOnce(f.turns[0].attempt);
    send();
    expect(f.reserve).toHaveBeenCalledTimes(2);
    expect(f.send).toHaveBeenCalledTimes(1);
    expect(status()).toBe("Chưa xác minh phản hồi");
    expect(button("Thử lại")).toBeDisabled();
  });

  it("a fresh turn cannot reuse a cancellation ticket after a same-epoch refresh", async () => {
    const f = started();
    click("Hủy");
    await f.cancelProof();
    expect(status()).toBe("Đã hủy");
    const ticket = f.cancel.mock.results[0].value.ticket;
    f.ui.rerender(shell({ ...f.session, residentBytes: 456 }));
    send();
    expect(f.send).toHaveBeenCalledTimes(2);
    f.cancel.mockReturnValueOnce({ ticket, confirmation: Promise.resolve({
      epoch: f.session.epoch, ticket, attempt: f.turns[1].attempt, cancelApplied: true,
      quiescent: true, readerRetired: true, drained: true,
    }) });
    await act(async () => { click("Hủy"); });
    expect(status()).toBe("Chưa xác nhận hủy");
    expect(button("Thử lại")).toBeDisabled();
    expect(button("Dỡ mô hình")).toBeDisabled();
  });

  it("keeps an attached cancellation and its exact confirmation across a locale change", async () => {
    const f = started();
    click("Hủy");
    f.ui.rerender(shell(f.session, "en"));
    expect(status()).toBe("Cancelling…");
    await f.cancelProof();
    expect(status()).toBe("Cancelled");
    click("Retry");
    expect(f.send).toHaveBeenCalledTimes(2);
  });

  it("ordinary listener disposal does not retire a still-current epoch", () => {
    const f = fixture();
    const ui = render(shell(f.session));
    ui.rerender(shell(null));
    ui.rerender(shell(f.session, "en"));
    expect(status()).toBe("Ready");
    expect(screen.getByRole("textbox")).toBeEnabled();
    expect(f.reserve).not.toHaveBeenCalled();
  });

  it("missing live authorization at click cannot dispatch", () => {
    const f = fixture();
    render(shell(f.session));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "a" } });
    f.valid.mockReturnValue(false);
    click("Gửi");
    expect(f.reserve).not.toHaveBeenCalled();
    expect(status()).toBe("Đã ngắt phiên");
  });
  it("language change doesn't reset state, retransmit or interpret plain text as HTML", () => {
    const f = started();
    f.emit(bound, frame(1, "delta", "<b>Xin</b>"));
    f.ui.rerender(shell(f.session, "en"));
    expect(status()).toBe("Receiving");
    expect(screen.getByText("<b>Xin</b>")).toBeVisible();
    expect(document.querySelector("b")).toBeNull();
    expect(f.send).toHaveBeenCalledTimes(1);
    f.ui.unmount();
    f.emit(revoked);
    expect(f.cancel).not.toHaveBeenCalled();
    expect(f.unload).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("missing independent drain proof times out without automatic retry, even with valid wire end", () => {
    const f = started();
    f.emit(bound, d1, frame(2, "stop"), end());
    act(() => vi.advanceTimersByTime(5000));
    f.emit(proof("stop"));
    expect(answer()).toBe("Chào");
    expect(status()).toBe("Chưa xác minh phản hồi");
    expect(f.reserve).toHaveBeenCalledTimes(1);
    expect(f.unload).not.toHaveBeenCalled();
  });
  it("rejects a lease without a callable watcher and does not admit an old reservation", () => {
    const f = fixture();
    const ui = render(shell({ ...f.session, watchLoss: undefined } as unknown as ChatLease));
    expect(screen.queryByRole("button")).toBeNull();
    ui.rerender(shell({ ...f.session, reserve: () => ({ epoch: {}, attempt: {}, dispatch: f.send }) }));
    send();
    expect(status()).toBe("Chưa xác minh phản hồi");
    expect(f.send).not.toHaveBeenCalled();
  });
  it("withdrawal during a synchronous authorization check always wins", () => {
    const f = fixture();
    render(shell(f.session));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "a" } });
    f.valid.mockImplementationOnce(() => { f.lose(); return true; });
    click("Gửi");
    expect(f.reserve).not.toHaveBeenCalled();
    expect(status()).toBe("Đã ngắt phiên");
  });
  it("ever-late unload confirmation never changes an unconfirmed exit", async () => {
    const f = fixture();
    render(shell(f.session));
    click("Dỡ mô hình");
    act(() => vi.advanceTimersByTime(15000));
    await f.unloadProof();
    expect(status()).toBe("Chưa xác nhận dỡ mô hình");
    expect(f.unload).toHaveBeenCalledTimes(1);
  });
  it("does not treat forged display-only stop or terminal as cancellation", () => {
    const f = started();
    f.emit(bound, d1);
    click("Hủy");
    f.emit(frame(2, "stop"), end(), proof("stop"));
    expect(status()).toBe("Đang hủy…");
    expect(button("Dỡ mô hình")).toBeDisabled();
  });
  it("rejects delayed identity on current callback and preserves same-text real delivery", () => {
    const f = started();
    f.emit(bound, { ...d1, epoch: {} } as Packet, { ...d1, attempt: {} } as Packet);
    expect(answer()).toBe("");
    f.emit(d1);
    expect(answer()).toBe("Chào");
  });
  it("keeps a rejected callback out of the DOM and never resubmits a failed dispatch", () => {
    const f = fixture();
    f.send.mockImplementationOnce(() => { throw Error("example-internal-note"); });
    render(shell(f.session));
    send();
    expect(status()).toBe("Chưa xác minh phản hồi");
    expect(document.body.textContent).not.toContain("example-internal-note");
    expect(button("Gửi")).toBeDisabled();
    expect(button("Thử lại")).toBeDisabled();
    expect(f.send).toHaveBeenCalledTimes(1);
  });
});
