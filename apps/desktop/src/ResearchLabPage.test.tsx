import { cleanup, waitFor, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LanguageProvider } from "./i18n";
import { ExperimentRenderer } from "./ExperimentRenderer";
import type { SimulationSpec } from "./desktopIpc";
import { ResearchLabPage } from "./ResearchLabPage";
import { demoProject, simulate } from "./researchDemo";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  invoke.mockReset();
});

it.each(["en", "vi"])("renders empty-first Paper2Exec landing with Agent MCP/CLI gate in %s", (language) => {
  vi.stubGlobal("localStorage", { getItem: () => language, setItem: vi.fn() });
  render(
    <LanguageProvider>
      <ResearchLabPage />
    </LanguageProvider>,
  );
  const vn = language === "vi";
  expect(screen.getByRole("heading", { name: "Paper2Exec" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^(Run|Chạy)/ })).toBeNull();
  expect(screen.queryByText(/sample_parents/)).toBeNull();
  expect(screen.getByText(/arXiv · GitHub · X · Facebook/)).toBeTruthy();
  expect(screen.getByRole("tab", { name: "MCP" })).toBeTruthy();
  expect(screen.getByRole("tab", { name: "CLI" })).toBeTruthy();

  const urlInput = screen.getByLabelText(vn ? "Đường dẫn bài báo hoặc bài viết" : "Paper or post URL");
  fireEvent.change(urlInput, { target: { value: "https://x.com/researcher/status/12345" } });
  expect(
    screen.getByLabelText(vn ? "Nội dung bài viết / thread (tùy chọn)" : "Post / thread text (optional)"),
  ).toBeTruthy();
});

it("imports a paper link into a needs_review draft with Agent handoff", async () => {
  invoke.mockImplementation(async (_cmd: string, payload: { request: { action: string } }) => {
    if (payload.request.action === "list") return { projects: [] };
    if (payload.request.action === "ingest") {
      return {
        id: "demo-arxiv",
        revision: 1,
        runs: [],
        branches: {
          main: { id: "main", name: "Test Paper", parent_branch_id: null, parameters: {} },
        },
        map: {
          title: "Test Paper",
          executable: false,
          draft_status: "needs_review",
          findings: {
            source_type: "arxiv",
            requires_agent_compile: true,
            security_flags: [],
            unmatched_claims: [],
          },
          sources: [
            { title: "Test Paper", url: "https://arxiv.org/abs/2501.00001", section: "", equation: "", code_ref: "", notes: "" },
          ],
        },
      };
    }
    return {
      id: "demo-arxiv",
      revision: 1,
      runs: [],
      branches: {
        main: { id: "main", name: "Test Paper", parent_branch_id: null, parameters: {} },
      },
      map: {
        title: "Test Paper",
        executable: false,
        draft_status: "needs_review",
        findings: {
          source_type: "arxiv",
          requires_agent_compile: true,
          security_flags: [],
          unmatched_claims: [],
        },
        sources: [
          { title: "Test Paper", url: "https://arxiv.org/abs/2501.00001", section: "", equation: "", code_ref: "", notes: "" },
        ],
      },
    };
  });

  render(
    <LanguageProvider>
      <ResearchLabPage ready />
    </LanguageProvider>,
  );

  fireEvent.change(screen.getByLabelText("Paper or post URL"), {
    target: { value: "https://arxiv.org/abs/2501.00001" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Import paper" }));
  expect(await screen.findByText(/needs_review/)).toBeTruthy();
  expect(screen.getByText(/Source: arxiv/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^Run/ })).toBeNull();
});

it("reopens a saved executable project and runs branches", async () => {
  const p = { ...demoProject("m2n2"), revision: 4, id: "study" };
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "sessions": return { sessions: [] };
      case "list": return { projects: [{ id: "study", title: "M2N2 Study", executable: true, source_type: "arxiv", revision: 4 }] };
      case "inspect": return p;
      case "run": return { revision: 5, run: { branch_id: "main", stale: false, result: simulate("complementarity") } };
      default: throw Error("Unexpected action");
    }
  });

  render(
    <LanguageProvider>
      <ResearchLabPage ready />
    </LanguageProvider>,
  );

  expect(await screen.findByText("M2N2 Study")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  await screen.findByText("Workspace · study");
  fireEvent.click(screen.getByRole("button", { name: /^Run/ }));
  await screen.findAllByText("2/3");
  expect(invoke).toHaveBeenLastCalledWith("research_map", {
    project: "study",
    request: { action: "run", branch: "main", revision: 4, key: expect.any(String) },
  });
  const tables = screen.getAllByRole("table");
  expect(within(tables[0]).getAllByRole("row")).toHaveLength(9);
});

