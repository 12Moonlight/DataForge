import { useCallback, useEffect, useRef, useState } from "react";
import { desktopIpc, DesktopIpcError, type AppUpdateInfo } from "../desktopIpc";
import type { useI18n } from "../i18n";
import { appendOutput, type pushToast as notify } from "../workbenchBus";

type UpdatePhase = "idle" | "checking" | "available" | "installing" | "installed" | "up_to_date" | "error";

function isTauriRuntime() {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

export function useAppUpdater({ pushToast, t, autoCheckOnMount = false }: {
  pushToast: typeof notify;
  t: ReturnType<typeof useI18n>["t"];
  autoCheckOnMount?: boolean;
}) {
  const [updatePhase, setUpdatePhase] = useState<UpdatePhase>("idle");
  const [updateInfo, setUpdateInfo] = useState<AppUpdateInfo | null>(null);
  const [installedVersion, setInstalledVersion] = useState<string | null>(null);
  const [downloaded, setDownloaded] = useState(false);
  const autoChecked = useRef(false);
  const canCheckUpdates = updatePhase !== "checking" && updatePhase !== "installing" && updatePhase !== "installed";

  const reportError = useCallback((error: unknown) => {
    const detail = error instanceof DesktopIpcError ? error.diagnostic.code : undefined;
    const title = t("settings.updateError");
    pushToast({ kind: "error", title, detail });
    appendOutput({ level: "error", source: "update", message: detail ?? title });
  }, [pushToast, t]);

  const checkUpdates = useCallback(async (silent = false) => {
    if (!canCheckUpdates) return;
    setUpdatePhase("checking");
    setDownloaded(false);
    try {
      const info = await desktopIpc.appUpdateCheck();
      const available = info.updateAvailable && info.latestVersion;
      setUpdateInfo(info);
      setUpdatePhase(available ? "available" : "up_to_date");
      if (silent) return;
      const title = available
        ? t("settings.updateAvailable", { version: available })
        : t("settings.updateUpToDate", { version: info.currentVersion });
      pushToast({ kind: "info", title });
      if (available) appendOutput({ level: "info", source: "update", message: title });
    } catch (error) {
      setUpdateInfo(null);
      setUpdatePhase(silent ? "idle" : "error");
      if (!silent) reportError(error);
    }
  }, [canCheckUpdates, pushToast, reportError, t]);

  useEffect(() => {
    if (!autoCheckOnMount || autoChecked.current || !isTauriRuntime()) return;
    autoChecked.current = true;
    void checkUpdates(true);
  }, [autoCheckOnMount, checkUpdates]);

  async function installUpdate() {
    if (updatePhase !== "available" || !updateInfo?.canInstallInApp) return;
    setUpdatePhase("installing");
    try {
      const res = await desktopIpc.appUpdateInstall();
      if (res.status === "downloaded") {
        setDownloaded(true);
        setUpdatePhase("available");
        setUpdateInfo({ ...updateInfo, canInstallInApp: false });
        const title = t("settings.updateDownloaded");
        pushToast({ kind: "info", title, detail: res.assetName });
        appendOutput({ level: "info", source: "update", message: `${title} (${res.assetName})` });
        return;
      }
      setUpdateInfo({ ...updateInfo, currentVersion: res.version, updateAvailable: false });
      if (res.status === "installed") {
        setInstalledVersion(res.version);
        setUpdatePhase("installed");
        const title = t("settings.updateInstalled", { version: res.version });
        pushToast({ kind: "success", title });
        appendOutput({ level: "success", source: "update", message: title });
      } else {
        setUpdatePhase("up_to_date");
        pushToast({ kind: "info", title: t("settings.updateUpToDate", { version: res.version }) });
      }
    } catch (error) {
      setUpdateInfo(null);
      setUpdatePhase("error");
      reportError(error);
    }
  }

  async function relaunchApp() {
    if (updatePhase !== "installed") return;
    try {
      await desktopIpc.appRelaunch();
    } catch (error) {
      reportError(error);
    }
  }

  async function openReleaseNotes() {
    const url = updateInfo?.releaseUrl;
    if (!url || !/^https?:\/\//i.test(url)) return;
    if ("openUrl" in desktopIpc && typeof desktopIpc.openUrl === "function") {
      try {
        await desktopIpc.openUrl(url);
        return;
      } catch { /* Fall back to the browser. */ }
    }
    window.open(url, "_blank", "noopener,noreferrer");
  }

  function handleUpdateAction() {
    if (updatePhase === "installed") return relaunchApp();
    if (updatePhase === "available" && updateInfo?.canInstallInApp) return installUpdate();
    return checkUpdates();
  }

  return { updatePhase, updateInfo, installedVersion, downloaded, canCheckUpdates,
    handleUpdateAction, checkUpdates, installUpdate, relaunchApp, openReleaseNotes };
}
