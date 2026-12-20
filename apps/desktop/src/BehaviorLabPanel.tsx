import type { BehaviorReplayResult } from "./desktopIpc";
import { translationCatalogs } from "./i18n";
import { createContext, useContext, useId, useState } from "react";

type Split = "train" | "holdout";
type Capture = { prompt: string; bad_output: string; split: Split };
type Failure = Capture & {
  case_id: string;
  status: "pending" | "approved" | "rejected";
  corrected_output?: string | null;
  redaction_count: number;
};
type Diff = {
  case_id: string;
  outcome: "fixed" | "still_failing" | "regressed" | "still_passing";
  baseline: { output: string };
  candidate: { output: string };
};

export interface BehaviorLabPanelProps {
  language: "en" | "vi";
  cases: Failure[];
  diffs?: Diff[];
  busy?: boolean;
  error?: string;
  onSendToSurgery?: (summary: { caseCount: number; failureCluster: string }) => void;
  onCapture: (item: Capture) => void;
  onImport: (file: File, split: Split) => void;
  onReview: (id: string, status: Failure["status"], correction?: string) => void;
  onConfigChange?: () => void;
  recommendation?: BehaviorReplayResult["recommendation"];
  onReplay: (
    config: { system_prompt: string; temperature: number; top_p: number } & Record<string, unknown>,
    baseline?: Record<string, unknown>,
  ) => void;
  /** Invoke build_dataset on the full workspace, including reserved holdouts. */
  onBuildDataset: (format: "sft" | "preference") => void;
}

export const SurgeryNavigation = createContext<BehaviorLabPanelProps["onSendToSurgery"]>(undefined);

const copy = {
  en: {
    title: "Behavior Lab", capture: "Capture failure", prompt: "Prompt", bad: "Failed response",
    split: "Split", train: "Training", holdout: "Holdout", file: "Transcript (JSON or JSONL)",
    import: "Import and redact", review: "Review cases", redacted: "Fields redacted",
    correction: "Corrected response", approve: "Approve", undo: "Revoke approval",
    pending: "Pending", approved: "Approved", rejected: "Rejected", system: "Candidate system prompt",
    check: "Check config before training", systemLabel: "System prompt", template: "Chat template",
    context: "Context", tools: "Tool config", preview: "Preview uses saved responses. No model is run.",
    sufficient: "Config fix sufficient for these cases. No training suggested.",
    consider: "Review replay results before considering training.",
    temperature: "Temperature", topP: "Top P", replay: "Preview replay", baseline: "Baseline",
    candidate: "Candidate", outcome: "Result", fixed: "Fixed", still_failing: "Still failing",
    regressed: "Regressed", still_passing: "Still passing", format: "Dataset format",
    preference: "Preference pairs", build: "Export dataset",
    guard: "Only approved training corrections are exported. Holdout overlap blocks export.",
    overlap: "Training and holdout prompts overlap.", missing: "Each approved training case needs a different response.",
  },
  vi: {
    title: "Phòng thử nghiệm hành vi", capture: "Ghi nhận lỗi", prompt: "Câu hỏi", bad: "Câu trả lời sai",
    split: "Tập dữ liệu", train: "Huấn luyện", holdout: "Kiểm tra riêng", file: "Hội thoại (JSON hoặc JSONL)",
    import: "Nhập và ẩn thông tin nhạy cảm", review: "Duyệt trường hợp", redacted: "Số trường đã ẩn thông tin",
    correction: "Câu trả lời đã sửa", approve: "Duyệt", undo: "Hủy duyệt",
    pending: "Chờ duyệt", approved: "Đã duyệt", rejected: "Đã từ chối", system: "Chỉ dẫn hệ thống mới",
    check: "Kiểm tra cấu hình trước khi huấn luyện", systemLabel: "Chỉ dẫn hệ thống", template: "Mẫu hội thoại",
    context: "Ngữ cảnh", tools: "Cấu hình công cụ", preview: "Bản xem trước dùng câu trả lời đã lưu, không chạy mô hình.",
    sufficient: "Sửa cấu hình đã đủ cho các trường hợp này. Không cần huấn luyện.",
    consider: "Xem lại kết quả trước khi cân nhắc huấn luyện.",
    temperature: "Độ ngẫu nhiên", topP: "Ngưỡng xác suất (Top P)", replay: "Xem kết quả thử lại",
    baseline: "Bản gốc", candidate: "Bản thử", outcome: "Kết quả", fixed: "Đã sửa",
    still_failing: "Vẫn lỗi", regressed: "Phát sinh lỗi", still_passing: "Vẫn đạt", format: "Định dạng dữ liệu",
    preference: "Cặp ưu tiên", build: "Xuất bộ dữ liệu",
    guard: "Chỉ xuất câu trả lời đã sửa và được duyệt để huấn luyện. Câu hỏi trùng với tập kiểm tra sẽ chặn xuất.",
    overlap: "Có câu hỏi trùng giữa tập huấn luyện và tập kiểm tra.",
    missing: "Mỗi mẫu huấn luyện đã duyệt cần có câu trả lời khác bản sai.",
  },
};