it.each([
  ["study.pdf", "source"],
  ["main.tex", "research"],
  ["research.repo", "directory"],
] as const)("accepts a native drop of %s without leaving Paper2Exec", async (displayName, kind) => {
  const path = "/fixtures/" + displayName;
  const suffix = kind === "directory" ? "" : displayName.slice(displayName.lastIndexOf("."));
  const handled = vi.fn();
  invoke.mockImplementation(async command => command === "research_accept_dropped"
    ? { path, displayName, suffix, isDir: kind === "directory" }
    : { projects: [] });
  const pending = { nonce: 1, payload: { displayName, kind, suffix, sizeBytes: 0 } };
  const page = (ready: boolean) => (
    <LanguageProvider>
      <ResearchLabPage ready={ready} pendingResearchDrop={pending} onResearchDropHandled={handled} />
    </LanguageProvider>
  );
  const view = render(page(false));
  expect(invoke).not.toHaveBeenCalled();
  view.rerender(page(true));
  expect(await screen.findByDisplayValue(path)).toBeTruthy();
  expect(screen.getByText(displayName)).toBeTruthy();
  expect(screen.getByRole("tab", { name: "File / Folder", selected: true })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Paper2Exec" })).toBeTruthy();
  expect(invoke).toHaveBeenCalledWith("research_accept_dropped", undefined);
  expect(handled).toHaveBeenCalledTimes(1);
});

it.each([["file", "Choose File (PDF / TeX / MD)"], ["folder", "Choose Repo Folder"]])(
  "opens the native %s picker", async (mode, name) => {
    const path = mode === "file" ? "/fixtures/paper.pdf" : "/fixtures/repo";
    invoke.mockImplementation(async cmd => cmd === "research_pick_source"
      ? { path, displayName: path.split("/").pop(), isDir: mode === "folder", suffix: "" }
      : { projects: [] });
    render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
    fireEvent.click(screen.getByRole("tab", { name: "File / Folder" }));
    fireEvent.click(screen.getByRole("button", { name }));
    expect(await screen.findByDisplayValue(path)).toBeTruthy();
    expect(invoke).toHaveBeenCalledWith("research_pick_source", { mode });
  },
);

it("highlights the browser dropzone and distinguishes a name from a full path", () => {
  render(<LanguageProvider><ResearchLabPage /></LanguageProvider>);
  const zone = screen.getByText(/Drop PDF/);
  fireEvent.dragOver(zone);
  expect(zone.classList.contains("is-dragging")).toBe(true);
  const file = new File(["sample"], "sample.md");
  fireEvent.drop(zone, { dataTransfer: { files: [file] } });
  expect(zone.classList.contains("is-dragging")).toBe(false);
  expect(screen.getByDisplayValue(file.name)).toBeTruthy();
  expect(screen.getByText(/browser only provides/)).toBeTruthy();
  Object.assign(file, { path: "/fixtures/sample.md" });
  fireEvent.drop(zone, { dataTransfer: { files: [file] } });
  expect(screen.getByDisplayValue("/fixtures/sample.md")).toBeTruthy();
  expect(screen.queryByText(/browser only provides/)).toBeNull();
});

it("shows extraction status, next steps and a short source hash in a PDF draft", async () => {
  const project = demoProject("m2n2");
  const draft = {
    ...project, id: "pdf-draft",
    map: {
      ...project.map, executable: false, draft_status: "needs_review",
      findings: {
        source_type: "pdf", math_fidelity: "text_only", pdf_extraction_status: "unavailable",
        extraction_hint: "Install the Documents pack", raw_source_sha256: "abcd".repeat(16),
      },
    },
  };
  invoke.mockImplementation(async (_, { request }) =>
    request.action === "list" ? { projects: [draft] } : draft);
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  expect(await screen.findByText("PDF extraction: unavailable")).toBeTruthy();
  expect(screen.getByText("Math fidelity: text_only")).toBeTruthy();
  expect(screen.getByText("Install the Documents pack")).toBeTruthy();
  expect(screen.getByText("abcdabcdabcd…")).toBeTruthy();
});

it.each(["paper_method", "simplified_illustration", "user_variant"] as const)(
  "allows only known declarative widgets for %s", origin => {
    const spec: SimulationSpec = {
      origin,
      widgets: [
        { type: "html", label: "unexpected widget" } as unknown as SimulationSpec["widgets"][number],
        { type: "table", rows: [{ text: "<img src=x>" }] },
        { type: "bar_chart", data: [1,-2] }, { type: "line_chart", data: [0,3] },
        { type: "symbol_table" }, { type: "prediction_card", label: "Guess" },
        { type: "slider", id: "x", min: 0, max: 10 }, { type: "toggle", id: "on" },
        { type: "select", id: "strategy", options: ["A","B"] }, { type: "number", id: "steps" },
      ],
      symbol_bindings: [{ symbol: "x", file_path: "sample.py", function_name: "step", function_ast_hash: "abc123" }],
    };
    const { container } = render(<LanguageProvider><ExperimentRenderer spec={spec} /></LanguageProvider>);
    expect(screen.getByText(origin)).toBeTruthy();
    expect(screen.queryByText("unexpected widget")).toBeNull();
    expect(container.querySelector("img,script")).toBeNull();
    expect(screen.getByText("<img src=x>")).toBeTruthy();
    expect(screen.getByText("abc123")).toBeTruthy();
    expect(screen.getAllByRole("img")).toHaveLength(2);
    expect(screen.getByRole("slider")).toBeTruthy();
    expect(screen.getByRole("spinbutton")).toBeTruthy();
    expect(screen.getByRole("combobox")).toBeTruthy();
    expect(screen.queryByText("Guess")).toBeNull();
    fireEvent.click(screen.getByLabelText("Prediction"));
    expect(screen.getByText("Guess")).toBeTruthy();
  },
);

it("shows connected agents, copies isolated MCP config and refreshes on focus", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  let active = true;
  invoke.mockImplementation(async (_, { request }) => request.action === "sessions"
    ? { sessions: [{ session_id: "s", agent_name: "Lab", status: "active", stale: !active }] } : { projects: [] });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  expect(await screen.findByText("Agent connected · Lab")).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Connect an Agent (MCP or CLI)" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Setup" }));
  expect(screen.getByText(/mcp --profile paper2exec/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Copy/ }));
  expect(JSON.parse(writeText.mock.calls[0][0]).mcpServers.dataforge.args.slice(0,4))
    .toEqual(["--cli","mcp","--profile","paper2exec"]);
  active = false;
  fireEvent.focus(window);
  expect(await screen.findByText(/Waiting for Agent/)).toBeTruthy();
});

