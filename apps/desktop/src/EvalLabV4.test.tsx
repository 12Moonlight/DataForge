import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EvalLabV4Panel, type EvalLabV4PanelProps } from "./EvalLabV4Panel";
import type { EvalResultsList, EvalSuiteResult, ExperimentDiffResult, StudioRun } from "./desktopIpc";
import { evalV4Strings } from "./evalV4Strings";
import { LanguageProvider, languageKey, useI18n } from "./i18n";

const { invokeMock } = vi.hoisted(() => ({ invokeMock: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));

const baseRun: StudioRun = {
  run_id: "run-base", kind: "finetune", status: "completed", execution_mode: "local",
  base_model: "model-base", runtime_spec: "cpu", created_at: "2026-12-06T00:00:00Z",
  updated_at: "2026-12-06T00:00:00Z", config_summary: {}, artifacts: {}, events: [], error: null,
};
const runs = [baseRun, { ...baseRun, run_id: "run-candidate", base_model: "model-candidate", runtime_spec: "gpu_t4" }];

const suite: EvalSuiteResult = {
  eval_id: "eval-1", suite_name: "Approval check", rubric_id: "rubric-1", run_id: null, adapter_path: null,
  overall_score: 75, pass_rate: 0.5, sample_count: 2, passed_count: 1, created_at: "2026-12-06T00:00:00Z",
  artifact_path: "/workspace/eval-1.json", samples: [
    { sample_id: "sample-pass", prompt: "Check status", output: "approved", reference: "approved", score: 100, passed: true,
      rule_scores: [{ rule_id: "policy", score: 100, passed: true }] },
    { sample_id: "sample-fail", prompt: "Check status", output: "denied", reference: "approved", score: 50, passed: false,
      rule_scores: [{ rule_id: "policy", score: 0, passed: false }] },
  ],
};

function panel(props: Partial<EvalLabV4PanelProps> = {}) {
  return <LanguageProvider><EvalLabV4Panel runs={runs} {...props} /></LanguageProvider>;
}

function confirmEvaluation(actionName = "Run Rubric Evaluation", confirmName = "Confirm") {
  fireEvent.click(screen.getByRole("button", { name: actionName }));
  const dialog = screen.getByRole("alertdialog", { name: actionName });
  fireEvent.click(within(dialog).getByRole("button", { name: confirmName }));
}

beforeEach(() => {
  const storage = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
  });
  invokeMock.mockReset();
  invokeMock.mockImplementation(async (command: string) => {
    if (command === "studio_eval_results_list") return { results: [] };
    throw new Error(`Unexpected command ${command}`);
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function LanguageToggle() {
  const { language, setLanguage, t } = useI18n();
  return <button type="button" onClick={() => setLanguage(language === "en" ? "vi" : "en")}>
    {t("statusbar.toggleLanguage")}
  </button>;
}

describe("EvalLabV4Panel", () => {
  it.each(["unsupported locale", "blocked storage"])("falls back to English with %s and keeps edits on language changes", async (scenario) => {
    if (scenario === "blocked storage") {
      const blocked = () => { throw new Error("Storage denied"); };
      vi.stubGlobal("localStorage", { getItem: blocked, setItem: blocked });
    } else {
      window.localStorage.setItem(languageKey, "fr");
    }
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? suite : { results: [] });
    render(<LanguageProvider><LanguageToggle /><EvalLabV4Panel runs={runs} /></LanguageProvider>);

    await screen.findByText("No saved evaluations.");
    expect(document.documentElement.lang).toBe("en");
    fireEvent.change(screen.getByLabelText("Rule type"), { target: { value: "max_wer" } });
    fireEvent.change(screen.getByLabelText("Maximum error rate (0–2)"), { target: { value: "0.3" } });
    const profile = screen.getByLabelText("Text normalization profile");
    expect(profile).toHaveDisplayValue("Legacy (legacy_v1)");
    fireEvent.change(profile, { target: { value: "vi_asr_v1" } });
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));

    expect(document.documentElement.lang).toBe("vi");
    if (scenario === "unsupported locale") expect(window.localStorage.getItem(languageKey)).toBe("vi");
    expect(screen.getByLabelText("Cách chuẩn hóa văn bản")).toHaveDisplayValue("ASR tiếng Việt (vi_asr_v1)");
    expect(screen.getByLabelText("Tỷ lệ lỗi tối đa (0–2)")).toHaveValue(0.3);
    expect(screen.getByRole("option", { name: "Unicode nghiêm ngặt (strict_unicode_v1)" })).toHaveValue("strict_unicode_v1");

    fireEvent.click(screen.getByRole("button", { name: "Đổi ngôn ngữ" }));
    expect(document.documentElement.lang).toBe("en");
    expect(screen.getByLabelText("Text normalization profile")).toHaveDisplayValue("Vietnamese ASR (vi_asr_v1)");
    fireEvent.click(screen.getByRole("button", { name: evalV4Strings("en").loadTemplate }));
    confirmEvaluation();
    await screen.findByText("Overall score");
    expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", expect.objectContaining({
      rubric: expect.objectContaining({ rules: [expect.objectContaining({
        kind: "max_wer", threshold: 0.3, normalization_profile: "vi_asr_v1",
      })] }),
    }));
  });

  it("loads saved evaluations on mount and reveals the chosen result", async () => {
    invokeMock.mockResolvedValueOnce({ results: [suite] });
    render(panel());

    const saved = await screen.findByRole("button", { name: "Approval check · 75 / 100" });
    expect(invokeMock).toHaveBeenCalledWith("studio_eval_results_list", { limit: 20 });
    expect(saved).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(saved);
    expect(saved).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Overall score")).toHaveTextContent("75 / 100");
    expect(document.querySelector("time")).toHaveTextContent(new Date(suite.created_at).toLocaleString("en"));
    const sample = screen.getByText(/sample-pass · 100/);
    fireEvent.click(sample);
    expect(await within(sample.closest("details")!).findByRole("rowheader", { name: "policy" })).toBeVisible();
  });

  it("ignores a history response superseded by refresh", async () => {
    let finishOld!: (result: EvalResultsList) => void;
    invokeMock.mockReturnValueOnce(new Promise<EvalResultsList>((resolve) => { finishOld = resolve; }));
    invokeMock.mockResolvedValueOnce({ results: [{ ...suite, eval_id: "new", suite_name: "Latest suite" }] });
    render(panel());
    expect(await screen.findByRole("status")).toHaveTextContent("Loading saved evaluations");
    fireEvent.click(screen.getByRole("button", { name: "Refresh History" }));
    expect(await screen.findByRole("button", { name: /Latest suite/ })).toBeInTheDocument();
    await act(async () => { finishOld({ results: [suite] }); });
    expect(screen.getByRole("button", { name: /Latest suite/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approval check/ })).not.toBeInTheDocument();
    expect(invokeMock).toHaveBeenCalledTimes(2);
  });

  it("compares selected runs in baseline order and labels the metric directions", async () => {
    const diff: ExperimentDiffResult = {
      baseline_run_id: "run-candidate", run_ids: ["run-candidate", "run-base"], runs: [], summary: {},
      generated_at: "2026-12-06T00:00:00Z", deltas: [
        { metric: "accuracy", baseline_value: 50, candidate_value: 60, delta: 10, pct_delta: 20, direction: "improved" },
        { metric: "loss", baseline_value: 1, candidate_value: 1.5, delta: 0.5, pct_delta: 50, direction: "regressed" },
        { metric: "batch_size", baseline_value: 8, candidate_value: 8, delta: 0, pct_delta: 0, direction: "unchanged" },
        { metric: "duration", baseline_value: null, candidate_value: 5, delta: null, pct_delta: null, direction: "unknown" },
      ],
    };
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_diff_runs" ? diff : { results: [] });
    render(panel({ initialRunIds: ["run-candidate", "removed-run", "run-candidate"] }));
    const compare = screen.getByRole("button", { name: "Compare Runs" });
    expect(compare).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /run-candidate.*model-candidate.*gpu_t4.*Completed/ })).toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: /run-base/ }));
    fireEvent.click(compare);

    expect(invokeMock).toHaveBeenCalledWith("studio_eval_diff_runs", { runIds: ["run-candidate", "run-base"] });
    const table = within(await screen.findByRole("table", { name: "Experiment Diff" }));
    const accuracy = within(table.getByRole("row", { name: /accuracy/ }));
    expect(accuracy.getByRole("cell", { name: "50" })).toBeInTheDocument();
    expect(accuracy.getByRole("cell", { name: "60" })).toBeInTheDocument();
    expect(accuracy.getByRole("cell", { name: "10" })).toBeInTheDocument();
    expect(accuracy.getByRole("cell", { name: "20%" })).toBeInTheDocument();
    expect(accuracy.getByText("Improved")).toHaveClass("d5-state", "good");
    expect(table.getByText("Regressed")).toHaveClass("d5-state", "warn");
    expect(table.getByText("Unchanged")).toHaveClass("d5-state");
    expect(table.getByText("Unknown")).toHaveClass("d5-state", "severity-warning");
  });

  it("assigns deltas to each candidate in a three-run diff and localizes status and numbers", async () => {
    window.localStorage.setItem(languageKey, "vi");
    const copy = evalV4Strings("vi");
    const thirdRun = { ...baseRun, run_id: "run-third", status: "failed" };
    const runIds = [...runs, thirdRun].map(({ run_id }) => run_id);
    const accuracy = { metric: "accuracy", baseline_value: 50, candidate_value: 60.1234, delta: 10.1234,
      pct_delta: 20.2468, direction: "improved" } as const;
    const diff: ExperimentDiffResult = {
      baseline_run_id: runIds[0], run_ids: runIds, runs: [], generated_at: suite.created_at, deltas: [],
      summary: {
        eval_comparable: false, objective_mismatch: true,
        comparisons: [
          { candidate_run_id: runIds[1], deltas: [accuracy] },
          { candidate_run_id: runIds[2], deltas: [
            { ...accuracy, candidate_value: 45, delta: -5, pct_delta: -10, direction: "regressed" },
            { metric: "status", baseline_value: "completed", candidate_value: "failed", delta: null, pct_delta: null, direction: "unknown" },
          ] },
        ],
      },
    };
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_diff_runs" ? diff : { results: [] });
    render(panel({ runs: [...runs, thirdRun], initialRunIds: runIds }));
    expect(screen.getByRole("checkbox", { name: /run-third.*Thất bại/ })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: copy.compareRuns }));
    const table = await screen.findByRole("table", { name: copy.diffTitle });
    expect(table.parentElement).toHaveAttribute("tabindex", "0");
    expect(within(table).getByRole("columnheader", { name: copy.candidateRun })).toBeVisible();
    const first = within(within(table).getByRole("row", { name: /run-candidate accuracy/ }));
    const second = within(within(table).getByRole("row", { name: /run-third accuracy/ }));
    expect(first.getByRole("cell", { name: "10,12" })).toBeVisible();
    expect(first.getByRole("cell", { name: "20,25%" })).toBeVisible();
    expect(second.getByRole("cell", { name: "-5" })).toBeVisible();
    expect(within(within(table).getByRole("row", { name: /run-third status/ })).getByText("Thất bại")).toBeVisible();
    expect(screen.getByText(copy.evalNotComparable)).toBeVisible();
    expect(screen.getByText(copy.objectiveMismatch)).toBeVisible();
  });

  it.each([
    { language: "en", confirm: "Confirm", overall: "Overall score", passed: "Passed", failed: "Failed" },
    { language: "vi", confirm: "Xác nhận", overall: "Điểm tổng thể", passed: "Đạt", failed: "Không đạt" },
  ] as const)("runs a confirmed rubric and renders sample results in $language", async ({ language, confirm, overall, passed, failed }) => {
    window.localStorage.setItem(languageKey, language);
    const copy = evalV4Strings(language);
    const onEvalCompleted = vi.fn();
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? suite : { results: [] });
    render(panel({ onEvalCompleted }));

    expect(screen.getByLabelText(copy.suiteNameLabel)).toHaveValue(copy.suiteName);
    fireEvent.click(screen.getByRole("button", { name: copy.loadTemplate }));
    fireEvent.change(screen.getByLabelText(copy.runId), { target: { value: "run-base" } });
    fireEvent.click(screen.getByRole("button", { name: copy.runEval }));
    expect(invokeMock.mock.calls.some(([command]) => command === "studio_eval_run_rubric")).toBe(false);
    const dialog = screen.getByRole("alertdialog", { name: copy.runEval });
    fireEvent.click(within(dialog).getByRole("button", { name: confirm }));

    expect(await screen.findByText(overall)).toHaveTextContent("75 / 100");
    expect(screen.getByText(copy.passRate)).toHaveTextContent("50%");
    expect(screen.getByText(copy.passedCount)).toHaveTextContent("1 / 2");
    const passedSample = screen.getByText(/sample-pass · 100/);
    const failedSample = screen.getByText(/sample-fail · 50/);
    expect(within(passedSample).getByText(passed)).toBeVisible();
    expect(within(failedSample).getByText(failed)).toBeVisible();
    fireEvent.click(failedSample);
    const ruleTable = await within(failedSample.closest("details")!).findByRole("table", { name: copy.ruleScores });
    expect(within(ruleTable).getByRole("row", { name: new RegExp(`policy 0 ${failed}`) })).toBeVisible();
    expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", {
      rubric: { name: copy.suiteName, pass_threshold: 70, rules: [{
        rule_id: "rule-1", kind: "json_schema", weight: 1,
        schema: { type: "object", required: ["status"], properties: { status: { type: "string" } } },
      }] },
      runId: "run-base",
      samples: [
        { prompt: copy.samplePrompt, output: '{"status":"approved"}', reference: '{"status":"approved"}' },
        { prompt: copy.samplePrompt, output: "denied", reference: '{"status":"approved"}' },
      ],
    });
    expect(onEvalCompleted).toHaveBeenCalledExactlyOnceWith(suite);
    await waitFor(() => expect(invokeMock.mock.calls.filter(([command]) => command === "studio_eval_results_list")).toHaveLength(2));
  });

  it.each(["status, score", '["status", "score"]'])("validates and sends required JSON keys %s", async (target) => {
    const copy = evalV4Strings("en");
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? suite : { results: [] });
    render(panel());
    fireEvent.click(screen.getByRole("button", { name: copy.loadTemplate }));
    fireEvent.change(screen.getByLabelText(copy.ruleKind), { target: { value: "json_keys_present" } });
    expect(screen.queryByLabelText(copy.caseSensitive)).not.toBeInTheDocument();
    const input = screen.getByLabelText(copy.jsonKeysTarget);
    const run = screen.getByRole("button", { name: copy.runEval });
    const tooManyKeys = Array.from({ length: 129 }, (_, idx) => `k${idx}`).join(", ");
    const overlongKey = "k".repeat(257);
    for (const value of ["", " , ", "[", "[]", '["status", " "]', '["status", 1]', "status, status", '["dup", "dup"]', tooManyKeys, overlongKey, "bad\u0000key"]) {
      fireEvent.change(input, { target: { value } });
      fireEvent.click(run);
      expect(screen.getByRole("alert")).toHaveTextContent(copy.missingJsonKeysTarget);
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    }
    expect(invokeMock).not.toHaveBeenCalledWith("studio_eval_run_rubric", expect.anything());
    fireEvent.change(input, { target: { value: target } });
    fireEvent.click(run);
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", expect.objectContaining({
      rubric: expect.objectContaining({ rules: [{ rule_id: "rule-1", kind: "json_keys_present", weight: 1, target }] }),
    })));
  });

  it("sends edited rules, JSON Lines samples and an explicit adapter path", async () => {
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? suite : { results: [] });
    render(panel());
    fireEvent.change(screen.getByLabelText("Load a rubric preset"), { target: { value: "keywordPreset" } });
    const first = within(screen.getByRole("group", { name: "Rule 1" }));
    fireEvent.change(first.getByLabelText("Rule ID"), { target: { value: "policy" } });
    fireEvent.change(first.getByLabelText("Weight"), { target: { value: "2" } });
    fireEvent.change(first.getByLabelText("Target text or pattern"), { target: { value: "APPROVED" } });
    fireEvent.click(first.getByRole("checkbox", { name: "Case sensitive" }));
    fireEvent.click(screen.getByRole("button", { name: "Add Rule" }));
    const second = within(screen.getByRole("group", { name: "Rule 2" }));
    fireEvent.change(second.getByLabelText("Rule type"), { target: { value: "token_overlap" } });
    fireEvent.change(second.getByLabelText("Rule threshold"), { target: { value: "0.5" } });
    fireEvent.click(screen.getByRole("button", { name: "Add Rule" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Rule 3" })).getByRole("button", { name: "Remove Rule" }));
    fireEvent.change(screen.getByLabelText("Passing score (0–100)"), { target: { value: "85" } });
    fireEvent.change(screen.getByLabelText("Evaluation name (optional)"), { target: { value: " Custom suite " } });
    fireEvent.change(screen.getByLabelText("Studio run (optional)"), { target: { value: "run-base" } });
    fireEvent.change(screen.getByLabelText("Adapter path inside the workspace (optional)"), { target: { value: "studio/adapter" } });
    expect(screen.getByLabelText("Studio run (optional)")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("Samples (JSON or JSON Lines)"), {
      target: { value: '{"prompt":"One","output":"APPROVED"}\n{"sample_id":"2","prompt":"Two","output":"","reference":"APPROVED"}' },
    });
    confirmEvaluation();
    await screen.findByText("Overall score");
    expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", {
      rubric: { name: "Custom suite", pass_threshold: 85, rules: [
        { rule_id: "policy", kind: "contains", weight: 2, target: "APPROVED", case_sensitive: true },
        { rule_id: "rule-3", kind: "token_overlap", weight: 1, threshold: 0.5, case_sensitive: false },
      ] },
      adapterPath: "studio/adapter",
      samples: [{ prompt: "One", output: "APPROVED" }, { sample_id: "2", prompt: "Two", output: "", reference: "APPROVED" }],
    });
  });

  it("invalidates confirmation when the editor changes and reports malformed samples", async () => {
    render(panel());
    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    fireEvent.click(screen.getByRole("button", { name: "Run Rubric Evaluation" }));
    const dialog = screen.getByRole("alertdialog");
    expect(dialog).toHaveClass("confirm-panel");
    expect(dialog).toHaveAccessibleDescription(evalV4Strings("en").confirmEval);
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    expect(within(dialog).getByRole("button", { name: "Confirm" })).toHaveClass("secondary-action", "danger-button");
    fireEvent.change(screen.getByLabelText("Samples (JSON or JSON Lines)"), { target: { value: '[{"output":"invalid"}]' } });
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Run Rubric Evaluation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Each sample needs a non-empty prompt");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(invokeMock.mock.calls.some(([command]) => command === "studio_eval_run_rubric")).toBe(false);
  });

  it("returns focus on Escape without running the evaluation", () => {
    render(panel());
    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    const trigger = screen.getByRole("button", { name: "Run Rubric Evaluation" });
    fireEvent.click(trigger);
    fireEvent.keyDown(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }), { key: "Escape" });
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    expect(invokeMock).not.toHaveBeenCalledWith("studio_eval_run_rubric", expect.anything());
  });

  it.each([
    { value: '{"prompt":"Missing output"}', key: "invalidSamples" },
    { value: '{"prompt":"Invalid ID","output":"","sample_id":12}', key: "invalidSamples" },
    { value: JSON.stringify(Array.from({ length: 501 }, () => ({ prompt: "Test", output: "" }))), key: "tooManySamples" },
    { value: JSON.stringify(Array.from({ length: 5 }, () => ({ prompt: "Test", output: "é".repeat(55_000) }))), key: "payloadTooLarge" },
    { value: "", key: "missingTarget" },
  ] as const)("blocks invalid sample input before confirmation ($key)", ({ value, key }) => {
    const copy = evalV4Strings("en");
    render(panel());
    fireEvent.change(screen.getByLabelText(copy.samples), { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: copy.runEval }));
    expect(screen.getByRole("alert")).toHaveTextContent(copy[key]);
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalledWith("studio_eval_run_rubric", expect.anything());
  });

  it.each(["min_length", "max_length", "regex", "contains", "not_contains"])(
    "blocks an incomplete %s rule before confirmation", (kind) => {
      const copy = evalV4Strings("en");
      render(panel());
      fireEvent.change(screen.getByLabelText(copy.ruleKind), { target: { value: kind } });
      fireEvent.click(screen.getByRole("button", { name: copy.runEval }));
      expect(screen.getByRole("alert")).toHaveTextContent(
        kind.endsWith("_length") ? copy.missingLengthThreshold : copy.missingRuleTarget,
      );
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    },
  );

  it.each([" ", "NaN", "-1", "100.01"])("blocks the passing score %j", (value) => {
    const copy = evalV4Strings("en");
    render(panel());
    fireEvent.change(screen.getByLabelText(copy.passThreshold), { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: copy.runEval }));
    expect(screen.getByRole("alert")).toHaveTextContent(copy.invalidNumbers);
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("rejects more than 50 rubric rules before asking to confirm", () => {
    const copy = evalV4Strings("en");
    render(panel());
    const add = screen.getByRole("button", { name: copy.addRule });
    for (let count = 0; count < 50; count++) fireEvent.click(add);
    fireEvent.click(screen.getByRole("button", { name: copy.runEval }));
    expect(screen.getByRole("alert")).toHaveTextContent(copy.tooManyRules);
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("shows a truncated payload notice and defers reading rule details until expansion", async () => {
    const readDetail = vi.fn(() => "evidence");
    const result: EvalSuiteResult = { ...suite, samples_truncated: true, overall_score: 75.1234, samples: [
      { ...suite.samples[0], rule_scores: [{ rule_id: "policy", score: 99.87555, get evidence() { return readDetail(); } }] },
    ] };
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? result : { results: [] });
    render(panel());
    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    confirmEvaluation();
    expect(await screen.findByText(evalV4Strings("en").samplesTruncated)).toBeVisible();
    expect(screen.getByText("Overall score")).toHaveTextContent("75.12 / 100");
    expect(readDetail).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText(/sample-pass · 100/));
    expect(await screen.findByRole("cell", { name: /99.88/ })).toBeVisible();
    expect(readDetail).toHaveBeenCalled();
    readDetail.mockClear();
    fireEvent.change(screen.getByLabelText("Evaluation name (optional)"), { target: { value: "Other suite" } });
    expect(readDetail).not.toHaveBeenCalled();
  });

  it("refreshes history and keeps cleared in-flight outputs from reappearing", async () => {
    let finishEval!: (value: EvalSuiteResult) => void;
    invokeMock.mockImplementation(async (command: string) => {
      if (command === "studio_eval_run_rubric") return new Promise<EvalSuiteResult>((resolve) => { finishEval = resolve; });
      if (command === "studio_eval_diff_runs") return {
        baseline_run_id: baseRun.run_id, run_ids: runs.map((run) => run.run_id), deltas: [], summary: {},
      };
      return { results: [] };
    });
    const props = { initialRunIds: runs.map((run) => run.run_id) };
    const view = render(panel({ ...props, clearNonce: 0, evalHistoryNonce: 0 }));
    await screen.findByText("No saved evaluations.");
    fireEvent.click(screen.getByRole("button", { name: "Compare Runs" }));
    await screen.findByText(evalV4Strings("en").noDeltas);
    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    const samples = screen.getByLabelText<HTMLTextAreaElement>(evalV4Strings("en").samples);
    const input = samples.value;
    confirmEvaluation();
    view.rerender(panel({ ...props, clearNonce: 1, evalHistoryNonce: 1 }));
    await waitFor(() => expect(invokeMock.mock.calls.filter(([command]) => command === "studio_eval_results_list")).toHaveLength(2));
    expect(screen.queryByText(evalV4Strings("en").noDeltas)).not.toBeInTheDocument();
    await act(async () => finishEval(suite));
    expect(screen.queryByText("Overall score")).not.toBeInTheDocument();
    expect(samples).toHaveValue(input);
  });

  it("contains IPC rejections in accessible alerts", async () => {
    invokeMock.mockRejectedValue({ code: "DF618", message: "Saved outputs are missing." });
    const onEvalCompleted = vi.fn();
    render(panel({ initialRunIds: runs.map((run) => run.run_id), onEvalCompleted }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load saved evaluations. (DF618) Saved outputs are missing.");
    fireEvent.click(screen.getByRole("button", { name: "Compare Runs" }));
    expect(await screen.findByText("Could not compare the selected runs. (DF618) Saved outputs are missing.")).toHaveAttribute("role", "alert");
    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    confirmEvaluation();
    expect(await screen.findByText("Could not run the rubric evaluation. (DF618) Saved outputs are missing.")).toHaveAttribute("role", "alert");
    expect(onEvalCompleted).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Run Rubric Evaluation" })).toBeEnabled();
  });

  it("starts a Vietnamese tool call evaluation and displays latest and saved runtime evidence", async () => {
    const report = {
      requested_runtime: { backend_requested: "cuda" },
      effective_runtime: { backend_actual: "cpu", fallback_reason: "No GPU" },
      backend_fallback_detected: true,
    };
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric"
      ? { ...suite, runtime_attestation: report } : { results: [{ ...suite, provenance: { runtime_attestation: report } }] });
    render(panel({ runs: [] }));
    fireEvent.change(screen.getByLabelText("Load a rubric preset"), { target: { value: "viToolCallStarterPreset" } });
    expect(screen.getByLabelText("Rule type")).toHaveValue("tool_call_json_valid");
    expect((screen.getByLabelText("Samples (JSON or JSON Lines)") as HTMLTextAreaElement).value).toContain("Hà Nội");
    confirmEvaluation();
    expect(await screen.findByRole("alert")).toHaveTextContent("Runtime fallback detected · No GPU");
    fireEvent.click(await screen.findByRole("button", { name: "Approval check · 75 / 100" }));
    expect(screen.getAllByText("Backend cuda → cpu")).toHaveLength(2);
    expect(screen.getAllByRole("alert")).toHaveLength(2);
  });

  it("loads history and completes an inline evaluation with no Studio runs", async () => {
    let finishEval!: (result: EvalSuiteResult) => void;
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric"
      ? new Promise<EvalSuiteResult>((resolve) => { finishEval = resolve; }) : { results: [suite] });
    const onEvalCompleted = vi.fn();
    render(panel({ runs: [], onEvalCompleted }));
    expect(screen.getByText("No Studio runs are available.")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Experiment Diff" })).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Approval check · 75 / 100" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Load Sample Template" }));
    confirmEvaluation();
    expect(screen.getByRole("button", { name: "Running evaluation…" })).toBeDisabled();
    await act(async () => { finishEval(suite); });
    expect(onEvalCompleted).toHaveBeenCalledWith(suite);
    expect(invokeMock.mock.calls.filter(([command]) => command === "studio_eval_results_list")).toHaveLength(2);
  });

  it("skips child run metadata reads when parent props are stable", async () => {
    const readModel = vi.fn(() => "model-base");
    const observed = [{ ...baseRun, get base_model() { return readModel(); } }, runs[1]];
    const view = render(panel({ runs: observed }));
    await screen.findByText("No saved evaluations.");
    expect(readModel).toHaveBeenCalled();
    readModel.mockClear();
    view.rerender(panel({ runs: observed }));
    expect(readModel).not.toHaveBeenCalled();
    expect(invokeMock).toHaveBeenCalledTimes(1);
  });

  it("renders separated output_status counts, warnings, and accepts U+2028/U+2029 JSONL and missing output samples", async () => {
    const copy = evalV4Strings("en");
    const mixedSuite: EvalSuiteResult = {
      ...suite,
      overall_score: 60,
      pass_rate: 0.6,
      sample_count: 5,
      expected_count: 5,
      passed_count: 3,
      completed_count: 2,
      empty_output_count: 1,
      missing_count: 1,
      incomplete_count: 1,
      duplicate_count: 1,
      duplicate_sample_ids: ["ok-1"],
      samples: [
        { sample_id: "ok-1", prompt: "p1", output: "good", reference: "", score: 100, passed: true, output_status: "completed", rule_scores: [] },
        { sample_id: "empty-1", prompt: "p2", output: "", reference: "", score: 100, passed: true, output_status: "empty_output", rule_scores: [] },
        { sample_id: "miss-1", prompt: "p3", output: "", reference: "", score: 0, passed: false, output_status: "missing", rule_scores: [] },
        { sample_id: "inc-1", prompt: "p4", output: "half", reference: "", score: 0, passed: false, output_status: "incomplete", rule_scores: [] },
      ],
    };
    invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? mixedSuite : { results: [] });
    render(panel());

    const u2028Line = JSON.stringify({ sample_id: "ok-1", prompt: "Viết\u2028nhanh", output: "Tốt\u2029lắm" });
    const missingLine = JSON.stringify({ sample_id: "miss-1", prompt: "Missing case", output_status: "missing" });
    fireEvent.change(screen.getByLabelText(copy.samples), { target: { value: `${u2028Line}\n${missingLine}` } });
    confirmEvaluation();

    const summary = await screen.findByTestId("eval-output-status-summary");
    expect(within(summary).getByText(copy.outputStatusCompleted)).toHaveTextContent("2");
    expect(within(summary).getByText(copy.outputStatusEmpty)).toHaveTextContent("1");
    expect(within(summary).getByText(copy.outputStatusMissing)).toHaveTextContent("1");
    expect(within(summary).getByText(copy.outputStatusIncomplete)).toHaveTextContent("1");
    expect(within(summary).getByText(copy.duplicates)).toHaveTextContent("1");
    expect(screen.getByText(copy.incompleteRunWarning)).toBeVisible();
    expect(screen.getByText(copy.duplicateWarning)).toBeVisible();
    expect(within(screen.getByText(/miss-1 · 0/)).getByText(copy.outputStatusMissing)).toBeVisible();
    expect(within(screen.getByText(/empty-1 · 100/)).getByText(copy.outputStatusEmpty)).toBeVisible();

    expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", expect.objectContaining({
      samples: [
        { sample_id: "ok-1", prompt: "Viết\u2028nhanh", output: "Tốt\u2029lắm" },
        { sample_id: "miss-1", prompt: "Missing case", output_status: "missing" },
      ],
    }));
  });
});

