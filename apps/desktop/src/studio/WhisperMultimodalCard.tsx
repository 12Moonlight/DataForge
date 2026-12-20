import { Suspense, lazy } from "react";
import { type StudioExecutionMode, type StudioRun } from "../desktopIpc";
import { useI18n } from "../i18n";

const VqaAudioWorkbench = lazy(() => import("../VqaAudioWorkbench").then((m) => ({ default: m.VqaAudioWorkbench })));

export interface WhisperMultimodalCardProps {
  whisperOpen: boolean;
  setWhisperOpen: (open: boolean) => void;
  whisperPanelId: string;
  mlxTraining: boolean;
  busy: boolean;
  gpuPowerOn: boolean;
  whisperBundle: string;
  setWhisperBundle: (value: string) => void;
  whisperModel: string;
  setWhisperModel: (value: string) => void;
  whisperLanguage: string;
  setWhisperLanguage: (value: string) => void;
  whisperTask: "transcribe" | "translate";
  setWhisperTask: (value: "transcribe" | "translate") => void;
  whisperDuration: string;
  setWhisperDuration: (value: string) => void;
  whisperLaunchDisabled: boolean;
  launchWhisper: () => void;
  executionMode: StudioExecutionMode;
  defaultSpec: string;
  announceTrainingRun: (run: StudioRun) => void;
}

export function WhisperMultimodalCard({
  whisperOpen,
  setWhisperOpen,
  whisperPanelId,
  mlxTraining,
  busy,
  gpuPowerOn,
  whisperBundle,
  setWhisperBundle,
  whisperModel,
  setWhisperModel,
  whisperLanguage,
  setWhisperLanguage,
  whisperTask,
  setWhisperTask,
  whisperDuration,
  setWhisperDuration,
  whisperLaunchDisabled,
  launchWhisper,
  executionMode,
  defaultSpec,
  announceTrainingRun,
}: WhisperMultimodalCardProps) {
  const { t } = useI18n();
  return (
    <section className="ft-card ft-multimodal-card">
      <h3 className="ft-card-head">{t("studio.ft.cardMultimodal")}</h3>
      <div className="d5-actions">
        <button type="button" className="secondary-action" aria-expanded={whisperOpen} aria-controls={whisperPanelId}
          onClick={() => setWhisperOpen(!whisperOpen)}>
          {t("studio.whisper.title")}
        </button>
        <span className="d5-badge">{t("studio.whisper.cudaPreview")}</span>
      </div>
      <section id={whisperPanelId} hidden={!whisperOpen}>
        {whisperOpen && <div className="studio-stack">
          <p className="d5-subcopy">{t("studio.whisper.hint")}</p>
          {mlxTraining && <p className="action-error" role="alert">{t("studio.whisper.mlxUnsupported")}</p>}
          <div className="studio-form-grid">
            <label className="studio-field">
              <span>{t("studio.whisper.bundleId")}</span>
              <input value={whisperBundle} maxLength={256} disabled={busy}
                onChange={(e) => setWhisperBundle(e.currentTarget.value)} />
            </label>
            <label className="studio-field">
              <span>{t("studio.whisper.baseModel")}</span>
              <input value={whisperModel} maxLength={256} disabled={busy}
                onChange={(e) => setWhisperModel(e.currentTarget.value)} />
            </label>
            <label className="studio-field">
              <span>{t("studio.whisper.language")}</span>
              <input value={whisperLanguage} maxLength={64} placeholder="vi" disabled={busy}
                onChange={(e) => setWhisperLanguage(e.currentTarget.value)} />
            </label>
            <label className="studio-field">
              <span>{t("studio.whisper.task")}</span>
              <select value={whisperTask} disabled={busy}
                onChange={(e) => setWhisperTask(e.currentTarget.value === "translate" ? "translate" : "transcribe")}>
                <option value="transcribe">{t("studio.whisper.transcribe")}</option>
                <option value="translate">{t("studio.whisper.translate")}</option>
              </select>
            </label>
            <label className="studio-field">
              <span>{t("studio.whisper.maxDuration")}</span>
              <input type="number" min={1} step={1} value={whisperDuration} disabled={busy}
                onChange={(e) => setWhisperDuration(e.currentTarget.value)} />
            </label>
          </div>
          <div className="d5-actions">
            <button type="button" className="primary-action" disabled={whisperLaunchDisabled}
              onClick={launchWhisper}>{t("studio.whisper.launch")}</button>
          </div>
        </div>}
      </section>
      <Suspense fallback={null}>
        <VqaAudioWorkbench
          startCollapsed
          executionMode={executionMode === "local_mlx" ? undefined : executionMode}
          runtimeSpec={defaultSpec}
          launchDisabled={busy || !gpuPowerOn || mlxTraining}
          onLaunch={announceTrainingRun}
        />
      </Suspense>
    </section>
  );
}