it("shows four fidelity states, resolves discrepancies and prepares point edits", async () => {
  const states = ["UNVERIFIED", "SPEC_LOCKED", "VERIFIED", "STALE_OR_FAILED"];
  const fidelity_refs = states.map((ui_state, i) => ({ claim_id: "c" + i, ui_state, reason_code: "reason_" + i }));
  const p = demoProject("m2n2");
  const project = { ...p, id: "paper", revision: 7, map: { ...p.map, fidelity_refs,
    simulation_spec: { origin: "paper_method", widgets: [{ type: "slider", id: "alpha" }] } } };
  const record = {
    claim_id: "c0", hyperparameters: ["inferred_default","missing_unreported"],
    discrepancies: { entries: [{ id: "d1", topic: "Rate", resolution: "unresolved", paper_claim: "1", repo_behavior: "2" }] },
  };
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [project] };
      case "inspect": return project;
      case "fidelity_get": return request.claim_id ? { record } : { fidelity_refs };
      case "sessions": return { sessions: [] };
      default: return {};
    }
  });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  await screen.findByText("SPEC_LOCKED");
  for (const state of states) expect(screen.getByText(state)).toBeTruthy();
  expect(screen.getByText("paper_method")).toBeTruthy();
  fireEvent.click(screen.getByText("reason_0").closest("summary")!);
  expect(await screen.findByText("DiscrepancyLedger")).toBeTruthy();
  expect(screen.getByText("missing_unreported").tagName).toBe("MARK");
  expect(screen.getByText("inferred_default").tagName).toBe("MARK");
  fireEvent.click(screen.getAllByRole("button", { name: "Suggest edit" })[0]);
  expect(screen.getByDisplayValue("c0 · MathAnchor")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Proposed change for agent"), { target: { value: "Review" } });
  fireEvent.click(screen.getByRole("button", { name: "Save proposal" }));
  expect(await screen.findByText("Proposal saved")).toBeTruthy();
  expect(invoke).toHaveBeenCalledWith("research_map", {
    project: "paper", request: { action: "revision_propose", expected_revision: 7, payload: { target: "c0 · MathAnchor", note: "Review" } },
  });
  expect(screen.getByRole("button", { name: "repo_canonical" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "paper_literal" }));
  await waitFor(() => expect(invoke).toHaveBeenCalledWith("research_map", {
    project: "paper", request: { action: "discrepancy_resolve", claim_id: "c0", discrepancy_id: "d1", resolution: "paper_literal" },
  }));
});

