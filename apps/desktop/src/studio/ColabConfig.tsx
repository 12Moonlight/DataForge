import { desktopIpc, type StudioColabSpec, type StudioExecutionMode, type StudioOverview } from "../desktopIpc";
import { ConfirmActionButton } from "../ConfirmActionButton";
import { useI18n } from "../i18n";
import { COLAB_GPU_FALLBACK_PRESETS, DEFAULT_COLAB_GPU_FALLBACK_ORDER } from "./modelStudioConstants";

interface ColabConfigProps {
  overview: StudioOverview | null;
  busy: boolean;
  colabConnecting: boolean;
  handleColabConnect: () => Promise<void>;
  colabNeedsClientId: boolean;
  clientId: string;
  setClientId: (value: string) => void;
  defaultSpec: string;
  setDefaultSpec: (value: string) => void;
  specs: StudioColabSpec[];
  idleTimeoutMinutes: number;
  setIdleTimeoutMinutes: (value: number) => void;
  allowGpuFallback: boolean;
  setAllowGpuFallback: (value: boolean) => void;
  colabGpuFallbackOrder: string[] | undefined;
  setColabGpuFallbackOrder: (value: string[] | undefined) => void;
  savedFallbackOrder: string[];
  disconnectingRuntime: boolean;
  handleDisconnectRuntime: () => Promise<void>;
  runBusy: (fn: () => Promise<void>, refreshPairs?: boolean) => Promise<void>;
  executionMode: StudioExecutionMode;
  colabInitRef: React.RefObject<boolean>;
  setNotice: (value: string | null) => void;
}

