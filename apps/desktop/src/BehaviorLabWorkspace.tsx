import { useCallback, useEffect, useState } from "react";
import { BehaviorLabPanel, type BehaviorLabPanelProps } from "./BehaviorLabPanel";
import { consumeBehaviorFlag, usePendingBehaviorFlag } from "./behaviorFlagStore";
import {
  desktopIpc,
  type BehaviorCaseRecord,
  type BehaviorReplayDiff,
} from "./desktopIpc";
import { useI18n } from "./i18n";
import type { WorkspaceResult } from "./desktopIpc";
import { pushToast } from "./workbenchBus";

export interface BehaviorLabWorkspaceProps {
  workspace?: WorkspaceResult;
  clearNonce?: number;
}

type Split = "train" | "holdout";
type PanelCase = BehaviorLabPanelProps["cases"][number];
type PanelDiff = NonNullable<BehaviorLabPanelProps["diffs"]>[number];

const copy = {
  en: {
    flaggedTitle: "Flagged response from Local Chat",
    flaggedTask: "Task",
    flaggedExpected: "Expected outcome",
    flaggedSha: "Model SHA-256",
    flaggedModel: "Model",
    flaggedContext: "Included prior turns",
    flaggedSave: "Save flagged failure",
    flaggedDismiss: "Dismiss",
    flaggedSplit: "Target split",
    train: "Training",
    holdout: "Holdout",
    exported: "Dataset exported",
    noDevCases: "Add at least one training/dev case before running replay.",
    importEmpty: "No valid user/assistant pairs found in the selected file.",
    revokeUnsupported: "Approval revocation requires the offline CLI store; create a new case or edit before approving.",
  },
  vi: {
    flaggedTitle: "Phản hồi được gắn cờ từ Chat trên máy",
    flaggedTask: "Nhiệm vụ",
    flaggedExpected: "Kết quả mong muốn",
    flaggedSha: "Mã băm mô hình",
    flaggedModel: "Mô hình",
    flaggedContext: "Số lượt hội thoại trước đi kèm",
    flaggedSave: "Lưu mẫu lỗi đã gắn cờ",
    flaggedDismiss: "Bỏ qua",
    flaggedSplit: "Tập mục tiêu",
    train: "Huấn luyện",
    holdout: "Kiểm tra riêng",
    exported: "Đã xuất bộ dữ liệu",
    noDevCases: "Cần ít nhất một mẫu huấn luyện/dev trước khi chạy thử lại.",
    importEmpty: "Không tìm thấy cặp câu hỏi/trả lời hợp lệ trong tệp đã chọn.",
    revokeUnsupported: "Hủy duyệt chưa được hỗ trợ trực tiếp; hãy tạo mẫu mới hoặc chỉnh sửa trước khi duyệt.",
  },
};

function toPanelCase(record: BehaviorCaseRecord): PanelCase {
  return {
    case_id: record.case_id,
    prompt: record.prompt,
    bad_output: record.bad_output,
    split: record.split,
    status: record.status,
    corrected_output: record.corrected_output ?? null,
    redaction_count: record.redaction_count ?? 0,
  };
}

function toPanelDiff(diff: BehaviorReplayDiff): PanelDiff {
  return {
    case_id: diff.case_id,
    outcome: diff.outcome,
    baseline: { output: diff.baseline?.output ?? "" },
    candidate: { output: diff.candidate?.output ?? "" },
  };
}

function parseTranscriptItems(
  rawText: string,
): Array<{
  prompt: string;
  badOutput: string;
  modelId?: string;
  modelSha256?: string;
  runtimeAttestation?: Record<string, unknown>;
}> {
  const trimmed = rawText.trim();
  if (!trimmed) return [];
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    parsed = trimmed
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => JSON.parse(line));
  }
  const rows = Array.isArray(parsed) ? parsed : [parsed];
  if (rows.length > 0 && rows[0] && typeof rows[0] === "object" && "role" in rows[0]) {
    return extractFromRows([{ messages: rows }]);
  }
  return extractFromRows(rows);
}

