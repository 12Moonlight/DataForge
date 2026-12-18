import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearBehaviorFlag,
  getPendingBehaviorFlag,
  setBehaviorFlagNavigator,
} from "./behaviorFlagStore";
import { LocalChatShell, type Attempt, type ChatEvent, type ChatLease } from "./LocalChatShell";
import { EvalLabPage } from "./studio/EvalLabPage";
import { LanguageProvider } from "./i18n";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

const pick = { model: "df-" + "d".repeat(64), snapshotId: "c".repeat(64) };
const ids = { bindingId: "a".repeat(32), turnId: "1".repeat(32) };

function makeSettledChat() {
  const epoch = {};
  const attempt = {};
  const turns: Array<(packet: ChatEvent) => void> = [];
  const session: ChatLease = {
    ...pick,
    epoch,
    contextTokens: 2048,
    residentBytes: 123456,
    vramBytes: null,
    canCancel: true,
    canRetry: true,
    canUnload: true,
    isCurrent: () => true,
    watchLoss: () => () => {},
    runtimeTelemetry: {
      backendRequested: "metal",
      backendActual: "metal",
      kvCacheDtypeRequested: "f16",
      kvCacheDtypeActual: "f16",
      gpuLayersRequested: null,
      gpuLayersActual: null,
      contextRequested: 2048,
      contextActual: 2048,
      chatTemplateSource: "gguf",
      ttftMs: 42,
      prefillTokPerS: null,
      decodeTokPerS: 18,
      peakRssMb: null,
      peakVramMb: null,
      freeVramMb: null,
      memoryStatus: "measured",
      backendFallbackDetected: false,
      kvCacheFallbackDetected: false,
      fallbackReason: null,
    },
    reserve: (): Attempt => ({
      epoch,
      attempt,
      dispatch: (_prompt, receive) => {
        turns.push((packet) => receive(packet));
      },
    }),
  };

  function completeTurn(prompt: string, replyText: string) {
    fireEvent.change(screen.getByRole("textbox", { name: "Message" }), {
      target: { value: prompt },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const emit = turns[turns.length - 1];
    act(() => {
      emit({ type: "bound", epoch, attempt, ...ids, model: pick.model });
      emit({
        type: "snapshot",
        epoch,
        attempt,
        ...ids,
        ui_state: "receiving",
        view: { receipt: 1, kind: "delta", last_delta: replyText },
      });
      emit({
        type: "snapshot",
        epoch,
        attempt,
        ...ids,
        ui_state: "receiving",
        view: { receipt: 2, kind: "stop", last_delta: replyText },
      });
      emit({
        type: "snapshot",
        epoch,
        attempt,
        ...ids,
        ui_state: "wire_ended",
        view: { receipt: 3, kind: "end", last_delta: replyText },
      });
      emit({
        type: "owner",
        epoch,
        attempt,
        reason: "stop",
        workerDone: true,
        drained: true,
      });
    });
  }

  return { session, completeTurn };
}

beforeEach(() => {
  clearBehaviorFlag();
  setBehaviorFlagNavigator(null);
  invokeMock.mockReset();
  invokeMock.mockImplementation(async (cmd: string) => {
    if (cmd === "studio_overview") {
      return { runs: [], vectors: [], colab: { execution_mode: "notebook_fallback" } };
    }
    if (cmd === "behavior_list") {
      return { ok: true, cases: [], count: 0 };
    }
    return { ok: true };
  });
});

afterEach(() => {
  cleanup();
  clearBehaviorFlag();
  setBehaviorFlagNavigator(null);
});

describe("Flag response -> Behavior Lab flow", () => {
  it("defaults strictly to 1 active pair + model/runtime metadata and never auto-includes prior turns", () => {
    const navigateSpy = vi.fn();
    setBehaviorFlagNavigator(navigateSpy);
    const { session, completeTurn } = makeSettledChat();

    render(
      <LocalChatShell
        language="en"
        selection={pick}
        session={session}
        priorTurns={[
          { prompt: "Earlier turn 1", answer: "Reply 1" },
          { prompt: "Earlier turn 2", answer: "Reply 2" },
          { prompt: "Earlier turn 3", answer: "Reply 3" },
        ]}
      />,
    );

    completeTurn("Active failing prompt", "Wrong answer");
    fireEvent.click(screen.getByRole("button", { name: "Flag response" }));

    const dialog = screen.getByRole("dialog", { name: "Flag response for Behavior Lab" });
    const checkbox = within(dialog).getByRole("checkbox", { name: /Include prior turns/ });
    expect(checkbox).not.toBeChecked();

    fireEvent.click(within(dialog).getByRole("button", { name: "Send to Behavior Lab" }));

    const draft = getPendingBehaviorFlag();
    expect(draft).not.toBeNull();
    expect(draft?.prompt).toBe("Active failing prompt");
    expect(draft?.badOutput).toBe("Wrong answer");
    expect(draft?.modelId).toBe(pick.model);
    expect(draft?.modelSha256).toBe("d".repeat(64));
    expect(draft?.runtimeAttestation).toMatchObject({
      snapshot_id: pick.snapshotId,
      context_tokens: 2048,
    });
    expect(draft?.contextTurns).toBeUndefined();
    expect(navigateSpy).toHaveBeenCalledTimes(1);
  });

  it("includes only the explicitly opted-in k prior turns when checkbox is enabled", () => {
    const { session, completeTurn } = makeSettledChat();

    render(
      <LocalChatShell
        language="en"
        selection={pick}
        session={session}
        priorTurns={[
          { prompt: "Unselected turn 1", answer: "Unselected reply 1" },
          { prompt: "Unselected turn 2", answer: "Unselected reply 2" },
          { prompt: "Selected turn 3", answer: "Selected reply 3" },
        ]}
      />,
    );

    completeTurn("Active prompt", "Bad output");
    fireEvent.click(screen.getByRole("button", { name: "Flag response" }));

    const dialog = screen.getByRole("dialog", { name: "Flag response for Behavior Lab" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /Include prior turns/ }));
    fireEvent.change(within(dialog).getByLabelText("Prior turns to include"), {
      target: { value: "1" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Send to Behavior Lab" }));

    const draft = getPendingBehaviorFlag();
    expect(draft?.contextTurns).toEqual([
      { role: "user", content: "Selected turn 3" },
      { role: "assistant", content: "Selected reply 3" },
    ]);
  });

  it("mounts Behavior Lab as the first sub-tab in EvalLabPage and consumes flagged drafts", async () => {
    const { session, completeTurn } = makeSettledChat();
    const chat = render(
      <LocalChatShell language="en" selection={pick} session={session} />,
    );
    completeTurn("Test prompt", "Bad reply");
    fireEvent.click(screen.getByRole("button", { name: "Flag response" }));
    fireEvent.click(screen.getByRole("button", { name: "Send to Behavior Lab" }));
    chat.unmount();

    render(
      <LanguageProvider>
        <EvalLabPage ready />
      </LanguageProvider>,
    );

    const tabs = screen.getAllByRole("tab");
    expect(tabs[0]).toHaveTextContent("Behavior Lab");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");

    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Flagged response from Local Chat" })).toBeVisible(),
    );
    expect(screen.getByText("Test prompt")).toBeVisible();
    expect(screen.getByText("Bad reply")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Save flagged failure" }));
    await waitFor(() =>
      expect(invokeMock).toHaveBeenCalledWith(
        "behavior_capture",
        expect.objectContaining({
          prompt: "Test prompt",
          badOutput: "Bad reply",
          source: "local_chat",
          split: "train",
          modelId: pick.model,
          modelSha256: "d".repeat(64),
        }),
      ),
    );
  });
});