export function ColabConfig({
  overview, busy, colabConnecting, handleColabConnect, colabNeedsClientId, clientId, setClientId,
  defaultSpec, setDefaultSpec, specs, idleTimeoutMinutes, setIdleTimeoutMinutes, allowGpuFallback,
  setAllowGpuFallback, colabGpuFallbackOrder, setColabGpuFallbackOrder, savedFallbackOrder,
  disconnectingRuntime, handleDisconnectRuntime, runBusy, executionMode, colabInitRef, setNotice,
}: ColabConfigProps) {
  const { t } = useI18n();
  return (
    <div className="colab-setup-surface" data-testid="colab-setup-surface">
      {!overview?.colab.connected ? (
        <div className="colab-connect-stage">
          <strong>Google Colab</strong>
          <button
            type="button"
            className="primary-action colab-connect-btn"
            data-testid="colab-connect-btn"
            disabled={busy || colabConnecting}
            onClick={() => void handleColabConnect()}
          >
            {colabConnecting ? t("studio.colabConnecting") : t("studio.colabConnectBtn")}
          </button>
          {colabNeedsClientId && (
            <label className="studio-field colab-client-id-inline">
              <span>{t("studio.colabConnectNeedClientId")}</span>
              <input
                type="text"
                value={clientId}
                placeholder="123456-abc.apps.googleusercontent.com"
                onChange={(e) => setClientId(e.currentTarget.value)}
                disabled={busy || colabConnecting}
              />
            </label>
          )}
        </div>
      ) : (
        <>
          <div className="studio-form-grid">
            <label className="studio-field">
              <span>{t("studio.gpuSpec")}</span>
              <select
                value={defaultSpec}
                onChange={(e) => setDefaultSpec(e.currentTarget.value)}
                disabled={busy}
              >
                {(specs.length > 0 ? specs : [{ spec_id: "gpu_t4", accelerator_type: "NVIDIA_TESLA_T4", vram_gb: 16, eligible: true }]).map((item) => {
                  const id = item.spec_id ?? item.acceleratorType ?? "gpu_t4";
                  const shapeTag = item.shape === "SHAPE_HIGHMEM" ? " · High-RAM" : "";
                  return (
                    <option key={id} value={id} disabled={item.eligible === false}>
                      {item.accelerator_type ?? item.acceleratorType ?? id}
                      {shapeTag}
                      {item.vram_gb ? ` (${item.vram_gb} GB)` : ""}
                    </option>
                  );
                })}
              </select>
            </label>
            <label className="studio-field">
              <span>{t("studio.idleTimeout")}</span>
              <select
                aria-label={t("studio.idleTimeout")}
                value={String(idleTimeoutMinutes)}
                onChange={(e) => setIdleTimeoutMinutes(Number(e.currentTarget.value))}
                disabled={busy}
              >
                <option value="0">{t("studio.idleDisabled")}</option>
                <option value="15">15 min</option>
                <option value="30">30 min</option>
                <option value="60">60 min</option>
                <option value="120">120 min</option>
              </select>
            </label>
            <label className="studio-checkbox studio-span-full">
              <input
                type="checkbox"
                checked={allowGpuFallback}
                onChange={(e) => setAllowGpuFallback(e.currentTarget.checked)}
                disabled={busy}
              />
              <span>
                {t("studio.allowGpuFallback")}
                <small className="d5-subcopy"> {t("studio.allowGpuFallbackNote")}</small>
              </span>
            </label>
            <div className="studio-field">
              <label className="studio-field">
                <span>{t("studio.gpuFallbackOrder")}</span>
                <select
                  value={colabGpuFallbackOrder?.join(",") ?? ""}
                  onChange={(e) => setColabGpuFallbackOrder(e.currentTarget.value ? e.currentTarget.value.split(",") : undefined)}
                  disabled={busy}
                >
                  <option value="">{t("studio.gpuFallbackDefault")}</option>
                  {COLAB_GPU_FALLBACK_PRESETS.map((order) => (
                    <option key={order} value={order}>{order.replaceAll(",", " → ")}</option>
                  ))}
                  {colabGpuFallbackOrder && !COLAB_GPU_FALLBACK_PRESETS.includes(colabGpuFallbackOrder.join(",")) && (
                    <option value={colabGpuFallbackOrder.join(",")}>{colabGpuFallbackOrder.join(" → ")}</option>
                  )}
                </select>
              </label>
              <small>{t("studio.gpuFallbackSavedOrder", { order: savedFallbackOrder.join(" → ") })}</small>
            </div>
            <label className="studio-field">
              <span>{t("studio.clientId")}</span>
              <input
                type="text"
                value={clientId}
                placeholder="123456-abc.apps.googleusercontent.com"
                onChange={(e) => setClientId(e.currentTarget.value)}
                disabled={busy}
              />
            </label>
          </div>
          <div className="d5-actions">
            <span className="colab-runtime-bar">
              {overview?.colab.active_runtime?.active
                ? t("studio.runtimeWarm", {
                    spec: overview.colab.active_runtime.spec_id || defaultSpec,
                    idle: overview.colab.active_runtime.idle_seconds,
                  })
                : t("studio.runtimeIdle")}
            </span>
            {overview?.colab.active_runtime?.active && (
              <ConfirmActionButton
                identity={JSON.stringify([overview.colab.active_runtime.runtime_name, overview.colab.active_runtime.started_at, overview.colab.active_runtime.spec_id])}
                className="bottom-panel-btn"
                disabled={busy || disconnectingRuntime}
                label={disconnectingRuntime ? t("studio.disconnecting") : t("studio.disconnectRuntime")}
                description={t("studio.confirmDisconnect", { target: overview.colab.active_runtime.spec_id || defaultSpec })}
                onConfirm={() => void handleDisconnectRuntime()}
              />
            )}
            <button
              type="button"
              className="primary-action"
              disabled={busy}
              onClick={() => void runBusy(async () => {
                await desktopIpc.studioColabConfigure(
                  clientId.trim(), defaultSpec, executionMode, allowGpuFallback,
                  undefined, undefined, idleTimeoutMinutes,
                  colabGpuFallbackOrder ?? DEFAULT_COLAB_GPU_FALLBACK_ORDER,
                );
                colabInitRef.current = false;
                setNotice(t("studio.colabSaved"));
              })}
            >
              {t("studio.saveColabConfig")}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
