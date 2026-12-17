import { describe, expect, it } from "vitest";

// Synthetic acceptance oracle from ce19f8aa4b5283867352c9f3160fab2db414c83b.
// This file tests the rubric, not the product: no Tauri, Python, model,
// worker, transport, network, renderer or real listener. Run remains off.

type Scope = Readonly<{
  lease: symbol;
  registrar: symbol;
  loop: symbol;
  document: symbol;
  binding: symbol;
  receipt: symbol;
  generation: number;
  displayModel: string;
  displayUrl: string;
}>;

function scope(generation: number): Scope {
  return Object.freeze({
    lease: Symbol(),
    registrar: Symbol(),
    loop: Symbol(),
    document: Symbol(),
    binding: Symbol(),
    receipt: Symbol(),
    generation,
    displayModel: "fixture-identical",
    displayUrl: "fixture-identical",
  });
}

function sameScope(a: Scope, b: Scope): boolean {
  return a.lease === b.lease && a.registrar === b.registrar && a.loop === b.loop
    && a.document === b.document && a.binding === b.binding
    && a.receipt === b.receipt && a.generation === b.generation;
}

type Delivery = Readonly<{ scope: Scope; stage: "bound" | "ready" }>;
type Ordering = Readonly<{
  lossBegan: boolean;
  sharedOrder: boolean;
  seal: number | null;
  paint: number;
}>;

function presentation(current: Scope, delivery: Delivery, ordering: Ordering) {
  if (!sameScope(current, delivery.scope)) return "STALE_SCOPE";
  if (delivery.stage !== "ready") return "PROVISIONAL";
  // The oracle knows of A-side loss; an actual receiver must not infer this
  // same knowledge from a still-open fence or from the writer having closed.
  if (ordering.lossBegan && !ordering.sharedOrder) return "HOLD_PRESEAL";
  if (ordering.seal !== null && ordering.seal <= ordering.paint) return "REVOKED";
  return "READY_MOCK";
}

type ListenerEvidence = Readonly<{
  observedBeforeQuit: boolean;
  exactWorker: boolean;
  exactNetNamespace: boolean;
  liveListener: "none" | "different_inode" | "same_inode_other_holder";
  exactReap: boolean;
  cleanExit: boolean;
  connectOutcome: "refused" | "connected";
  explicitQuit: boolean;
  exactAck: boolean;
  originalObserver: boolean;
  cancelled: boolean;
  beforeDeadline: boolean;
  exactActiveScope: boolean;
}>;

function listener(evidence: ListenerEvidence) {
  if (!evidence.observedBeforeQuit) return "LISTENER_UNOBSERVED";
  if (!evidence.exactWorker || !evidence.exactNetNamespace) return "UNCONFIRMED_IDENTITY";
  // Full inode/holder provenance is supplied by the fixture. A port probe
  // alone does not diagnose rebound versus inherited live listeners.
  if (evidence.liveListener === "different_inode") return "LISTENER_REBOUND";
  if (evidence.liveListener === "same_inode_other_holder") return "LISTENER_INHERITED";
  if (!evidence.exactReap || !evidence.cleanExit || evidence.connectOutcome !== "refused") {
    return "UNCONFIRMED_CLEANUP";
  }
  if (!evidence.explicitQuit || !evidence.exactAck || !evidence.originalObserver
      || evidence.cancelled || !evidence.beforeDeadline || !evidence.exactActiveScope) {
    return "CLEANUP_ONLY_MOCK";
  }
  return "VERIFIED_IDLE_QUIT_MOCK";
}

const a = scope(1);
const b = scope(2);
const readyA: Delivery = { scope: a, stage: "ready" };
const readyB: Delivery = { scope: b, stage: "ready" };
const bLive: Ordering = { lossBegan: false, sharedOrder: true, seal: null, paint: 8 };

describe("Synthetic acceptance oracle: exact native lease ordering", () => {
  it("holds A-origin loss after producer notification but before shared Rust seal", () => {
    const preSeal = { lossBegan: true, sharedOrder: false, seal: null, paint: 4 };
    expect(presentation(a, readyA, preSeal)).toBe("HOLD_PRESEAL");
  });

  it("rejects the same A delivery after the authoritative seal", () => {
    const afterSeal = { lossBegan: true, sharedOrder: true, seal: 3, paint: 4 };
    expect(presentation(a, readyA, afterSeal)).toBe("REVOKED");
  });

  it("distinguishes presentation already ordered before a later loss", () => {
    const priorCommit = { lossBegan: false, sharedOrder: true, seal: 5, paint: 3 };
    expect(presentation(a, readyA, priorCommit)).toBe("READY_MOCK");
  });

  it("keeps matching Bound provisional without a Ready snapshot", () => {
    expect(presentation(a, { scope: a, stage: "bound" }, bLive)).toBe("PROVISIONAL");
  });

  it("rejects a stale A snapshot for B even when the display URL and model match", () => {
    expect(a.displayUrl).toBe(b.displayUrl);
    expect(a.displayModel).toBe(b.displayModel);
    expect(presentation(b, readyA, bLive)).toBe("STALE_SCOPE");
  });

  it("rejects an old A envelope with the scalar generation rewritten to B", () => {
    const stale = { ...readyA, scope: { ...a, generation: b.generation } };
    expect(presentation(b, stale, bLive)).toBe("STALE_SCOPE");
  });

  it("rejects exact scope substitution while genuine Ready for B remains eligible", () => {
    expect(sameScope(b, a)).toBe(false);
    expect(presentation(b, readyB, bLive)).toBe("READY_MOCK");
  });
});

const exact: ListenerEvidence = {
  observedBeforeQuit: true,
  exactWorker: true,
  exactNetNamespace: true,
  liveListener: "none",
  exactReap: true,
  cleanExit: true,
  connectOutcome: "refused",
  explicitQuit: true,
  exactAck: true,
  originalObserver: true,
  cancelled: false,
  beforeDeadline: true,
  exactActiveScope: true,
};

describe("Synthetic acceptance oracle: exact idle-Quit listener evidence", () => {
  const cases: ReadonlyArray<readonly [
    name: string, patch: Partial<ListenerEvidence>, expected: ReturnType<typeof listener>,
  ]> = [
    ["previously observed exact listener refused after clean reap and idle Quit", {}, "VERIFIED_IDLE_QUIT_MOCK"],
    ["same port with a rebound listener inode", {
      liveListener: "different_inode", connectOutcome: "connected",
    }, "LISTENER_REBOUND"],
    ["original listener inode still held by another fixture owner", {
      liveListener: "same_inode_other_holder", connectOutcome: "connected",
    }, "LISTENER_INHERITED"],
    ["reserved but never observed listener", { observedBeforeQuit: false }, "LISTENER_UNOBSERVED"],
    ["refusal in a different network namespace", { exactNetNamespace: false }, "UNCONFIRMED_IDENTITY"],
    ["refusal after forced rather than clean exit", { cleanExit: false }, "UNCONFIRMED_CLEANUP"],
    ["source EOF without explicit Quit or exact ACK", {
      explicitQuit: false, exactAck: false,
    }, "CLEANUP_ONLY_MOCK"],
    ["cancelled original observer with a late matching mock receipt", {
      cancelled: true,
    }, "CLEANUP_ONLY_MOCK"],
    ["old exact A receipt offered as cross-generation proof for B", {
      exactActiveScope: false,
    }, "CLEANUP_ONLY_MOCK"],
  ];

  for (const [name, patch, expected] of cases) {
    it(name, () => {
      expect(listener({ ...exact, ...patch })).toBe(expected);
    });
  }
});
