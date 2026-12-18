import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BehaviorLabPanel, type BehaviorLabPanelProps } from "./BehaviorLabPanel";

afterEach(cleanup);

const item = {
  case_id: "one", prompt: "Thủ đô?", bad_output: "Sai", split: "train", status: "pending", redaction_count: 2,
} as const;
const approved = { ...item, status: "approved", corrected_output: "Hà Nội" } as const;

function setup(overrides: Partial<BehaviorLabPanelProps> = {}) {
  const props: BehaviorLabPanelProps = {
    language: "en", cases: [item], onCapture: vi.fn(), onImport: vi.fn(),
    onReview: vi.fn(), onReplay: vi.fn(), onBuildDataset: vi.fn(), ...overrides,
  };
  const { rerender } = render(<BehaviorLabPanel {...props} />);
  return { props, update: (changes: Partial<BehaviorLabPanelProps>) =>
    rerender(<BehaviorLabPanel {...props} {...changes} />) };
}

function change(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

const button = (name: string) => screen.getByRole("button", { name });

describe("Behavior Lab", () => {
  it("tags a failure explicitly and retains drafts across languages", () => {
    const { props, update } = setup();
    expect(screen.getByRole("region", { name: "Behavior Lab" })).toBeInTheDocument();
    change("Split", "holdout");
    change("Prompt", "Câu hỏi mới");
    change("Failed response", "Lỗi");
    update({ language: "vi" });
    expect(screen.getByRole("region", { name: "Phòng thử nghiệm hành vi" })).toHaveAttribute("lang", "vi");
    expect(screen.getByLabelText("Câu hỏi")).toHaveValue("Câu hỏi mới");
    expect(props.onCapture).not.toHaveBeenCalled();
    fireEvent.click(button("Ghi nhận lỗi"));
    expect(props.onCapture).toHaveBeenCalledWith({ prompt: "Câu hỏi mới", bad_output: "Lỗi", split: "holdout" });
  });

  it("imports only on request and reports redacted fields", () => {
    const { props } = setup();
    expect(button("Import and redact")).toBeDisabled();
    const file = new File(["{}"], "transcript.jsonl");
    fireEvent.change(screen.getByLabelText("Transcript (JSON or JSONL)"), { target: { files: [file] } });
    expect(props.onImport).not.toHaveBeenCalled();
    fireEvent.click(button("Import and redact"));
    expect(props.onImport).toHaveBeenCalledWith(file, "train");
    expect(screen.getByRole("status")).toHaveTextContent("Fields redacted: 2");
  });

  it("approves corrections and allows revocation", () => {
    const { props, update } = setup();
    fireEvent.click(screen.getByText(/Pending · Thủ đô/));
    change("Corrected response", "Hà Nội");
    fireEvent.click(button("Approve"));
    expect(props.onReview).toHaveBeenCalledWith("one", "approved", "Hà Nội");
    update({ cases: [approved] });
    fireEvent.click(button("Revoke approval"));
    expect(props.onReview).toHaveBeenLastCalledWith("one", "pending");
  });

  it("previews config and renders localized per-case differences", () => {
    const { props, update } = setup({
      diffs: (["fixed", "still_failing", "regressed", "still_passing"] as const).map(outcome => ({
        case_id: outcome, outcome, baseline: { output: "old" }, candidate: { output: "new" },
      })),
    });
    change("Candidate system prompt", "Chỉ JSON");
    change("Top P", "0.8");
    expect(props.onReplay).not.toHaveBeenCalled();
    fireEvent.click(button("Preview replay"));
    expect(props.onReplay).toHaveBeenCalledWith({ system_prompt: "Chỉ JSON", temperature: 0, top_p: 0.8 });
    for (const label of ["Fixed", "Still failing", "Regressed", "Still passing"]) {
      expect(screen.getByRole("cell", { name: label })).toBeInTheDocument();
    }
    update({ language: "vi" });
    expect(screen.getByRole("table", { name: "Xem kết quả thử lại" })).toHaveTextContent("Phát sinh lỗi");
    expect(screen.getByText("Đã sửa")).toBeInTheDocument();
    expect(screen.getByText("Vẫn lỗi")).toBeInTheDocument();
  });

  it("blocks missing approvals, missing answers and normalized holdout overlap", () => {
    const { props, update } = setup();
    expect(button("Export dataset")).toBeDisabled();
    update({ cases: [{ ...item, status: "approved" }] });
    expect(button("Export dataset")).toBeDisabled();
    update({ cases: [approved, { ...item, case_id: "two", split: "holdout", prompt: " THỦ   ĐÔ? ".normalize("NFD") }] });
    expect(screen.getByRole("alert")).toHaveTextContent("overlap");
    fireEvent.click(button("Export dataset"));
    expect(props.onBuildDataset).not.toHaveBeenCalled();
    update({ cases: [approved], language: "vi" });
    change("Định dạng dữ liệu", "preference");
    fireEvent.click(button("Xuất bộ dữ liệu"));
    expect(props.onBuildDataset).toHaveBeenCalledWith("preference");
  });
});

it("sends only an approved training aggregate and blocks holdout overlap", () => {
  const send = vi.fn();
  const holdout = { ...approved, case_id: "private", split: "holdout" as const, prompt: "reserved" };
  const { update } = setup({ cases: [holdout], onSendToSurgery: send });
  const action = button("Send to Weight Surgery");
  expect(action).toBeDisabled();
  update({ cases: [approved, { ...item, case_id: "pending" }, holdout] });
  fireEvent.click(action);
  expect(send.mock.calls).toEqual([[{ caseCount: 1, failureCluster: "approved_training_failures" }]]);
  update({ cases: [approved, { ...holdout, prompt: approved.prompt }] });
  expect(action).toBeDisabled();
});
