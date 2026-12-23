import { formatRunDuration } from "./studioHelpers";
import { type StudioColabFallbackState, type StudioOverview } from "../desktopIpc";
import { useI18n } from "../i18n";
import { isActiveStudioStatus } from "../runStatus";
import { RunComparePanel, RunLiveTelemetryPanel } from "../ColabLiveView";
import { ColabCell, formatRunStatus } from "./NotebookWidgets";

interface RunHistoryCellProps {
  hasActiveRun: boolean;
  manualRefresh: () => void;
  busy: boolean;
  collapsedCells: string[];
  toggleStudioCell: (id: string) => void;
  overview: StudioOverview | null;
  cancellingRunId: string | null;
  cancelActiveRun: (runId: string) => Promise<void>;
  hideTelemetryOutputs: boolean;
}

export function RunHistoryCell({
  hasActiveRun, manualRefresh, busy, collapsedCells, toggleStudioCell, overview, cancellingRunId,
  cancelActiveRun, hideTelemetryOutputs,
}: RunHistoryCellProps) {
  const { t } = useI18n();
  return (
    <ColabCell className="ft-tui-section"
      index={3}
      status={hasActiveRun ? "active" : "done"}
      ariaLabelledBy="studio-runs-title"
      onRun={manualRefresh}
      running={hasActiveRun}
      runDisabled={busy}
      runLabel={`${t("studio.cellRun")}: ${t("studio.recentRuns")}`}
      stopLabel={t("studio.refreshRuns")}
      collapsed={collapsedCells.includes("runs")}
      onToggleCollapse={() => toggleStudioCell("runs")}
      collapseLabel={t("studio.cellCollapse")}
      expandLabel={t("studio.cellExpand")}
      collapsedTitle={t("studio.recentRuns")}
    >
      <div className="d5-toolbar">
        <h2 className="ft-tui-legend" id="studio-runs-title">{t("studio.recentRuns")}</h2>
        <div className="welcome-actions-row">
          {hasActiveRun && <span className="d5-badge">{t("studio.activeRunPolling")}</span>}
          <button
            type="button"
            className="secondary-action"
            disabled={busy}
            onClick={manualRefresh}
          >
            {t("studio.refreshRuns")}
          </button>
        </div>
      </div>
      <ul className="studio-run-list ft-tui-metrics">
        {overview!.runs.slice(0, 8).map((run) => {
          const events = Array.isArray(run.events) ? run.events : [];
          const latestEvents = [...events].reverse();
          const liveLossEv = latestEvents
            .find((ev) => ev.stage === "train_step" && typeof ev.loss === "number");
          const optimizerSteps = latestEvents.find((ev) => typeof ev.optimizer_steps === "number")?.optimizer_steps;
          const trainLoss = run.config_summary?.train_loss ?? liveLossEv?.loss;
          const fallbackSummary = run.config_summary?.colab_fallback;
          const fallbackEvent = fallbackSummary == null
            ? latestEvents.find((ev) => ev.colab_fallback || ev.stage === "colab_fallback")
            : undefined;
          const fallback = (fallbackSummary ?? fallbackEvent?.colab_fallback ?? fallbackEvent) as
            StudioColabFallbackState | undefined;
          const fallbackUsed = fallback?.fallback_triggered === true || run.config_summary?.gpu_fallback_used === true;
          const activeFallbackSpec = typeof fallback?.active_spec === "string" ? fallback.active_spec : "";
          const autoShutdown = run.config_summary?.gpu_auto_shutdown === true;
          const durationLabel = formatRunDuration(run.created_at, run.updated_at);
          const extractedVecId =
            run.kind === "steering_extract" && typeof run.config_summary?.vector_id === "string"
              ? run.config_summary.vector_id
              : "";
          const localRunHint =
            typeof run.config_summary?.local_run_hint === "string"
              ? run.config_summary.local_run_hint
              : "";
          return (
            <li key={run.run_id} className="studio-run-item">
              <div className="studio-run-meta">
                <div className="studio-run-head">
                  <div>
                    <code>{run.run_id}</code> · <strong>{run.kind}</strong> · <span>{formatRunStatus(run.status, t)}</span>
                    {durationLabel && <span> · <span className="d5-badge">{durationLabel}</span></span>}
                    {autoShutdown && (
                      <span> · <span className="d5-badge">{t("studio.gpuAutoShutdownBadge")}</span></span>
                    )}
                    {fallbackUsed && (
                      <span> · <span className="d5-badge">{t("studio.gpuFallbackUsed")}: {activeFallbackSpec || run.runtime_spec}</span></span>
                    )}
                    {typeof optimizerSteps === "number" && (
                      <span> · {t("studio.optimizerSteps")}: <strong>{optimizerSteps}</strong></span>
                    )}
                    {trainLoss !== undefined && trainLoss !== null && (
                      <span> · {t("studio.trainLossLabel")}: <strong>{String(trainLoss)}</strong></span>
                    )}
                  </div>
                  {isActiveStudioStatus(run.status) && (
                    <button
                      type="button"
                      className="secondary-action studio-cancel-btn"
                      disabled={cancellingRunId === run.run_id}
                      onClick={() => void cancelActiveRun(run.run_id)}
                    >
                      {cancellingRunId === run.run_id ? t("studio.cancellingRun") : t("studio.cancelRun")}
                    </button>
                  )}
                </div>
                {typeof fallback?.requested_spec === "string" && activeFallbackSpec && (
                  <div className="studio-path">
                    <div>{t("studio.gpuFallbackRoute", { requested: fallback.requested_spec, active: activeFallbackSpec })}</div>
                    {Array.isArray(fallback.attempted_specs) && fallback.attempted_specs.length > 0 && (
                      <div>{t("studio.gpuFallbackAttempts", { specs: fallback.attempted_specs.join(" → ") })}</div>
                    )}
                    {typeof fallback.reason === "string" && fallback.reason && <div className="d5-subcopy">{fallback.reason}</div>}
                    {typeof fallback.resumed_checkpoint === "string" && fallback.resumed_checkpoint && (
                      <div>{t("studio.gpuFallbackResumed", { path: fallback.resumed_checkpoint })}</div>
                    )}
                  </div>
                )}
                {run.artifacts.adapter_zip_path && (
                  <div className="studio-path">
                    {t("studio.adapterDownloaded")}: <code>{run.artifacts.adapter_zip_path}</code>{" "}
                    {run.kind === "finetune" && (
                      <a className="secondary-action" href={`#/eval?run=${encodeURIComponent(run.run_id)}`}>
                        {t("studio.testAdapterInEval")}
                      </a>
                    )}
                  </div>
                )}
                {extractedVecId && (
                  <div className="studio-path">
                    <a className="secondary-action" href={`#/eval?vector=${encodeURIComponent(extractedVecId)}`}>
                      {t("studio.openVectorInEval")}
                    </a>
                  </div>
                )}
                {run.artifacts.exported_model_path && (
                  <div className="studio-path">
                    {t("studio.exportArtifactPath")}: <code>{run.artifacts.exported_model_path}</code>
                  </div>
                )}
                {localRunHint && (
                  <div className="studio-path">
                    {t("studio.localRunHint")}: <code>{localRunHint}</code>
                  </div>
                )}
                {run.artifacts.notebook_path && (
                  <div className="studio-path">
                    <code>{run.artifacts.notebook_path}</code>
                  </div>
                )}
                {!hideTelemetryOutputs && (events.length > 0 || isActiveStudioStatus(run.status)) && (
                  <RunLiveTelemetryPanel run={run} />
                )}
                {run.error && <div className="action-error">{run.error}</div>}
              </div>
            </li>
          );
        })}
      </ul>
      <RunComparePanel runs={overview!.runs} />
    </ColabCell>
  );
}