function extractFromRows(rows: unknown[]): Array<{
  prompt: string;
  badOutput: string;
  modelId?: string;
  modelSha256?: string;
  runtimeAttestation?: Record<string, unknown>;
}> {
  const items: Array<{
    prompt: string;
    badOutput: string;
    modelId?: string;
    modelSha256?: string;
    runtimeAttestation?: Record<string, unknown>;
  }> = [];
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    const obj = row as Record<string, unknown>;
    const modelId = typeof obj.model_id === "string" ? obj.model_id : undefined;
    const modelSha256 = typeof obj.model_sha256 === "string" ? obj.model_sha256 : undefined;
    const runtimeAttestation =
      obj.runtime_attestation && typeof obj.runtime_attestation === "object" && !Array.isArray(obj.runtime_attestation)
        ? (obj.runtime_attestation as Record<string, unknown>)
        : undefined;
    if (Array.isArray(obj.messages)) {
      const msgs = obj.messages as Array<Record<string, unknown>>;
      for (let i = 0; i + 1 < msgs.length; i += 1) {
        const user = msgs[i];
        const reply = msgs[i + 1];
        if (user?.role === "user" && reply?.role === "assistant" && typeof user.content === "string") {
          items.push({
            prompt: user.content,
            badOutput: typeof reply.content === "string" ? reply.content : "",
            modelId,
            modelSha256,
            runtimeAttestation,
          });
        }
      }
      continue;
    }
    if (typeof obj.prompt === "string" && obj.prompt.trim()) {
      const badOutput =
        typeof obj.bad_output === "string"
          ? obj.bad_output
          : typeof obj.output === "string"
            ? obj.output
            : "";
      items.push({
        prompt: obj.prompt,
        badOutput,
        modelId,
        modelSha256,
        runtimeAttestation,
      });
    }
  }
  return items;
}

