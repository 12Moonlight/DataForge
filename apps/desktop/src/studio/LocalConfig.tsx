import {
  desktopIpc,
  type StudioExecutionMode,
  type StudioLocalDevicePreference,
  type StudioLocalProbeResult,
} from "../desktopIpc";
import { useI18n } from "../i18n";

interface LocalConfigProps {
  localPython: string;
  setLocalPython: (value: string) => void;
  busy: boolean;
  probingLocal: boolean;
  executionMode: StudioExecutionMode;
  localDevice: StudioLocalDevicePreference;
  setLocalDevice: (value: StudioLocalDevicePreference) => void;
  localProbe: StudioLocalProbeResult | null;
  runBusy: (fn: () => Promise<void>, refreshPairs?: boolean) => Promise<void>;
  clientId: string;
  defaultSpec: string;
  allowGpuFallback: boolean;
  idleTimeoutMinutes: number;
  colabInitRef: React.RefObject<boolean>;
  setNotice: (value: string | null) => void;
  probeLocalHardware: () => void;
}

export function LocalConfig({
  localPython, setLocalPython, busy, probingLocal, executionMode, localDevice, setLocalDevice,
  localProbe, runBusy, clientId, defaultSpec, allowGpuFallback, idleTimeoutMinutes, colabInitRef,
  setNotice, probeLocalHardware,
}: LocalConfigProps) {
  const { t, language } = useI18n();
  return (
    <div className="studio-stack">
      <div className="studio-form-grid">
        <label className="studio-field">
          <span>{t("studio.localPythonPath")}</span>
          <input
            type="text"
            value={localPython}
            placeholder={t("studio.localPythonPlaceholder")}
            onChange={(e) => setLocalPython(e.currentTarget.value)}
            disabled={busy || probingLocal}
          />
        </label>
        {executionMode === "local" && (
          <label className="studio-field">
            <span>{t("studio.localDevice")}</span>
            <select
              value={localDevice}
              onChange={(e) => setLocalDevice(e.currentTarget.value as StudioLocalDevicePreference)}
              disabled={busy || probingLocal}
            >
              <option value="auto">{t("studio.localDeviceAuto")}</option>
              <option value="cuda">CUDA (NVIDIA GPU)</option>
              <option value="mps">Apple MPS (Metal)</option>
              <option value="cpu">CPU</option>
            </select>
          </label>
        )}
      </div>
      {localProbe && (() => {
        const effectiveInstallHint =
          executionMode === "local_mlx" && localProbe.mlx_install_hint
            ? localProbe.mlx_install_hint
            : localProbe.install_hint;
        const showMlxBadge =
          executionMode === "local_mlx" ||
          Boolean(localProbe.apple_silicon) ||
          localProbe.os === "Darwin";
        return (
        <div className="studio-stack" data-testid="local-probe-panel" aria-live="polite">
          <div className="d5-toolbar">
            <strong>{t("studio.localProbeTitle")}</strong>
            <span className="d5-badge">
              {`${executionMode === "local_mlx" ? "APPLE MLX" : localProbe.accelerator.toUpperCase()}${
                localProbe.cuda_device_name ? ` (${localProbe.cuda_device_name})` : ""
              } · ${localProbe.system_ram_gb} GB RAM${
                localProbe.cuda_vram_gb > 0 ? ` · ${localProbe.cuda_vram_gb} GB VRAM` : ""
              } · ${localProbe.disk_free_gb} GB`}
            </span>
          </div>
          <div className="d5-actions">
            <span className={`d5-capability-state ${localProbe.finetune_ready ? "ready" : "pending"}`}>
              {localProbe.finetune_ready ? t("studio.localReadyFinetune") : t("studio.localMissingDeps")}
            </span>
            {showMlxBadge && (
              <span className={`d5-capability-state ${localProbe.mlx_ready ? "ready" : "pending"}`}>
                {localProbe.mlx_ready ? t("studio.localReadyMlx") : t("studio.localMissingMlx")}
              </span>
            )}
            <span className={`d5-capability-state ${localProbe.steering_ready ? "ready" : "pending"}`}>
              {t("studio.localReadySteering")}
            </span>
            <span className={`d5-capability-state ${localProbe.streaming_surgery_ready ? "ready" : "pending"}`}>
              {t("studio.localReadySurgery")}
            </span>
          </div>
          {localProbe.probe_error && <div className="action-error">{localProbe.probe_error}</div>}
          {effectiveInstallHint && (
            <p className="d5-subcopy">
              {t("studio.localInstallHint")} <code>{effectiveInstallHint}</code>
            </p>
          )}
          {localProbe.tier_recommendations.length > 0 && (
            <ul className="studio-pair-list">
              {localProbe.tier_recommendations.map((rec) => (
                <li key={rec.tier} className="studio-pair-item">
                  <strong>{rec.tier}</strong> [{rec.status}]: {rec.note}
                </li>
              ))}
            </ul>
          )}
        </div>
        );
      })()}
      <div className="d5-actions">
        <button
          type="button"
          className="primary-action"
          disabled={busy || probingLocal}
          onClick={() => void runBusy(async () => {
            await desktopIpc.studioColabConfigure(
              clientId.trim(), defaultSpec, executionMode, allowGpuFallback,
              localPython.trim(), localDevice, idleTimeoutMinutes, undefined,
            );
            colabInitRef.current = false;
            setNotice(language === "vi" ? "Đã lưu cấu hình cục bộ." : "Local configuration saved.");
          })}
        >
          {language === "vi" ? "Lưu cấu hình cục bộ" : "Save local configuration"}
        </button>
        <button
          type="button"
          className="secondary-action"
          disabled={busy || probingLocal}
          onClick={probeLocalHardware}
        >
          {probingLocal ? t("studio.localProbing") : t("studio.localProbeBtn")}
        </button>
      </div>
    </div>
  );
}
