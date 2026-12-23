import { useId } from "react";
import type { StudioExecutionMode } from "../desktopIpc";
import { useI18n } from "../i18n";

interface FineTuneComputeTabsProps {
  executionMode: StudioExecutionMode;
  onChangeExecutionMode: (mode: StudioExecutionMode) => void;
  selectedCloudProvider?: "colab" | "kaggle" | null;
  onSelectCloudProvider?: (provider: "colab" | "kaggle") => void;
  sshTarget?: string;
  colabConnected: boolean;
  colabGpu: string;
  kaggleReady?: boolean;
  kaggleSpec?: string;
  configOpen: boolean;
  onOpenSshConfig: () => void;
  onOpenColabConfig: () => void;
  onOpenKaggleConfig?: () => void;
  onOpenLocalConfig?: () => void;
  localConfigOpen?: boolean;
  disabled?: boolean;
}

export function FineTuneComputeTabs({
  executionMode, onChangeExecutionMode, selectedCloudProvider, onSelectCloudProvider, sshTarget, colabConnected, colabGpu,
  kaggleReady, kaggleSpec, configOpen, onOpenSshConfig, onOpenColabConfig, onOpenKaggleConfig, onOpenLocalConfig, localConfigOpen, disabled,
}: FineTuneComputeTabsProps) {
  const { t } = useI18n();
  const id = useId();
  const isMlx = executionMode === "local_mlx";
  const isLocal = executionMode === "local" || isMlx;
  const isSsh = executionMode === "ssh_remote";
  const isKaggle = executionMode === "kaggle_api";
  const isCloud = !isLocal && !isSsh;
  const cloudProvider: "colab" | "kaggle" | null = !isCloud
    ? null
    : selectedCloudProvider !== undefined
      ? selectedCloudProvider
      : isKaggle
        ? "kaggle"
        : "colab";
  const activeIndex = isLocal ? 0 : isSsh ? 1 : 2;
  const tabs = [
    { title: t("studio.ft.tabLocal"), subtitle: t("studio.ft.tabLocalSub"), mode: isMlx ? "local_mlx" : "local" },
    { title: t("studio.ft.tabSsh"), subtitle: t("studio.ft.tabSshSub"), mode: "ssh_remote" },
    { title: t("studio.ft.tabColab"), subtitle: t("studio.ft.tabColabSub"), mode: isCloud
      ? executionMode : colabConnected ? "colab_api" : "notebook_fallback" },
  ] as const;
  const status = isLocal
    ? t("studio.ft.statusLocal", { mode: isMlx ? "Apple MLX" : "PyTorch" })
    : isSsh
      ? sshTarget ? t("studio.ft.statusSshReady", { host: sshTarget }) : t("studio.ft.statusSshSetup")
      : cloudProvider === null
        ? t("studio.ft.statusCloudPick")
        : cloudProvider === "kaggle"
          ? kaggleReady
            ? `Kaggle · ${kaggleSpec === "gpu_p100" ? "GPU P100 (16 GB)" : "GPU T4 ×2 (14.5 GB/GPU)"}`
            : t("studio.ft.statusKaggleSetup")
          : colabConnected ? t("studio.ft.statusColabReady", { gpu: colabGpu }) : t("studio.ft.statusColabSetup");
  const action = isLocal
    ? () => onChangeExecutionMode(isMlx ? "local" : "local_mlx")
    : isSsh
      ? onOpenSshConfig
      : cloudProvider === "kaggle"
        ? (onOpenKaggleConfig ?? onOpenColabConfig)
        : onOpenColabConfig;
  const actionLabel = isLocal
    ? t(isMlx ? "studio.ft.useLocalTorch" : "studio.ft.useMlx")
    : isSsh
      ? t("studio.ft.openSshConfig")
      : cloudProvider === "kaggle"
        ? t("studio.ft.openKaggleConfig")
        : t("studio.ft.openColabConfig");
  const showAction = isLocal || isSsh || (cloudProvider === "kaggle" && Boolean(kaggleReady)) || (cloudProvider === "colab" && colabConnected);

  return (
    <div className="ft-compute-wrap">
      <div className="ft-compute-tabs" role="tablist" aria-label={t("studio.ft.computeTabsLabel")}>
        {tabs.map(({ title, subtitle, mode }, index) => (
          <button key={title} id={`${id}-${index}`} type="button" role="tab"
            className={`ft-compute-tab${activeIndex === index ? " is-active" : ""}`}
            aria-label={title} aria-describedby={`${id}-subtitle-${index}`}
            aria-selected={activeIndex === index} aria-controls={id}
            tabIndex={activeIndex === index ? 0 : -1} disabled={disabled}
            onClick={() => onChangeExecutionMode(mode)}
            onKeyDown={(event) => {
              let next: number;
              switch (event.key) {
                case "ArrowLeft": next = (index + tabs.length - 1) % tabs.length; break;
                case "ArrowRight": next = (index + 1) % tabs.length; break;
                case "Home": next = 0; break;
                case "End": next = tabs.length - 1; break;
                default: return;
              }
              event.preventDefault();
              onChangeExecutionMode(tabs[next].mode);
              document.getElementById(`${id}-${next}`)?.focus();
            }}>
            <strong>{title}</strong>
            <small id={`${id}-subtitle-${index}`}>{subtitle}</small>
          </button>
        ))}
      </div>
      <div className="ft-compute-status ft-tui-metrics" id={id} role="tabpanel" aria-labelledby={`${id}-${activeIndex}`}>
        <span aria-live="polite">{status}</span>
        {isCloud && (
          <div className="d5-actions" role="group" aria-label={t("studio.ft.cloudProviderLabel")} data-testid="cloud-provider-switcher">
            <button
              type="button"
              className={`secondary-action${cloudProvider === "colab" ? " is-active" : ""}`}
              aria-pressed={cloudProvider === "colab"}
              disabled={disabled}
              data-testid="cloud-provider-colab"
              onClick={() => (onSelectCloudProvider
                ? onSelectCloudProvider("colab")
                : onChangeExecutionMode(colabConnected ? "colab_api" : "notebook_fallback"))}
            >
              {t("studio.ft.cloudProviderColab")}
            </button>
            <button
              type="button"
              className={`secondary-action${cloudProvider === "kaggle" ? " is-active" : ""}`}
              aria-pressed={cloudProvider === "kaggle"}
              disabled={disabled}
              data-testid="cloud-provider-kaggle"
              onClick={() => (onSelectCloudProvider
                ? onSelectCloudProvider("kaggle")
                : onChangeExecutionMode("kaggle_api"))}
            >
              {t("studio.ft.cloudProviderKaggle")}
            </button>
          </div>
        )}
        {showAction && (
          <div className="d5-actions">
            <button type="button" className="secondary-action" disabled={disabled}
              aria-expanded={isLocal ? undefined : configOpen} onClick={action}>
              {actionLabel}
            </button>
            {isLocal && onOpenLocalConfig && (
              <button type="button" className="secondary-action" disabled={disabled}
                aria-expanded={localConfigOpen} onClick={onOpenLocalConfig}>
                {t("studio.localProbeBtn")}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