export function BehaviorLabWorkspace({ workspace, clearNonce = 0 }: BehaviorLabWorkspaceProps) {
  const { language, t } = useI18n();
  const labels = copy[language];
  const pendingFlag = usePendingBehaviorFlag();
  const [flagTask, setFlagTask] = useState(pendingFlag?.task ?? "");
  const [flagExpected, setFlagExpected] = useState(pendingFlag?.expectedOutput ?? "");
  useEffect(() => {
    setFlagTask(pendingFlag?.task ?? "");
    setFlagExpected(pendingFlag?.expectedOutput ?? "");
  }, [pendingFlag?.id]);
  const [cases, setCases] = useState<BehaviorCaseRecord[]>([]);
  const [replay, setReplay] = useState<Pick<BehaviorLabPanelProps, "diffs" | "recommendation">>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | undefined>();
  const [exportStatus, setExportStatus] = useState<string | null>(null);
  const [flagSplit, setFlagSplit] = useState<Split>("train");

  const workspaceReady = !workspace || workspace.state === "valid";

  const refreshCases = useCallback(async () => {
    if (!workspaceReady) return;
    try {
      const res = await desktopIpc.behaviorList();
      if (res && Array.isArray(res.cases)) {
        setCases(res.cases);
        setReplay({});
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    }
  }, [workspaceReady, t]);

  useEffect(() => {
    void refreshCases();
  }, [refreshCases]);

  useEffect(() => {
    if (clearNonce > 0) {
      setReplay({});
      setError(undefined);
      setExportStatus(null);
    }
  }, [clearNonce]);

  async function savePendingFlag() {
    if (!pendingFlag || busy) return;
    setBusy(true);
    setError(undefined);
    try {
      const attestation: Record<string, unknown> = {
        ...pendingFlag.runtimeAttestation,
        ...(pendingFlag.contextTurns?.length
          ? { context_turns: pendingFlag.contextTurns }
          : {}),
      };
      await desktopIpc.behaviorCapture({
        prompt: pendingFlag.prompt,
        ...(flagTask.trim() ? { task: flagTask.trim() } : {}),
        ...(flagExpected.trim() ? { expectedOutput: flagExpected.trim() } : {}),
        badOutput: pendingFlag.badOutput,
        source: "local_chat",
        split: flagSplit,
        modelId: pendingFlag.modelId,
        modelSha256: pendingFlag.modelSha256,
        runtimeAttestation: attestation,
      });
      consumeBehaviorFlag(pendingFlag.id);
      await refreshCases();
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  async function handleCapture(item: { prompt: string; bad_output: string; split: Split }) {
    setBusy(true);
    setError(undefined);
    try {
      await desktopIpc.behaviorCapture({
        prompt: item.prompt,
        badOutput: item.bad_output,
        split: item.split,
        source: "manual",
      });
      await refreshCases();
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  async function handleImport(file: File, split: Split) {
    setBusy(true);
    setError(undefined);
    try {
      const text = await file.text();
      const extracted = parseTranscriptItems(text);
      if (extracted.length === 0) {
        setError(labels.importEmpty);
        return;
      }
      for (const item of extracted) {
        await desktopIpc.behaviorCapture({
          prompt: item.prompt,
          badOutput: item.badOutput,
          split,
          source: "hermes_import",
          ...(item.modelId ? { modelId: item.modelId } : {}),
          ...(item.modelSha256 ? { modelSha256: item.modelSha256 } : {}),
          ...(item.runtimeAttestation ? { runtimeAttestation: item.runtimeAttestation } : {}),
        });
      }
      await refreshCases();
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  async function handleReview(
    id: string,
    status: BehaviorCaseRecord["status"],
    correction?: string,
  ) {
    if (status !== "approved") {
      setError(labels.revokeUnsupported);
      return;
    }
    setBusy(true);
    setError(undefined);
    try {
      await desktopIpc.behaviorApprove({
        caseId: id,
        ...(correction !== undefined ? { correctedOutput: correction } : {}),
      });
      await refreshCases();
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  async function handleReplay(candidateConfig: Record<string, unknown>, baselineConfig: Record<string, unknown> = {}) {
    setReplay({});
    const devCases = cases.filter((c) => c.split === "train");
    if (devCases.length === 0) {
      setError(labels.noDevCases);
      return;
    }
    setBusy(true);
    setError(undefined);
    try {
      const candidateOutputs: Record<string, string> = {};
      for (const c of devCases) {
        candidateOutputs[c.case_id] = c.corrected_output?.trim() ? c.corrected_output : c.bad_output;
      }
      const needsFallbackRubric = devCases.some((c) => !c.expected_rule);
      const res = await desktopIpc.behaviorReplay({
        candidateOutputs, baselineConfig, candidateConfig,
        ...(needsFallbackRubric ? { rubric: { kind: "min_length", threshold: 1 } } : {}),
      });
      setReplay({
        diffs: Array.isArray(res?.cases) ? res.cases.map(toPanelDiff) : [],
        recommendation: res?.recommendation,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  async function handleBuildDataset(format: "sft" | "preference") {
    setBusy(true);
    setError(undefined);
    setExportStatus(null);
    try {
      const res = await desktopIpc.behaviorExport({ format });
      const msg = `${labels.exported} (${res.count} · ${res.format}): ${res.path}`;
      setExportStatus(msg);
      pushToast({ kind: "success", title: labels.exported, detail: res.path });
    } catch (err) {
      setError(err instanceof Error ? err.message : t("common.error.action"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="studio-stack" data-testid="behavior-lab-workspace">
      {pendingFlag && (
        <section className="d5-panel studio-stack" aria-label={labels.flaggedTitle}>
          <div className="d5-toolbar">
            <h3>{labels.flaggedTitle}</h3>
            <button
              type="button"
              className="secondary-action"
              onClick={() => consumeBehaviorFlag(pendingFlag.id)}
              disabled={busy}
            >
              {labels.flaggedDismiss}
            </button>
          </div>
          <p>
            <strong>{labels.flaggedModel}:</strong> <code>{pendingFlag.modelId}</code>
          </p>
          <p>
            <strong>{labels.flaggedSha}:</strong> <code>{pendingFlag.modelSha256}</code>
          </p>
          <label>
            {labels.flaggedTask}
            <input value={flagTask}
              onChange={(e) => setFlagTask(e.currentTarget.value)} />
          </label>
          <label>
            {labels.flaggedExpected}
            <textarea value={flagExpected}
              onChange={(e) => setFlagExpected(e.currentTarget.value)} />
          </label>
          <p style={{ whiteSpace: "pre-wrap" }}>{pendingFlag.prompt}</p>
          <p style={{ whiteSpace: "pre-wrap" }}>{pendingFlag.badOutput}</p>
          {pendingFlag.contextTurns && pendingFlag.contextTurns.length > 0 && (
            <p className="d5-subcopy">
              {labels.flaggedContext}: {pendingFlag.contextTurns.length}
            </p>
          )}
          <label className="studio-field">
            <span>{labels.flaggedSplit}</span>
            <select
              value={flagSplit}
              onChange={(e) => setFlagSplit(e.currentTarget.value as Split)}
              disabled={busy}
            >
              <option value="train">{labels.train}</option>
              <option value="holdout">{labels.holdout}</option>
            </select>
          </label>
          <div className="d5-actions">
            <button
              type="button"
              className="primary-action"
              onClick={() => void savePendingFlag()}
              disabled={busy}
            >
              {labels.flaggedSave}
            </button>
          </div>
        </section>
      )}
      {exportStatus && (
        <p role="status" className="d5-subcopy">
          <code>{exportStatus}</code>
        </p>
      )}
      <BehaviorLabPanel
        language={language}
        cases={cases.map(toPanelCase)}
        {...replay}
        busy={busy}
        error={error}
        onCapture={(item) => void handleCapture(item)}
        onImport={(file, split) => void handleImport(file, split)}
        onReview={(id, status, correction) => void handleReview(id, status, correction)}
        onConfigChange={() => setReplay({})}
        onReplay={handleReplay}
        onBuildDataset={(format) => void handleBuildDataset(format)}
      />
    </div>
  );
}