function promptKey(text: string) {
  return text.normalize("NFKC").trim().replace(/\s+/gu, " ").toLowerCase();
}

export function BehaviorLabPanel(props: BehaviorLabPanelProps) {
  const { language, cases, diffs = [] } = props;
  const navigate = useContext(SurgeryNavigation);
  const send = props.onSendToSurgery ?? navigate;
  const t = copy[language];
  const dimensions = [
    ["system_prompt", t.systemLabel], ["chat_template", t.template],
    ["context", t.context], ["tools", t.tools],
  ] as const;
  const headings = translationCatalogs()[language];
  const title = useId();
  const [split, setSplit] = useState<Split>("train");
  const [file, setFile] = useState<File>();
  const [format, setFormat] = useState<"sft" | "preference">("sft");
  const train = cases.filter(c => c.split === "train");
  const approved = train.filter(c => c.status === "approved");
  const reserved = new Set(cases.filter(c => c.split === "holdout").map(c => promptKey(c.prompt)));
  const overlap = train.some(c => reserved.has(promptKey(c.prompt)));
  const missing = approved.some(c => !c.corrected_output?.trim() || c.corrected_output.trim() === c.bad_output.trim());
  const prompts = new Map(cases.map(c => [c.case_id, c.prompt]));

  return <section lang={language} aria-labelledby={title} aria-busy={props.busy}>
    <h2 id={title}>{t.title}</h2>
    {props.error && <p role="alert" className="action-error">{props.error}</p>}
    <fieldset disabled={props.busy} className="ft-layout" style={{ border: 0, minWidth: 0, padding: 0 }}>
      <div className="ft-card">
        <h3 className="ft-card-head">{headings["eval.behaviorCapture"]}</h3>
        <label className="studio-field">{t.split}
          <select value={split} onChange={e => setSplit(e.target.value as Split)}>
            <option value="train">{t.train}</option><option value="holdout">{t.holdout}</option>
          </select>
        </label>
        <form className="studio-stack" onSubmit={e => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          const prompt = String(data.get("prompt"));
          if (prompt.trim()) props.onCapture({ prompt, bad_output: String(data.get("bad")), split });
        }}>
          <div className="ft-grid-2 ft-surface-box">
            <label className="studio-field">{t.prompt}<textarea name="prompt" required /></label>
            <label className="studio-field">{t.bad}<textarea name="bad" /></label>
          </div>
          <div className="d5-actions">
            <button className="primary-action" type="submit">{t.capture}</button>
          </div>
        </form>
        <label className="studio-field ft-surface-box">{t.file}
          <input type="file" accept=".json,.jsonl" onChange={e => setFile(e.target.files?.[0])} />
        </label>
        <div className="d5-actions">
          <button className="secondary-action" type="button" disabled={!file} onClick={() => file && props.onImport(file, split)}>{t.import}</button>
        </div>
      </div>
      <div className="ft-card">
        <h3 className="ft-card-head">{t.review} ({cases.length})</h3>
        <p role="status">{t.redacted}: {cases.reduce((n, c) => n + c.redaction_count, 0)}</p>
        {cases.map(c => <details className="ft-surface-box" key={c.case_id} style={{ overflowWrap: "anywhere" }}>
          <summary>{t[c.split]} · {t[c.status]} · {c.prompt}</summary>
          <p style={{ whiteSpace: "pre-wrap" }}>{t.bad}: {c.bad_output}</p>
          <p>{t.redacted}: {c.redaction_count}</p>
          <form onSubmit={e => {
            e.preventDefault();
            const answer = String(new FormData(e.currentTarget).get("answer"));
            if (answer.trim() && answer.trim() !== c.bad_output.trim()) props.onReview(c.case_id, "approved", answer);
          }}>
            <label className="studio-field">{t.correction}
              <textarea key={c.corrected_output} name="answer" defaultValue={c.corrected_output ?? ""}
                readOnly={c.status === "approved"} required />
            </label>
            <div className="d5-actions">
              {c.status === "approved"
                ? <button className="secondary-action" type="button" onClick={() => props.onReview(c.case_id, "pending")}>{t.undo}</button>
                : <button className="primary-action" type="submit">{t.approve}</button>}
            </div>
          </form>
        </details>)}
      </div>
      <div className="ft-card">
        <h3 className="ft-card-head">{headings["eval.behaviorReplay"]}</h3>
        <form className="studio-stack" onChange={props.onConfigChange} onSubmit={e => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          const baseline: Record<string, string> = {};
          const candidate: Record<string, string> = {};
          for (const [key] of dimensions) {
            const before = String(data.get("baseline-" + key));
            const after = String(data.get("candidate-" + key));
            if (before) baseline[key] = before;
            if (before || after) candidate[key] = after;
          }
          const config = { system_prompt: "", ...candidate, temperature: Number(data.get("temp")),
            top_p: Number(data.get("topP")) };
          if (Object.keys(baseline).length) props.onReplay(config, baseline);
          else props.onReplay(config);
        }}>
          <fieldset className="ft-surface-box">
            <legend>{t.check}</legend>
            <div className="ft-grid-2">
              {(["baseline", "candidate"] as const).map(side => (
                <div key={side} className="studio-stack">
                  <strong>{t[side]}</strong>
                  {dimensions.map(([key, label]) => (
                    <label key={key} className="studio-field">{label}
                      <textarea rows={1} name={side + "-" + key}
                        aria-label={side === "candidate" && key === "system_prompt" ? t.system : t[side] + " " + label} />
                    </label>
                  ))}
                </div>
              ))}
            </div>
            <small>{t.preview}</small>
          </fieldset>
          <div className="ft-grid-2 ft-surface-box">
            <label className="studio-field">{t.temperature}<input name="temp" type="number" min="0" step="any" defaultValue="0" required /></label>
            <label className="studio-field">{t.topP}<input name="topP" type="number" min="0" max="1" step="any" defaultValue="1" required /></label>
          </div>
          <div className="d5-actions">
            <button className="primary-action" disabled={!cases.length} type="submit">{t.replay}</button>
          </div>
        </form>
        {props.recommendation && (
          <div role="status" className="ft-surface-box">
            <strong>{props.recommendation.action === "config_fix_sufficient" ? t.sufficient : t.consider}</strong>
          </div>
        )}
        {!!diffs.length && <div className="eval-batch-table-wrap d5-table-wrap">
          <table className="eval-batch-table" aria-label={t.replay}>
            <thead><tr>{[t.prompt, t.baseline, t.candidate, t.outcome].map(h => <th scope="col" key={h}>{h}</th>)}</tr></thead>
            <tbody>{diffs.map(d => <tr key={d.case_id}>
              <th scope="row">{prompts.get(d.case_id) ?? d.case_id}</th>
              <td>{d.baseline.output}</td><td>{d.candidate.output}</td><td>{t[d.outcome]}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </div>
      <div className="ft-card">
        <h3 className="ft-card-head">{headings["eval.behaviorBuild"]}</h3>
        <p>{t.guard}</p>
        {(overlap || missing) && <p role="alert">{overlap ? t.overlap : t.missing}</p>}
        <label className="studio-field">{t.format}
          <select value={format} onChange={e => setFormat(e.target.value as typeof format)}>
            <option value="sft">SFT</option><option value="preference">{t.preference}</option>
          </select>
        </label>
        <div className="d5-actions">
          <button className="primary-action" type="button" disabled={!approved.length || overlap || missing}
            onClick={() => props.onBuildDataset(format)}>{t.build}</button>
          {send && <button className="secondary-action" type="button" disabled={!approved.length || overlap || missing}
            onClick={() => send({ caseCount: approved.length, failureCluster: "approved_training_failures" })}>
            {language === "vi" ? "Gửi đến Phẫu thuật trọng số" : "Send to Weight Surgery"}
          </button>}
        </div>
      </div>
    </fieldset>
  </section>;
}