it("renders Python simulation tables and series without requiring a prediction", async () => {
  const run = vi.fn().mockResolvedValue({
    origin: "user_variant", tables: [[{ label: "A", value: 0.75 }]],
    chart_series: [{ labels: ["A"], values: [0.75] }], symbol_code_map: {},
  });
  render(<LanguageProvider><ExperimentRenderer spec={{
    origin: "paper_method", prediction_prompt: "Most likely?", symbol_code_map: { s: "scores" },
    widgets: [{ kind: "slider", param: "alpha", min: 1, max: 5 }, "table", { widget: "bar_chart" }, "symbol_table"],
  }} onSimulate={run} /></LanguageProvider>);
  fireEvent.change(screen.getByRole("slider"), { target: { value: "2" } });
  fireEvent.click(screen.getByRole("button", { name: "Simulate" }));
  expect(await screen.findByText("user_variant")).toBeTruthy();
  expect(run).toHaveBeenCalledWith({ alpha: 2 });
  expect(screen.getByText("scores")).toBeTruthy();
  expect(screen.getByText("0.75", { selector: "td" })).toBeTruthy();
  expect(screen.getByRole("img")).toBeTruthy();
});

it("renders Phase 3 atomic approval, Phase 4 smoke-gated handoff, and background math verification", async () => {
  const p = { ...demoProject("m2n2"), id: "paper-p5", revision: 3 };
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [p] };
      case "inspect": return p;
      case "sessions": return { sessions: [] };
      case "compile_get": return {
        artifacts: [{ artifact_id: "art-1", state: "awaiting_approval", bundle_sha256: "deadbeef".repeat(8) }],
      };
      case "negative_result_list": return {
        negative_results: [{ id: "neg-1", summary: "Trial dominated", reason_code: "dominated_candidate" }],
      };
      case "formal_status": return {
        formal_runtimes: {
          sympy: { available: true, status: "available" },
          z3: { available: false, status: "unavailable" },
          lean: { available: false, status: "unavailable" },
        },
      };
      case "proof_list": return {
        proofs: [{
          id: "proof-1",
          engine: "lean4",
          theorem_name: "m2n2_conservation",
          proof_status: "proved",
          numeric_domain_scope: "THEOREM_REAL_MODEL_ONLY",
          implementation_binding: { binding_status: "STALE_OR_FAILED" },
          broker_signature: { key_id: "abc123def456" },
        }],
      };
      case "approve_bundle": return { state: "approved" };
      case "verify_run": return {
        verified: true,
        reason_code: "verified_with_broker_receipt",
        math_verification: { tier: "formal_proved", status: "verified" },
      };
      case "studio_handoff": return { target: "kaggle" };
      default: return {};
    }
  });

  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));

  const p3 = (await screen.findByText("Atomic Approval & Sandbox (Phase 3)")).closest("details")!;
  p3.open = true;
  fireEvent(p3, new Event("toggle"));
  expect(await screen.findByText("awaiting_approval")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Approve & Run in Sandbox" }));
  expect(await screen.findByText("Verified in sandbox")).toBeTruthy();

  const p4 = screen.getByText("Hypotheses, Negative Results & Studio (Phase 4)").closest("details")!;
  p4.open = true;
  fireEvent(p4, new Event("toggle"));
  expect(await screen.findByText("dominated_candidate")).toBeTruthy();
  const handoffBtn = screen.getByRole("button", { name: "Send to Model Studio / Cloud GPU" }) as HTMLButtonElement;
  expect(handoffBtn.disabled).toBe(true);
  fireEvent.click(screen.getByLabelText("4 pre-GPU smoke checks passed"));
  expect(handoffBtn.disabled).toBe(false);
  fireEvent.change(screen.getByLabelText("Target GPU"), { target: { value: "kaggle" } });
  fireEvent.click(handoffBtn);
  expect(await screen.findByText("Handoff spec created for kaggle")).toBeTruthy();

  expect(within(p3).getByText("formal_proved · verified")).toBeTruthy();
  expect(within(p3).getByText("Background Math Verification")).toBeTruthy();
  expect(within(p3).getByText("Exact Oracle (Stdlib)")).toBeTruthy();
  expect(await within(p3).findByText(/1 signed ProofReceipt/)).toBeTruthy();
  expect(within(p3).getByText("SymPy")).toBeTruthy();
  expect(screen.queryByText(/Phase 5/)).toBeNull();
  expect(screen.queryByLabelText(/Enable formal verification/)).toBeNull();
});