it("submits tool rules and displays layer rates and sample failures", async () => {
  const copy = evalV4Strings("en");
  const kinds = ["tool_call_json_valid", "tool_call_abstain_correct", "tool_call_name_match", "tool_call_args_match"] as const;
  const result = { ...suite,
    tool_call_breakdown: { json_valid_rate: 1, abstain_rate: 0.75, name_match_rate: 0.5, args_match_rate: 0 },
    samples: [{ ...suite.samples[1], rule_scores: [{ kind: kinds[3], passed: false, reason: "wrong_value" }] }],
  };
  invokeMock.mockImplementation(async (command: string) => command === "studio_eval_run_rubric" ? result : { results: [] });
  render(panel());
  fireEvent.click(screen.getByRole("button", { name: copy.loadTemplate }));
  kinds.forEach((value, i) => {
    if (i) fireEvent.click(screen.getByRole("button", { name: copy.addRule }));
    fireEvent.change(screen.getAllByLabelText(copy.ruleKind)[i], { target: { value } });
  });
  const defaults = { expected_args: { city: "Huế" } };
  fireEvent.change(screen.getAllByLabelText(copy.toolDefaults)[3], { target: { value: JSON.stringify(defaults) } });
  confirmEvaluation();
  expect(await screen.findByText("wrong_value")).toBeVisible();
  expect(invokeMock).toHaveBeenCalledWith("studio_eval_run_rubric", expect.objectContaining({
    rubric: expect.objectContaining({ rules: kinds.map((kind, i) =>
      expect.objectContaining({ kind, schema: i === 3 ? defaults : {} })) }),
  }));
  kinds.forEach((kind, i) => {
    const card = screen.getAllByText(copy[kind]).find((element) => element.classList.contains("wvi-kpi-card"));
    expect(card).toHaveTextContent(["100%", "75%", "50%", "0%"][i]);
  });
});
