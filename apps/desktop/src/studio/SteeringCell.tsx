import { desktopIpc, type StudioOverview, type StudioPair } from "../desktopIpc";
import { ConfirmActionButton } from "../ConfirmActionButton";
import { useI18n } from "../i18n";
import { ColabCell } from "./NotebookWidgets";

interface SteeringCellProps {
  overview: StudioOverview | null;
  pairs: StudioPair[];
  extractSteeringVector: () => void;
  busy: boolean;
  gpuPowerOn: boolean;
  traitName: string;
  collapsedCells: string[];
  toggleStudioCell: (id: string) => void;
  setTraitName: (value: string) => void;
  layerFraction: string;
  setLayerFraction: (value: string) => void;
  pairPrompt: string;
  setPairPrompt: (value: string) => void;
  positiveResp: string;
  setPositiveResp: (value: string) => void;
  negativeResp: string;
  setNegativeResp: (value: string) => void;
  runBusy: (fn: () => Promise<void>, refreshPairs?: boolean) => Promise<void>;
  setNotice: (value: string | null) => void;
  manifestId: string;
}

export function SteeringCell({
  overview, pairs, extractSteeringVector, busy, gpuPowerOn, traitName, collapsedCells, toggleStudioCell,
  setTraitName, layerFraction, setLayerFraction, pairPrompt, setPairPrompt, positiveResp,
  setPositiveResp, negativeResp, setNegativeResp, runBusy, setNotice, manifestId,
}: SteeringCellProps) {
  const { t } = useI18n();
  return (
    <ColabCell className="ft-tui-section"
      index={2}
      status={(overview?.vectors.length ?? 0) > 0 ? "done" : pairs.length > 0 ? "active" : "idle"}
      ariaLabelledBy="steering-extract-title"
      onRun={extractSteeringVector}
      runDisabled={busy || !gpuPowerOn || pairs.length === 0 || !traitName.trim()}
      runLabel={`${t("studio.cellRun")}: ${t("studio.steeringTitle")}`}
      collapsed={collapsedCells.includes("steering")}
      onToggleCollapse={() => toggleStudioCell("steering")}
      collapseLabel={t("studio.cellCollapse")}
      expandLabel={t("studio.cellExpand")}
      collapsedTitle={t("studio.steeringTitle")}
    >
      <details className="d5-advanced studio-optional-panel" open={pairs.length > 0}>
        <summary>{t("studio.optionalSteeringSummary")}</summary>
      <div className="d5-toolbar">
        <div>
          <h2 className="ft-tui-legend" id="steering-extract-title">{t("studio.steeringTitle")}</h2>
          <p className="d5-subcopy">{t("studio.steeringSubtitle")}</p>
        </div>
        <span className="d5-badge">{t("studio.pairsCount", { count: pairs.length })}</span>
      </div>
      <div className="studio-form-grid">
        <label className="studio-field">
          <span>{t("studio.trait")}</span>
          <input type="text" value={traitName} onChange={(e) => setTraitName(e.currentTarget.value)} disabled={busy} />
        </label>
        <label className="studio-field">
          <span>{t("studio.layerDepth", { value: layerFraction })}</span>
          <input
            type="range"
            min="0.2"
            max="0.9"
            step="0.05"
            value={layerFraction}
            onChange={(e) => setLayerFraction(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
      </div>

      <div className="studio-form-grid">
        <label className="studio-field studio-span-full">
          <span>{t("studio.prompt")}</span>
          <input type="text" value={pairPrompt} onChange={(e) => setPairPrompt(e.currentTarget.value)} disabled={busy} />
        </label>
        <label className="studio-field">
          <span>{t("studio.positiveResponse")}</span>
          <textarea rows={3} value={positiveResp} onChange={(e) => setPositiveResp(e.currentTarget.value)} disabled={busy} />
        </label>
        <label className="studio-field">
          <span>{t("studio.negativeResponse")}</span>
          <textarea rows={3} value={negativeResp} onChange={(e) => setNegativeResp(e.currentTarget.value)} disabled={busy} />
        </label>
      </div>

      <div className="d5-actions">
        <button
          type="button"
          className="secondary-action"
          disabled={busy || !traitName.trim() || !pairPrompt.trim() || !positiveResp.trim() || !negativeResp.trim()}
          onClick={() => void runBusy(async () => {
            await desktopIpc.studioPairsAdd(traitName.trim(), pairPrompt.trim(), positiveResp.trim(), negativeResp.trim());
            setPairPrompt("");
            setPositiveResp("");
            setNegativeResp("");
            setNotice(t("studio.pairAdded"));
          }, true)}
        >
          {t("studio.addPair")}
        </button>
        <button
          type="button"
          className="secondary-action"
          disabled={busy || !manifestId || !traitName.trim()}
          onClick={() => void runBusy(async () => {
            const res = await desktopIpc.studioPairsFromDataset(manifestId, traitName.trim());
            setNotice(t("studio.pairsImported", { count: res.imported_count }));
          }, true)}
        >
          {t("studio.importPairs")}
        </button>
        <button
          type="button"
          className="primary-action"
          disabled={busy || !gpuPowerOn || pairs.length === 0 || !traitName.trim()}
          onClick={extractSteeringVector}
        >
          {t("studio.extractVector")}
        </button>
      </div>

      {pairs.length > 0 && (
        <ul className="studio-pair-list ft-tui-metrics">
          {pairs.slice(0, 8).map((pair) => (
            <li key={pair.pair_id} className="studio-pair-item">
              <div>
                <strong>[{pair.trait}]</strong> {pair.prompt}
                <div className="studio-pair-diff">
                  <span>+ {pair.positive_response}</span>
                  <span>− {pair.negative_response}</span>
                </div>
              </div>
              <ConfirmActionButton
                identity={JSON.stringify(pair)}
                label={t("studio.delete")}
                description={t("studio.confirmPairDelete", { target: pair.pair_id })}
                className="text-action danger-action"
                disabled={busy}
                onConfirm={() => void runBusy(async () => {
                  await desktopIpc.studioPairsDelete(pair.pair_id);
                }, true)}
              />
            </li>
          ))}
        </ul>
      )}
      </details>
    </ColabCell>
  );
}