it("renders math formulas cleanly without dumping raw JSON keys like entries", async () => {
  const p = demoProject("m2n2");
  const project = {
    ...p,
    id: "rag-math",
    revision: 3,
    map: {
      ...p.map,
      schema_version: "2.0",
      executable: false,
      fidelity_refs: [
        { claim_id: "claim-routing", ui_state: "UNVERIFIED", reason_code: "unresolved_discrepancy" },
        { claim_id: "review", ui_state: "UNVERIFIED", reason_code: "unparsed_math_anchor" },
      ],
    },
  };
  const record = {
    claim_id: "claim-routing",
    math_anchors: [
      {
        id: "eq-22",
        kind: "equation",
        raw_tex: "\\alpha_i = a \\cdot \\frac{1}{|K|} + \\lambda \\sum_{d} s(d,q)",
        normalized_text: "alpha_i = a * (1 / |K|) + lambda sum_d s(d, q)",
        math_fidelity: "text_only",
        evidence_ids: ["ev-p8-eq22"],
      },
    ],
    hyperparameters: {
      entries: [
        { name: "a", value: 0.5, provenance: "inferred_default", notes: "Default mix weight" },
        { name: "temperature", value: 1.0, provenance: "paper_explicit", notes: "Softmax scale" },
      ],
    },
    assumptions: {
      entries: [{ id: "asm-1", statement: "Non-empty keywords", status: "supported" }],
    },
    discrepancies: { entries: [] },
  };
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [project] };
      case "inspect": return project;
      case "sessions": return { sessions: [] };
      case "compile_get": return { artifacts: [] };
      case "fidelity_get": return { record };
      default: return {};
    }
  });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  const summaries = await screen.findAllByText(/Claim details/);
  expect(summaries[0].textContent).toContain("claim-routing");
  expect(summaries[1].textContent).toContain("review");
  fireEvent.click(summaries[0]);
  expect(await screen.findByText("ev-p8-eq22")).toBeTruthy();
  expect(screen.queryByText("entries")).toBeNull();
  const mathEl = document.querySelector(".paper2exec-math");
  expect(mathEl?.textContent).toContain("α");
  expect(mathEl?.textContent).toContain("λ");
  expect(mathEl?.textContent).toContain("∑");
  expect(document.querySelector(".math-frac")).not.toBeNull();
  expect(screen.getByText("inferred_default").tagName).toBe("MARK");
  expect(screen.getByText("paper_explicit").classList.contains("paper2exec-badge-good")).toBe(true);
});

it("auto-collapses the bulky agent setup panel once an agent is connected in an open project", async () => {
  const p = { ...demoProject("m2n2"), id: "connected-proj", revision: 2, map: { ...demoProject("m2n2").map, schema_version: "2.0" } };
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [p] };
      case "inspect": return p;
      case "sessions": return { sessions: [{ session_id: "s1", agent_name: "Fairy-CLI", client_kind: "cli", status: "active", stale: false }] };
      case "compile_get": return { artifacts: [] };
      default: return {};
    }
  });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  expect(await screen.findByText("Connected CLI · Fairy-CLI")).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Connect an Agent (MCP or CLI)" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Setup" }));
  expect(await screen.findByRole("heading", { name: "Connect an Agent (MCP or CLI)" })).toBeTruthy();
});

it("refreshes Phase 3 artifacts after verify failure and allows re-running approved bundles", async () => {
  const p = { ...demoProject("m2n2"), id: "p3-refresh", revision: 4, map: { ...demoProject("m2n2").map, schema_version: "2.0" } };
  let state = "awaiting_approval";
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [p] };
      case "inspect": return p;
      case "sessions": return { sessions: [] };
      case "compile_get": return {
        artifacts: [{ artifact_id: "modular-rag-router", state, bundle_sha256: "11011c88".repeat(8) }],
      };
      case "approve_bundle":
        state = "approved";
        return { state };
      case "verify_run":
        return {
          verified: false,
          reason_code: "verification_checks_failed",
          parsed_output: { checks: { bounds_check: "missing" } },
        };
      default: return {};
    }
  });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  expect(await screen.findByText("awaiting_approval")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Approve & Run in Sandbox" }));
  expect(await screen.findByText(/required_checks were missing or failed/)).toBeTruthy();
  expect(await screen.findByText("approved")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Run in Sandbox" })).toBeTruthy();
  expect(screen.getByText("bounds_check: missing")).toBeTruthy();
});

it("reconnects an idle session in one click via session_heartbeat and collapses to green pill", async () => {
  const p = { ...demoProject("m2n2"), id: "p-reconnect", revision: 3, map: { ...demoProject("m2n2").map, schema_version: "2.0" } };
  let stale = true;
  invoke.mockImplementation(async (_, { request }) => {
    switch (request.action) {
      case "list": return { projects: [p] };
      case "inspect": return p;
      case "compile_get": return { artifacts: [] };
      case "sessions":
        return {
          sessions: [{
            session_id: "sess-123",
            agent_name: "Fairy-CLI",
            client_kind: "cli",
            project_id: "p-reconnect",
            status: "active",
            current_action: "verified_ready",
            stale,
          }],
        };
      case "session_heartbeat":
        stale = false;
        return {
          session_id: request.session_id,
          agent_name: "Fairy-CLI",
          client_kind: "cli",
          project_id: "p-reconnect",
          status: request.status,
          current_action: request.current_action,
          stale: false,
        };
      default: return {};
    }
  });
  render(<LanguageProvider><ResearchLabPage ready /></LanguageProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  await screen.findByRole("button", { name: /Back to import/ });
  const btn = await screen.findByRole("button", { name: "Reconnect" });
  fireEvent.click(btn);
  await waitFor(() => expect(invoke).toHaveBeenCalledWith("research_map", {
    project: "p-reconnect",
    request: {
      action: "session_heartbeat",
      session_id: "sess-123",
      status: "active",
      current_action: "verified_ready",
    },
  }));
  expect(await screen.findByText(/Connected CLI · Fairy-CLI/)).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Connect an Agent (MCP or CLI)" })).toBeNull();
});
