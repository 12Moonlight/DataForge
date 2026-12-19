import {
  isLocalExecutionMode,
  downloadStudioFile,
  isPreferenceBeta,
  isPositiveInteger,
  readTextPresetSettings,
  readDatasetParamFromHash,
  canListenTauriEvents,
} from "./studio/studioHelpers";
import { Suspense, lazy, useCallback, useEffect, useId, useRef, useState } from "react";
import {
  DesktopIpcError,
  subscribeStudioRefresh,
  desktopIpc,
  type BackendStatus,
  type DroppedWeightsResult,
  type ProTrainingConfig,
  type StudioColabSpec,
  type StudioExecutionMode,
  type StudioLocalDevicePreference,
  type StudioLocalProbeResult,
  type StudioOverview,
  type StudioPair,
  type StudioPreferenceExportResult,
  type StudioPreferenceSource,
  type StudioRun,
  type StudioSshHostKeyPolicy,
  type StudioSshProbeResult,
  type StudioTrainingObjective,
  type TrainingPresetHyperparameters,
  type TrainingPresetImportResult,
  type TrainingTargetFamily,
  type VramSession,
  type WhisperFinetuneLaunchPayload,
  type WorkspaceResult,
} from "./desktopIpc";
import { InfoPopover } from "./ContextHelp";
import { useI18n } from "./i18n";
import { flushStudioDraft, loadStudioDraft, saveStudioDraft, type StudioCellTab } from "./studioDrafts";
import { isActiveStudioStatus } from "./runStatus";
import { appendOutput, pushToast, subscribeAgentPageSync, subscribeRefreshScopes } from "./workbenchBus";
import { buildGpuTargetOptions, defaultGpuTargetKey, ResourceMonitorStrip } from "./ColabLiveView";
import { ColabCell, NotebookToolbar, formatStudioError } from "./studio/NotebookWidgets";
import { FineTuneComputeTabs } from "./studio/FineTuneComputeTabs";
import {
  COLAB_FALLBACK_GPUS,
  DEFAULT_COLAB_GPU_FALLBACK_ORDER,
  isSeq2SeqModelName,
  LORA_RANKS,
  MODEL_PRESETS,
  MODEL_STUDIO_DEFAULTS,
  PRO_NUMBER_FIELDS,
  PRO_SELECT_FIELDS,
  TARGET_MODULE_PRESETS,
} from "./studio/modelStudioConstants";
import { useVramEstimate } from "./studio/useVramEstimate";
import { LocalConfig } from "./studio/LocalConfig";
import { ColabConfig } from "./studio/ColabConfig";
import { SshConfig } from "./studio/SshConfig";
import { SteeringCell } from "./studio/SteeringCell";
import { RunHistoryCell } from "./studio/RunHistoryCell";

export { EvalLabPage } from "./studio/EvalLabPage";

const HuggingFaceHubSearchPullPanel = lazy(() => import("./HuggingFaceHubPanel").then((m) => ({ default: m.HuggingFaceHubSearchPullPanel })));
const VqaAudioWorkbench = lazy(() => import("./VqaAudioWorkbench").then((m) => ({ default: m.VqaAudioWorkbench })));

export interface StudioPageProps {
  ready: boolean;
  workspace?: WorkspaceResult;
  backend?: BackendStatus;
  vramSession?: VramSession;
  droppedWeights?: DroppedWeightsResult | null;
  pairsRefreshNonce?: number;
  pendingGpuAction?: { id: string; power?: "on" | "off" | "toggle"; target?: string } | null;
  onConsumePendingGpuAction?: (id: string) => void;
  onConsumeDroppedWeights?: () => void;
  onChooseWorkspace?: () => void;
  onInitializeWorkspace?: () => void;
}

export function ModelStudioPage(props: StudioPageProps) {
  return <ModelStudioContent key={props.workspace?.workspaceId ?? "__default__"} {...props} />;
}

function ModelStudioContent({
  ready,
  workspace,
  backend,
  vramSession,
  pairsRefreshNonce,
  pendingGpuAction,
  onConsumePendingGpuAction,
  onChooseWorkspace,
  onInitializeWorkspace,
}: StudioPageProps) {
  const { t } = useI18n();
  const draftWsKey = workspace?.workspaceId || "__default__";
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const [initialDraft] = useState(() => loadStudioDraft(draftWsKey));
  const [overview, setOverview] = useState<StudioOverview | null>(null);
  const overviewRef = useRef(overview);
  overviewRef.current = overview;
  const [specs, setSpecs] = useState<StudioColabSpec[]>([]);
  const [pairs, setPairs] = useState<StudioPair[]>([]);
  const [busy, setBusy] = useState(false);
  const [cancellingRunId, setCancellingRunId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [fineTuneConfig, setFineTuneConfig] = useState<"local" | "ssh" | "colab" | null>(null);
  const [colabNeedsClientId, setColabNeedsClientId] = useState(false);
  const [colabConnecting, setColabConnecting] = useState(false);
  const [activeCell, setActiveCell] = useState<StudioCellTab>(() =>
    new URLSearchParams(window.location.hash.split("?")[1]).get("tab") === "models" ? "models" :
    (initialDraft.activeCell && initialDraft.activeCell !== "runtime" ? initialDraft.activeCell : "finetune"));
  const [gpuPowerOn, setGpuPowerOn] = useState<boolean>(() => initialDraft.gpuPowerOn ?? true);
  const [preferredGpuTarget, setPreferredGpuTarget] = useState<string>(
    () => initialDraft.preferredGpuTarget ?? "",
  );
  const [collapsedCells, setCollapsedCells] = useState<string[]>(
    () => initialDraft.collapsedCells ?? [],
  );
  const [showFinetuneCode, setShowFinetuneCode] = useState(false);
  const [presetImportOpen, setPresetImportOpen] = useState(false);
  const [presetJsonDraft, setPresetJsonDraft] = useState("");
  const [presetImportError, setPresetImportError] = useState<string | null>(null);
  const [proOpen, setProOpen] = useState(false);
  const proPanelId = useId();
  const vramEstimatorId = useId();
  const [proOverrides, setProOverrides] = useState<ProTrainingConfig>({});
  const [targetModules, setTargetModules] = useState("");
  const [estimatorContextLength, setEstimatorContextLength] = useState("");
  const [availableVram, setAvailableVram] = useState("");
  const [proPresetDraft, setProPresetDraft] = useState<string | null>(null);
  const [importedPresetMeta, setImportedPresetMeta] = useState<Pick<TrainingPresetImportResult, "name" | "notes" | "hyperparameters">>();
  const [proPresetError, setProPresetError] = useState<string | null>(null);
  const [workingOnPreset, setWorkingOnPreset] = useState(false);
  const [whisperOpen, setWhisperOpen] = useState(false);
  const whisperPanelId = useId();
  const [whisperBundle, setWhisperBundle] = useState("");
  const [whisperModel, setWhisperModel] = useState("openai/whisper-small");
  const [whisperLanguage, setWhisperLanguage] = useState("");
  const [whisperTask, setWhisperTask] = useState<NonNullable<WhisperFinetuneLaunchPayload["task"]>>("transcribe");
  const [whisperDuration, setWhisperDuration] = useState("30000");
  const [hideTelemetryOutputs, setHideTelemetryOutputs] = useState(false);
  const colabInitRef = useRef(false);
  const lastServerColabSnapshotRef = useRef<StudioOverview["colab"] | null>(null);
  const resourceRef = useRef<HTMLDivElement | null>(null);

  // Colab & Local Compute config
  const [clientId, setClientId] = useState("");
  const [defaultSpec, setDefaultSpec] = useState<string>(MODEL_STUDIO_DEFAULTS.runtimeSpec);
  const [executionMode, setExecutionMode] = useState<StudioExecutionMode>(MODEL_STUDIO_DEFAULTS.executionMode);
  const executionModeEdited = useRef(false);
  const [allowGpuFallback, setAllowGpuFallback] = useState(false);
  const [colabGpuFallbackOrder, setColabGpuFallbackOrder] = useState(() =>
    Array.isArray(initialDraft.colabGpuFallbackOrder) ? initialDraft.colabGpuFallbackOrder : undefined);
  const [localPython, setLocalPython] = useState("");
  const [localDevice, setLocalDevice] = useState<StudioLocalDevicePreference>(MODEL_STUDIO_DEFAULTS.localDevice);
  const [idleTimeoutMinutes, setIdleTimeoutMinutes] = useState<number>(MODEL_STUDIO_DEFAULTS.idleTimeoutMinutes);
  const [disconnectingRuntime, setDisconnectingRuntime] = useState(false);
  const [exportingNotebook, setExportingNotebook] = useState(false);
  const [localProbe, setLocalProbe] = useState<StudioLocalProbeResult | null>(null);
  const [probingLocal, setProbingLocal] = useState(false);
  const localAutoProbedRef = useRef(false);

  // SSH Remote GPU & OS Keychain state (never persisted in draft storage)
  const [sshHostId, setSshHostId] = useState("default");
  const [sshHostname, setSshHostname] = useState("");
  const [sshPort, setSshPort] = useState("22");
  const [sshUsername, setSshUsername] = useState("root");
  const [sshWorkDir, setSshWorkDir] = useState("~/dataforge_studio");
  const [sshPython, setSshPython] = useState("python3");
  const [sshHostKeyPolicy, setSshHostKeyPolicy] = useState<StudioSshHostKeyPolicy>("strict");
  const [sshKnownHosts, setSshKnownHosts] = useState("");
  const [sshPrivateKey, setSshPrivateKey] = useState("");
  const [sshKeyWarning, setSshKeyWarning] = useState<string | null>(null);
  const [sshProbeResult, setSshProbeResult] = useState<{ configKey: string; result: StudioSshProbeResult } | null>(null);
  const [probingSsh, setProbingSsh] = useState(false);
  const sshConfigKey = JSON.stringify([sshHostId, sshHostname, sshPort, sshUsername, sshWorkDir, sshPython, sshHostKeyPolicy, sshKnownHosts]);
  const [savedSshConfigKey, setSavedSshConfigKey] = useState("");
  const sshAutoProbedKeyRef = useRef("");
  const sshProbe = sshConfigKey === savedSshConfigKey && sshProbeResult?.configKey === savedSshConfigKey
    ? sshProbeResult.result
    : null;


  // Unsloth fine-tune form
  const [baseModel, setBaseModel] = useState<string>(() => initialDraft.baseModel ?? MODEL_STUDIO_DEFAULTS.baseModel);
  const [customModelSelected, setCustomModelSelected] = useState(() => initialDraft.customModelSelected ?? false);
  const [manifestId, setManifestId] = useState(() => initialDraft.manifestId ?? "");
  const [epochs, setEpochs] = useState(() => initialDraft.epochs ?? MODEL_STUDIO_DEFAULTS.epochs);
  const [loraR, setLoraR] = useState(() => initialDraft.loraR ?? MODEL_STUDIO_DEFAULTS.loraRank);
  const [learningRate, setLearningRate] = useState(() => initialDraft.learningRate ?? MODEL_STUDIO_DEFAULTS.learningRate);
  const [trainingObjective, setTrainingObjective] = useState(() => initialDraft.trainingObjective);
  const [draftBeta, setBeta] = useState(() => initialDraft.beta);
  const [preferenceSource, setPreferenceSource] = useState(() => initialDraft.preferenceSource ?? MODEL_STUDIO_DEFAULTS.preferenceSource);
  const [pairTraitFilter, setPairTraitFilter] = useState(() => initialDraft.pairTraitFilter ?? "");
  const [resumeFromCheckpoint, setResumeFromCheckpoint] = useState(() => initialDraft.resumeFromCheckpoint ?? "");
  const [qaResult, setPreferenceQa] = useState<StudioPreferenceExportResult | null>(null);
  const betaHintId = useId();
  const [lisaLayers, setLisaLayers] = useState(() => initialDraft.lisaLayers ?? MODEL_STUDIO_DEFAULTS.lisaLayers);
  const [vaccineVectorId, setVaccineVectorId] = useState(() => initialDraft.vaccineVectorId ?? "");

  // Contrastive pair & steering extraction form
  const [traitName, setTraitName] = useState(() => initialDraft.traitName ?? MODEL_STUDIO_DEFAULTS.steeringTrait);
  const [pairPrompt, setPairPrompt] = useState(() => initialDraft.pairPrompt ?? "");
  const [positiveResp, setPositiveResp] = useState(() => initialDraft.positiveResp ?? "");
  const [negativeResp, setNegativeResp] = useState(() => initialDraft.negativeResp ?? "");
  const [layerFraction, setLayerFraction] = useState(() => initialDraft.layerFraction ?? MODEL_STUDIO_DEFAULTS.layerFraction);

  useEffect(() => {
    saveStudioDraft(draftWsKey, {
      activeCell,
      gpuPowerOn,
      preferredGpuTarget,
      collapsedCells,
      baseModel,
      manifestId,
      customModelSelected,
      epochs,
      loraR,
      learningRate,
      trainingObjective,
      beta: draftBeta,
      preferenceSource,
      pairTraitFilter,
      resumeFromCheckpoint,
      colabGpuFallbackOrder,
      lisaLayers,
      vaccineVectorId,
      traitName,
      layerFraction,
      pairPrompt,
      positiveResp,
      negativeResp,
    }, true);
  }, [
    draftWsKey,
    activeCell,
    gpuPowerOn,
    preferredGpuTarget,
    collapsedCells,
    baseModel,
    manifestId,
    customModelSelected,
    epochs,
    loraR,
    learningRate,
    trainingObjective,
    draftBeta,
    preferenceSource,
    pairTraitFilter,
    resumeFromCheckpoint,
    colabGpuFallbackOrder,
    lisaLayers,
    vaccineVectorId,
    traitName,
    layerFraction,
    pairPrompt,
    positiveResp,
    negativeResp,
  ]);
  useEffect(() => () => flushStudioDraft(draftWsKey), [draftWsKey]);
  useEffect(() => setPreferenceQa(null), [preferenceSource, pairTraitFilter]);

  const refreshFlight = useRef<Promise<void> | null>(null);
  const refreshPending = useRef(false);
  const pairsPending = useRef(false);
  const overviewPending = useRef(false);
  const refreshSequence = useRef(0);
  const specsConfig = useRef<string | null>(null);
  const readyRef = useRef(ready);
  readyRef.current = ready;
  useEffect(() => () => {
    refreshSequence.current += 1;
    refreshPending.current = false;
  }, [ready]);

  const refreshAll = useCallback((includePairs = false, runsOnly = false): Promise<void> => {
    if (!readyRef.current || !mounted.current) return Promise.resolve();
    refreshSequence.current += 1;
    refreshPending.current = true;
    pairsPending.current ||= includePairs;
    overviewPending.current ||= !runsOnly;
    if (refreshFlight.current) return refreshFlight.current;
    refreshFlight.current = (async () => {
      try {
        let failure: unknown;
        while (refreshPending.current && readyRef.current && mounted.current) {
          refreshPending.current = false;
          const sequence = refreshSequence.current;
          const loadOverview = overviewPending.current;
          overviewPending.current = false;
          const loadPairs = pairsPending.current;
          pairsPending.current = false;
          const isCurrent = () => mounted.current && readyRef.current && sequence === refreshSequence.current;
          try {
            if (!loadOverview) {
              const result = await desktopIpc.studioRunsList();
              if (isCurrent()) {
                const finishedRun = (overviewRef.current?.runs ?? []).some((previous) =>
                  isActiveStudioStatus(previous.status) && result.runs.some((run) =>
                    run.run_id === previous.run_id && !isActiveStudioStatus(run.status)));
                setOverview((current) => current ? { ...current, runs: result.runs } : current);
                if (finishedRun) {
                  overviewPending.current = true;
                  refreshPending.current = true;
                }
              }
              failure = undefined;
              continue;
            }
            const ov = await desktopIpc.studioOverview();
            if (!isCurrent()) { pairsPending.current ||= loadPairs; overviewPending.current = true; continue; }
            const { active_runtime: _runtime, ...config } = ov.colab;
            const configKey = JSON.stringify(config);
            const [specResult, pairResult] = await Promise.allSettled([
              specsConfig.current !== configKey ? desktopIpc.studioColabSpecs() : null,
              loadPairs ? desktopIpc.studioPairsList("") : null,
            ]);
            if (!isCurrent()) { pairsPending.current ||= loadPairs; overviewPending.current = true; continue; }
            if (specResult.status === "rejected") throw specResult.reason;
            if (pairResult.status === "rejected") throw pairResult.reason;
            const specRes = specResult.value;
            const pairRes = pairResult.value;
            setOverview(ov);
            if (specRes) { setSpecs(specRes.specs); specsConfig.current = configKey; }
            if (pairRes) setPairs(pairRes.pairs);
            const previous = lastServerColabSnapshotRef.current;
            const colab = ov.colab;
            const reset = !colabInitRef.current || !previous;
            colabInitRef.current = true;
            lastServerColabSnapshotRef.current = colab;
            // Keep unsaved edits when a background refresh reports the same field.
            if (reset || previous.client_id !== colab.client_id) setClientId(colab.client_id);
            if (reset || previous.default_spec !== colab.default_spec) setDefaultSpec(colab.default_spec);
            if ((reset || previous.execution_mode !== colab.execution_mode) && (previous || !executionModeEdited.current)) {
              setExecutionMode(colab.execution_mode);
            }
            if (reset || previous.allow_gpu_fallback !== colab.allow_gpu_fallback) setAllowGpuFallback(Boolean(colab.allow_gpu_fallback));
            if (reset || previous.local_python !== colab.local_python) setLocalPython(colab.local_python || "");
            if (reset || previous.local_device !== colab.local_device) setLocalDevice(colab.local_device ?? "auto");
            if (reset || previous.idle_timeout_minutes !== colab.idle_timeout_minutes) setIdleTimeoutMinutes(colab.idle_timeout_minutes ?? 30);
            const runtime = colab.active_runtime;
            const priorRuntime = previous?.active_runtime;
            if (runtime?.active && (!priorRuntime?.active || runtime.spec_id !== priorRuntime.spec_id)) {
              setGpuPowerOn(true);
              setPreferredGpuTarget(`colab:${runtime.spec_id || colab.default_spec}`);
            } else if (priorRuntime?.active && !runtime?.active && !gpuPowerChangingRef.current) {
              setGpuPowerOn(false);
              setPreferredGpuTarget("");
            }
            if (reset || JSON.stringify(previous.ssh_host) !== JSON.stringify(colab.ssh_host)) {
              const ssh = ov.colab.ssh_host;
              setSshHostId(ssh?.host_id || "default");
              setSshHostname(ssh?.hostname || "");
              setSshPort(String(ssh?.port ?? 22));
              setSshUsername(ssh?.username || "root");
              setSshWorkDir(ssh?.remote_work_dir || "~/dataforge_studio");
              setSshPython(ssh?.remote_python || "python3");
              setSshHostKeyPolicy(ssh?.host_key_policy || "strict");
              setSshKnownHosts(ssh?.known_hosts_path || "");
              setSavedSshConfigKey(JSON.stringify([ssh?.host_id || "default", ssh?.hostname || "", String(ssh?.port ?? 22), ssh?.username || "root", ssh?.remote_work_dir || "~/dataforge_studio", ssh?.remote_python || "python3", ssh?.host_key_policy || "strict", ssh?.known_hosts_path || ""]));
            }
            const hashDataset = readDatasetParamFromHash();
            setManifestId((prev) => {
              if (hashDataset && ov.datasets.some((d) => d.manifestArtifactId === hashDataset)) {
                return hashDataset;
              }
              if (prev && ov.datasets.some((d) => d.manifestArtifactId === prev)) {
                return prev;
              }
              return ov.datasets[0]?.manifestArtifactId ?? "";
            });
            failure = undefined;
          } catch (error) {
            if (isCurrent()) failure = error;
            else { pairsPending.current ||= loadPairs; overviewPending.current ||= loadOverview; }
          }
        }
        if (failure) throw failure;
      } finally { refreshFlight.current = null; }
    })();
    return refreshFlight.current;
  }, []);

  const manualRefresh = () => {
    void refreshAll(true).catch((error) => {
      if (mounted.current) setErrorMsg(formatStudioError(error, t));
    });
  };

  useEffect(() => {
    void refreshAll(true).catch(() => {
      if (mounted.current) setErrorMsg(t("common.error.action"));
    });
  }, [ready, refreshAll, t]);

  useEffect(() => {
    if (!ready || !pairsRefreshNonce) return;
    void refreshAll(true).catch(() => undefined);
  }, [ready, pairsRefreshNonce, refreshAll]);

  useEffect(() => {
    const syncHashDataset = () => {
      const ds = readDatasetParamFromHash();
      if (ds) setManifestId(ds);
    };
    window.addEventListener("hashchange", syncHashDataset);
    return () => window.removeEventListener("hashchange", syncHashDataset);
  }, []);

  const hasActiveRun = (overview?.runs ?? []).some((run) => isActiveStudioStatus(run.status));
  const hasCompletedFinetune = (overview?.runs ?? []).some(
    (run) => run.kind === "finetune" && run.status === "completed",
  );

  const hasActiveRuntime = Boolean(overview?.colab.active_runtime?.active);
  useEffect(() => {
    if (!ready || (!hasActiveRun && !hasActiveRuntime)) return;
    let active = true;
    let timer = 0;
    const delay = hasActiveRun ? 1500 : 30_000;
    const poll = async () => {
      try { await refreshAll(false, hasActiveRun); } catch { /* A later tick can recover from a transient failure. */ }
      if (active) timer = window.setTimeout(poll, delay);
    };
    timer = window.setTimeout(poll, delay);
    return () => { active = false; window.clearTimeout(timer); };
  }, [ready, hasActiveRun, hasActiveRuntime, refreshAll]);

  const autoDisconnectingRef = useRef(false);
  useEffect(() => {
    const activeRuntime = overview?.colab.active_runtime;
    if (!ready || !activeRuntime?.active) return;
    const timeoutMin = activeRuntime.idle_timeout_minutes ?? 0;
    if (timeoutMin <= 0) return;

    const triggerAutoDisconnect = () => {
      if (autoDisconnectingRef.current) return;
      autoDisconnectingRef.current = true;
      void desktopIpc
        .studioColabDisconnect(false)
        .then(() => {
          if (!mounted.current) return;
          const msg = t("studio.disconnectDone");
          setNotice(msg);
          pushToast({ kind: "info", title: msg });
          appendOutput({ level: "info", source: "colab", message: msg });
          return refreshAll().catch(() => undefined);
        })
        .catch(() => undefined)
        .finally(() => {
          autoDisconnectingRef.current = false;
        });
    };

    if (activeRuntime.expired) {
      triggerAutoDisconnect();
      return;
    }

    const remainingSecs = activeRuntime.expires_in_seconds ?? timeoutMin * 60;
    const delayMs = Math.max(1000, remainingSecs * 1000 + 500);
    const disconnectTimer = window.setTimeout(triggerAutoDisconnect, delayMs);
    return () => {
      window.clearTimeout(disconnectTimer);
    };
  }, [
    ready,
    overview?.colab.active_runtime?.active,
    overview?.colab.active_runtime?.expired,
    overview?.colab.active_runtime?.idle_timeout_minutes,
    overview?.colab.active_runtime?.expires_in_seconds,
    refreshAll,
    t,
  ]);

  const gpuPowerOnRef = useRef(gpuPowerOn);
  const gpuPowerChangingRef = useRef(false);
  gpuPowerOnRef.current = gpuPowerOn;
  const lastHandledGpuOpRef = useRef<string | null>(null);
  const applyGpuSyncRef = useRef<(opId: string, action: { power?: "on" | "off" | "toggle"; target?: string }) => void>(() => undefined);

  useEffect(() => {
    if (!ready) return;
    return subscribeRefreshScopes(["studio", "workspace"], (event) => {
      void refreshAll(event.method.includes("pairs")).catch(() => undefined);
    });
  }, [ready, refreshAll]);

  useEffect(() => {
    return subscribeAgentPageSync((event) => {
      if (event.gpuAction?.power) {
        applyGpuSyncRef.current(event.opId, event.gpuAction);
      }
    });
  }, []);

  useEffect(() => {
    if (!pendingGpuAction?.power) return;
    applyGpuSyncRef.current(pendingGpuAction.id, pendingGpuAction);
    onConsumePendingGpuAction?.(pendingGpuAction.id);
  }, [pendingGpuAction, onConsumePendingGpuAction]);

  useEffect(() => {
    if (!ready) return;
    return subscribeStudioRefresh(() => {
      void refreshAll(false, false).catch(() => undefined);
    }, canListenTauriEvents());
  }, [ready, refreshAll]);

  async function cancelActiveRun(runId: string) {
    if (cancellingRunId) return;
    setCancellingRunId(runId);
    setErrorMsg(null);
    setNotice(null);
    try {
      await desktopIpc.studioRunCancel(runId);
      if (!mounted.current) return;
      const msg = `${t("studio.runCancelled")}: ${runId}`;
      setNotice(msg);
      pushToast({ kind: "info", title: t("toast.runCancelled"), detail: runId });
      appendOutput({ level: "info", source: "studio", message: msg });
      await refreshAll();
    } catch (err) {
      setErrorMsg(formatStudioError(err, t));
    } finally {
      setCancellingRunId(null);
    }
  }

  async function runBusy(fn: () => Promise<void>, refreshPairs = false) {
    if (busy) return;
    setBusy(true);
    setErrorMsg(null);
    setNotice(null);
    try {
      await fn();
      if (!mounted.current) return;
      await refreshAll(refreshPairs);
    } catch (err) {
      setErrorMsg(formatStudioError(err, t));
    } finally {
      setBusy(false);
    }
  }

  const isSshReady =
    executionMode === "ssh_remote" &&
    Boolean(overview?.colab.ssh?.configured) &&
    Boolean(overview?.colab.ssh?.has_key);

  const probeLocalHardware = useCallback(() => {
    setProbingLocal(true);
    setErrorMsg(null);
    void desktopIpc
      .studioLocalProbe(localPython.trim() || undefined)
      .then((res) => setLocalProbe(res))
      .catch((err) => setErrorMsg(formatStudioError(err, t)))
      .finally(() => setProbingLocal(false));
  }, [localPython, t]);

  const probeSshHardware = useCallback(() => {
    if (sshConfigKey !== savedSshConfigKey) return;
    setProbingSsh(true);
    setErrorMsg(null);
    void desktopIpc
      .studioSshProbe(sshHostId.trim() || undefined)
      .then((result) => setSshProbeResult({ configKey: savedSshConfigKey, result }))
      .catch((err) => setErrorMsg(formatStudioError(err, t)))
      .finally(() => setProbingSsh(false));
  }, [savedSshConfigKey, sshConfigKey, sshHostId, t]);

  useEffect(() => {
    if (!ready || !isLocalExecutionMode(executionMode) || localProbe || probingLocal || localAutoProbedRef.current) return;
    localAutoProbedRef.current = true;
    probeLocalHardware();
  }, [ready, executionMode, localProbe, probingLocal, probeLocalHardware]);

  useEffect(() => {
    if (!ready || executionMode !== "ssh_remote" || !isSshReady || sshConfigKey !== savedSshConfigKey
      || sshProbe || probingSsh || sshAutoProbedKeyRef.current === savedSshConfigKey) return;
    sshAutoProbedKeyRef.current = savedSshConfigKey;
    probeSshHardware();
  }, [ready, executionMode, isSshReady, sshConfigKey, savedSshConfigKey, sshProbe, probingSsh, probeSshHardware]);

  // Keep the estimator hook mounted when workspace readiness changes.
  const seq2seq = isSeq2SeqModelName(baseModel);
  const effectiveTrainingObjective = seq2seq ? "sft" : trainingObjective ?? "sft";
  const validLoraRank = isPositiveInteger(Number(loraR));
  const mlxTraining = executionMode === "local_mlx";
  const proPayload = Object.keys(proOverrides).length ? { pro_config: proOverrides } : {};
  const targetFamily: TrainingTargetFamily = mlxTraining ? "text_mlx" : seq2seq ? "text_seq2seq" : "text_causal";
  const estimatePayload = {
    baseModel: baseModel.trim(),
    objective: effectiveTrainingObjective,
    targetFamily,
    ...(validLoraRank ? { loraR: Number(loraR) } : {}),
    ...(estimatorContextLength ? { maxSeqLength: Number(estimatorContextLength) } : {}),
    ...(availableVram ? { availableVramGb: Number(availableVram) } : {}),
    ...proPayload,
  };
  const validEstimate = ready && Boolean(baseModel.trim()) && validLoraRank
    && (!estimatorContextLength || isPositiveInteger(Number(estimatorContextLength)))
    && (!availableVram || (Number.isFinite(Number(availableVram)) && Number(availableVram) > 0));
  const { estimate, estimatingVram, estimateVram, canEstimate, supported } = useVramEstimate(
    estimatePayload, validEstimate, !backend || backend.state === "connected" ? vramSession : undefined,
  );

  if (!ready) {
    return (
      <ColabCell index={1} status="idle">
        <p className="d5-empty">{t("empty.studio.body")}</p>
        {onChooseWorkspace && (
          <div className="studio-empty-actions">
            <button
              className="primary-action"
              type="button"
              onClick={onChooseWorkspace}
              disabled={backend ? backend.state !== "connected" : false}
            >
              {t("home.openWorkspace")}
            </button>
            {workspace?.state === "missing" && onInitializeWorkspace && (
              <button
                className="secondary-action"
                type="button"
                onClick={onInitializeWorkspace}
              >
                {t("home.createWorkspace")}
              </button>
            )}
          </div>
        )}
      </ColabCell>
    );
  }

  const hasRuns = (overview?.runs.length ?? 0) > 0;
  const activeFinetuneRun = (overview?.runs ?? []).find(
    (run) => run.kind === "finetune" && isActiveStudioStatus(run.status),
  );
  const studioTabs: { id: StudioCellTab; label: string }[] = [
    { id: "all", label: t("studio.cellAll") },
    { id: "models", label: t("studio.cellModels") },
    { id: "finetune", label: t("studio.cellFinetune") },
    { id: "steering", label: t("studio.cellSteering") },
    ...(hasRuns ? [{ id: "runs" as const, label: t("studio.cellRuns") }] : []),
  ];
  const studioRuntimeBadge = !gpuPowerOn
    ? "GPU OFF"
    : executionMode === "local_mlx"
      ? "APPLE MLX"
      : executionMode === "ssh_remote"
        ? `SSH${overview?.colab.ssh?.configured ? ` (${overview.colab.ssh.target})` : ""}`
        : executionMode === "local"
          ? (localProbe?.accelerator?.toUpperCase() || "LOCAL")
          : (overview?.colab.connected ? "COLAB GPU" : "COLAB");

  const isColabMode = !isLocalExecutionMode(executionMode) && executionMode !== "ssh_remote";
  const isLocalInfraReady = isLocalExecutionMode(executionMode) && Boolean(localProbe);
  const isSshInfraReady = executionMode === "ssh_remote" && isSshReady && Boolean(sshProbe?.reachable);
  const isColabInfraReady = isColabMode && Boolean(overview?.colab.connected);
  const showResourceMonitor = activeCell !== "models" && (isLocalInfraReady || isSshInfraReady || isColabInfraReady);
  const showColabSurface = isColabMode && (!overview?.colab.connected || fineTuneConfig === "colab");

  function changeExecutionMode(mode: StudioExecutionMode) {
    if (mode === executionMode) return;
    executionModeEdited.current = true;
    setExecutionMode(mode);
    setPreferredGpuTarget("");
    setFineTuneConfig(null);
    setColabNeedsClientId(false);
  }

  const studioCellIds = hasRuns ? ["finetune", "steering", "runs"] : ["finetune", "steering"];
  const allStudioCollapsed = studioCellIds.every((id) => collapsedCells.includes(id));

  function toggleStudioCell(id: string) {
    setCollapsedCells((prev) => (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]));
  }

  function toggleCollapseAllStudio() {
    setCollapsedCells(allStudioCollapsed ? [] : studioCellIds);
  }

  function clearStudioOutputs() {
    setNotice(null);
    setErrorMsg(null);
    setHideTelemetryOutputs((prev) => !prev);
  }

  async function handleToggleGpuPower(nextOn: boolean, overrideTargetKey?: string) {
    if (busy || gpuPowerChangingRef.current) return;
    gpuPowerChangingRef.current = true;
    setBusy(true);
    const options = buildGpuTargetOptions(localProbe, specs, executionMode, sshProbe, overview?.colab.ssh?.target);
    const desiredKey = overrideTargetKey || preferredGpuTarget;
    const targetKey =
      desiredKey && options.some((opt) => opt.key === desiredKey)
        ? desiredKey
        : defaultGpuTargetKey(options, executionMode, localDevice, defaultSpec);
    const target = options.find((opt) => opt.key === targetKey) ?? options[0];

    setErrorMsg(null);
    setNotice(null);
    try {
      if (!nextOn) {
        const cancellations = await Promise.allSettled((overview?.runs ?? [])
          .filter((run) => isActiveStudioStatus(run.status))
          .map((run) => desktopIpc.studioRunCancel(run.run_id)));
        const failed = cancellations.find((result) => result.status === "rejected");
        if (failed?.status === "rejected") throw failed.reason;
        if (!mounted.current) return;
        if (executionMode !== "ssh_remote" && overview?.colab.active_runtime?.active) {
          await desktopIpc.studioColabDisconnect(false);
          if (!mounted.current) return;
        }
        const offMode: StudioExecutionMode = isLocalExecutionMode(executionMode) ? "local" : executionMode === "ssh_remote" ? "ssh_remote" : "notebook_fallback";
        const offDev: StudioLocalDevicePreference = isLocalExecutionMode(executionMode) ? "cpu" : localDevice;
        await desktopIpc
          .studioColabConfigure(clientId.trim(), defaultSpec, offMode, allowGpuFallback, localPython.trim(), offDev, idleTimeoutMinutes);
        if (!mounted.current) return;
        setExecutionMode(offMode);
        setLocalDevice(offDev);
        setPreferredGpuTarget(targetKey);
        setGpuPowerOn(false);
        const msg = t("studio.gpuTurnedOffToast");
        setNotice(msg);
        pushToast({ kind: "info", title: msg });
        appendOutput({ level: "info", source: "studio", message: msg });
      } else {
        if (executionMode === "ssh_remote") {
          await desktopIpc.studioColabConfigure(clientId.trim(), defaultSpec, "ssh_remote", allowGpuFallback, localPython.trim(), localDevice, idleTimeoutMinutes);
          if (!mounted.current) return;
        } else if (target?.mode === "local_mlx") {
          await desktopIpc
            .studioColabConfigure(clientId.trim(), defaultSpec, "local_mlx", allowGpuFallback, localPython.trim(), "mps");
          if (!mounted.current) return;
          setExecutionMode("local_mlx");
          setLocalDevice("mps");
          void desktopIpc
            .studioLocalProbe(localPython.trim() || undefined)
            .then((res) => setLocalProbe(res))
            .catch(() => undefined);
        } else if (target?.mode === "local") {
          const nextDev = target.localDevice ?? "mps";
          await desktopIpc
            .studioColabConfigure(clientId.trim(), defaultSpec, "local", allowGpuFallback, localPython.trim(), nextDev);
          if (!mounted.current) return;
          setExecutionMode("local");
          setLocalDevice(nextDev);
          void desktopIpc
            .studioLocalProbe(localPython.trim() || undefined)
            .then((res) => setLocalProbe(res))
            .catch(() => undefined);
        } else {
          const nextSpec = target?.specId ?? defaultSpec;
          await desktopIpc
            .studioColabConfigure(clientId.trim(), nextSpec, "colab_api", allowGpuFallback,
              undefined, undefined, undefined, colabGpuFallbackOrder);
          if (!mounted.current) return;
          setExecutionMode("colab_api");
          setDefaultSpec(nextSpec);
        }
        setGpuPowerOn(true);
        const msg = t("studio.gpuTurnedOnToast", { target: target?.label ?? defaultSpec });
        setNotice(msg);
        pushToast({ kind: "success", title: msg });
        appendOutput({ level: "success", source: "studio", message: msg });
      }
      await refreshAll().catch(() => undefined);
    } catch (err) {
      if (mounted.current) setErrorMsg(formatStudioError(err, t));
    } finally {
      gpuPowerChangingRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  applyGpuSyncRef.current = (opId, action) => {
    if (opId && lastHandledGpuOpRef.current === opId) return;
    if (opId) lastHandledGpuOpRef.current = opId;
    if (action.target) {
      setPreferredGpuTarget(action.target);
    }
    const nextOn =
      action.power === "on"
        ? true
        : action.power === "off"
          ? false
          : !gpuPowerOnRef.current;
    void handleToggleGpuPower(nextOn, action.target);
  };

  const isPreferenceTraining = effectiveTrainingObjective !== "sft";
  const usesPreferencePairs = isPreferenceTraining && preferenceSource === "pairs";
  const preferenceTrait = pairTraitFilter.trim();
  const trainingDataReady = usesPreferencePairs
    ? pairs.some((pair) => !preferenceTrait || pair.trait === preferenceTrait)
    : Boolean(manifestId);
  const beta = draftBeta ?? "0.1";
  const parsedBeta = Number(beta);
  const validBeta = isPreferenceBeta(parsedBeta);
  const validEpochs = isPositiveInteger(Number(epochs));
  const checkpointPath = resumeFromCheckpoint.trim();
  const fineTuneTargetKey = mlxTraining ? "studio.modeLocalMlx"
    : executionMode === "local" ? "studio.ft.tabLocal"
    : executionMode === "ssh_remote" ? "studio.ft.tabSsh"
    : "studio.ft.tabColab";
  const unsupportedMlxTraining = mlxTraining && (isPreferenceTraining || Boolean(checkpointPath));
  const qaWarnings = qaResult ? [
    ["studio.preferenceQaIdentical", qaResult.qa.identical_response_count],
    ["studio.preferenceQaEmptyFields", qaResult.qa.empty_fields_count ?? 0],
    ["studio.preferenceQaDuplicatePrompts", qaResult.qa.duplicate_prompt_count ?? 0],
    ["studio.preferenceQaLengthRatio", qaResult.qa.length_ratio_warnings ?? 0],
  ] as const : [];
  const workspaceOrder = overview?.colab.colab_gpu_fallback_order;
  const savedFallbackOrder = Array.isArray(workspaceOrder) ? workspaceOrder : DEFAULT_COLAB_GPU_FALLBACK_ORDER;
  const launchDisabled = busy || !gpuPowerOn || !trainingDataReady || !baseModel.trim()
    || !validEpochs || !validLoraRank || unsupportedMlxTraining || (isPreferenceTraining && !validBeta);
  const notebookExportDisabled = busy || exportingNotebook || !baseModel.trim() || !validEpochs || !validLoraRank
    || (isPreferenceTraining && (!validBeta || !trainingDataReady));
  const finetuneOptions = {
    ...(trainingObjective ? { trainingObjective: effectiveTrainingObjective } : {}),
    ...(isPreferenceTraining ? { preferenceSource } : {}),
    ...(isPreferenceTraining && validBeta ? { beta: parsedBeta } : {}),
    ...(isPreferenceTraining && preferenceTrait ? { pairTraitFilter: preferenceTrait } : {}),
    ...(checkpointPath ? { resumeFromCheckpoint: checkpointPath } : {}),
    ...(colabGpuFallbackOrder ? { colabGpuFallbackOrder } : {}),
  };
  const whisperLaunchDisabled = busy || !gpuPowerOn || mlxTraining || !whisperBundle.trim() || !whisperModel.trim()
    || !isPositiveInteger(Number(whisperDuration));

  function setProValue<K extends keyof ProTrainingConfig>(key: K, value: ProTrainingConfig[K]) {
    setProOverrides((current) => {
      const next = { ...current };
      if (value === undefined) delete next[key];
      else next[key] = value;
      return next;
    });
  }

  function changeTargetModules(value: string) {
    setTargetModules(value);
    const modules = value.trim();
    const preset = TARGET_MODULE_PRESETS.find((choice) => choice === modules);
    setProValue("target_modules", modules ? preset ?? modules.split(",").map((item) => item.trim()) : undefined);
  }

  async function exportProTrainingPreset() {
    if (workingOnPreset) return;
    setWorkingOnPreset(true);
    setProPresetError(null);
    try {
      const hyperparameters: TrainingPresetHyperparameters = {
        ...importedPresetMeta?.hyperparameters,
        epochs, lora_r: loraR, learning_rate: learningRate, lisa_layers: lisaLayers, runtime_spec: defaultSpec,
        training_objective: effectiveTrainingObjective, preference_source: preferenceSource,
        pair_trait_filter: preferenceTrait,
        ...(isPreferenceTraining ? { beta } : {}),
      };
      if (!isPreferenceTraining) delete hyperparameters.beta;
      readTextPresetSettings(hyperparameters);
      const { preset_json: json } = await desktopIpc.studioExportTrainingPreset({
        ...importedPresetMeta, ...proPayload, targetFamily, hyperparameters,
      });
      if (!mounted.current) return;
      if (typeof json !== "string") throw new Error();
      setProPresetDraft(json);
      downloadStudioFile(json, "dataforge-training-preset.json", "application/json");
    } catch (err) {
      if (mounted.current) setProPresetError(err instanceof DesktopIpcError ? formatStudioError(err, t) : t("studio.presetInvalid"));
    } finally {
      if (mounted.current) setWorkingOnPreset(false);
    }
  }

  async function importProTrainingPreset() {
    if (workingOnPreset || !proPresetDraft?.trim()) return;
    setWorkingOnPreset(true);
    setProPresetError(null);
    try {
      const preset = await desktopIpc.studioImportTrainingPreset({ presetJson: proPresetDraft });
      if (!mounted.current) return;
      if (preset.target_family === "vlm" || preset.target_family === "whisper") {
        setProPresetError(t("studio.pro.presetTextOnly"));
        return;
      }
      const { name, notes, hyperparameters } = preset;
      const settings = readTextPresetSettings(hyperparameters);
      const target = preset.pro_config.target_modules;
      setImportedPresetMeta({ name, notes, hyperparameters });
      setProOverrides(preset.pro_config);
      setTargetModules(Array.isArray(target) ? target.join(", ") : target ?? "");
      if (settings.epochs !== undefined) setEpochs(settings.epochs);
      if (settings.loraR !== undefined) setLoraR(settings.loraR);
      if (settings.learningRate !== undefined) setLearningRate(settings.learningRate);
      if (settings.lisaLayers !== undefined) setLisaLayers(settings.lisaLayers);
      if (settings.runtimeSpec !== undefined) setDefaultSpec(settings.runtimeSpec);
      if (settings.objective !== undefined) setTrainingObjective(settings.objective);
      if (settings.source !== undefined) setPreferenceSource(settings.source);
      if (settings.trait !== undefined) setPairTraitFilter(settings.trait);
      if (settings.beta !== undefined) setBeta(settings.beta);
      setPreferenceQa(null);
      setProPresetDraft(null);
      pushToast({ kind: "success", title: t("studio.presetApplied") });
    } catch (err) {
      if (mounted.current) setProPresetError(err instanceof DesktopIpcError ? formatStudioError(err, t) : t("studio.presetInvalid"));
    } finally {
      if (mounted.current) setWorkingOnPreset(false);
    }
  }

  function announceTrainingRun(run: StudioRun) {
    if (!mounted.current) return;
    setHideTelemetryOutputs(false);
    const msg = `${t("studio.runCreated")}: ${run.run_id} (${run.status})`;
    setNotice(msg);
    pushToast({ kind: "success", title: t("toast.runLaunched"), detail: run.run_id });
    appendOutput({ level: "success", source: "studio", message: msg });
  }

  function launchWhisper() {
    if (whisperLaunchDisabled || gpuPowerChangingRef.current) return;
    void runBusy(async () => {
      const { run } = await desktopIpc.studioWhisperFinetuneLaunch({
        bundleId: whisperBundle.trim(),
        baseModel: whisperModel.trim(),
        ...(whisperLanguage.trim() ? { language: whisperLanguage.trim() } : {}),
        task: whisperTask,
        maxDurationMs: Number(whisperDuration),
        executionMode,
        runtimeSpec: defaultSpec,
      });
      announceTrainingRun(run);
    });
  }

  function launchFinetune() {
    if (launchDisabled || gpuPowerChangingRef.current) return;
    void runBusy(async () => {
      const res = await desktopIpc.studioFinetuneLaunch({
        baseModel: baseModel.trim(),
        manifestArtifactId: usesPreferencePairs ? "" : manifestId,
        epochs: String(Number(epochs)),
        loraR: String(Number(loraR)),
        learningRate,
        runtimeSpec: defaultSpec,
        executionMode,
        vaccineVectorId,
        ...finetuneOptions,
        ...proPayload,
        ...(Number(lisaLayers) > 0 ? { lisaLayers } : {}),
      });
      announceTrainingRun(res.run);
    });
  }

  function exportPreferencePairs() {
    if (!usesPreferencePairs) return;
    void runBusy(async () => {
      setPreferenceQa(null);
      const result = await desktopIpc.studioPairsExportPreference({ traitName: preferenceTrait || undefined });
      if (mounted.current) setPreferenceQa(result);
    });
  }

  function extractSteeringVector() {
    if (busy || !gpuPowerOn || gpuPowerChangingRef.current || pairs.length === 0 || !traitName.trim()) return;
    void runBusy(async () => {
      const res = await desktopIpc.studioSteeringExtract({
        baseModel: baseModel.trim(),
        traitName: traitName.trim(),
        layerFraction,
        runtimeSpec: defaultSpec,
        executionMode,
      });
      if (!mounted.current) return;
      setHideTelemetryOutputs(false);
      const msg = `${t("studio.vectorExtracted")}: ${res.vector.vector_id}`;
      setNotice(msg);
      pushToast({ kind: "success", title: msg });
      appendOutput({ level: "success", source: "steering", message: msg });
    });
  }

  async function handleDisconnectRuntime() {
    if (busy || disconnectingRuntime) return;
    setDisconnectingRuntime(true);
    setErrorMsg(null);
    setNotice(null);
    try {
      await desktopIpc.studioColabDisconnect(false);
      if (!mounted.current) return;
      const msg = t("studio.disconnectDone");
      setNotice(msg);
      pushToast({ kind: "info", title: msg });
      appendOutput({ level: "info", source: "colab", message: msg });
      await refreshAll();
    } catch (err) {
      setErrorMsg(formatStudioError(err, t));
    } finally {
      setDisconnectingRuntime(false);
    }
  }

  async function handleColabConnect() {
    if (busy || colabConnecting) return;
    setColabConnecting(true);
    setErrorMsg(null);
    setNotice(null);
    try {
      const res = await desktopIpc.studioColabLogin(clientId.trim(), false);
      if (!mounted.current) return;
      if (res?.connected) {
        setClientId(res.client_id);
        setExecutionMode((mode) => (mode === "notebook_fallback" ? "colab_api" : mode));
      }
      setColabNeedsClientId(false);
      setNotice(t("studio.colabLoginSuccess"));
      await refreshAll();
    } catch (err) {
      if ((err instanceof DesktopIpcError && err.diagnostic.code === "DF618")
        || (err instanceof Error && err.message.includes("DF618"))) {
        setColabNeedsClientId(true);
      }
      setErrorMsg(formatStudioError(err, t));
    } finally {
      setColabConnecting(false);
    }
  }

  async function handleExportNotebook() {
    if (notebookExportDisabled) return;
    setExportingNotebook(true);
    setErrorMsg(null);
    setNotice(null);
    try {
      const res = await desktopIpc.studioNotebookExport({
        baseModel: baseModel.trim(),
        manifestArtifactId: usesPreferencePairs ? "" : manifestId,
        epochs: String(Number(epochs)),
        loraR: String(Number(loraR)),
        learningRate,
        runtimeSpec: defaultSpec,
        vaccineVectorId,
        lisaLayers,
        scratchpadCode: "",
        ...finetuneOptions,
        ...proPayload,
      });
      if (!mounted.current) return;
      downloadStudioFile(res.notebook_json, res.filename, "application/x-ipynb+json");
      const msg = t("studio.exportIpynbDone", { path: res.relative_path });
      setNotice(msg);
      pushToast({ kind: "success", title: msg });
      appendOutput({ level: "success", source: "colab", message: msg });
    } catch (err) {
      setErrorMsg(formatStudioError(err, t));
    } finally {
      setExportingNotebook(false);
    }
  }

  const finetunePresetJson = showFinetuneCode ? JSON.stringify(
    {
      baseModel: baseModel.trim(),
      epochs,
      loraR,
      learningRate,
      lisaLayers,
      runtimeSpec: defaultSpec,
      executionMode,
      ...finetuneOptions,
      ...(preferenceSource !== "pairs" && { preferenceSource }),
      ...(preferenceTrait && { pairTraitFilter: preferenceTrait }),
      ...(vaccineVectorId ? { vaccineVectorId } : {}),
    },
    null,
    2,
  ) : "";

  async function copyFinetunePreset() {
    try {
      if (!navigator.clipboard?.writeText) return;
      await navigator.clipboard.writeText(finetunePresetJson);
      pushToast({ kind: "info", title: t("studio.presetCopied") });
    } catch { /* Clipboard access can be denied by the webview. */ }
  }

  function applyFinetunePreset() {
    if (busy) return;
    try {
      const parsed = JSON.parse(presetJsonDraft) as Record<string, unknown>;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("invalid");
      const { baseModel: model, runtimeSpec, executionMode: mode, vaccineVectorId: vaccine } = parsed;
      const {
        trainingObjective: objective, beta: presetBeta, preferenceSource: source = "pairs",
        pairTraitFilter: trait = "", resumeFromCheckpoint: checkpoint = "", colabGpuFallbackOrder: fallbackOrder,
      } = parsed;
      const presetBetaText = typeof presetBeta === "string" ? presetBeta.trim() : presetBeta;
      const modes: readonly unknown[] = ["colab_api", "notebook_fallback", "local", "local_mlx", "ssh_remote"];
      if (typeof model !== "string" || !model.trim()
        || typeof runtimeSpec !== "string" || !runtimeSpec.trim()
        || !modes.includes(mode)
        || (vaccine !== undefined && typeof vaccine !== "string")) throw new Error("invalid");
      if ((objective !== undefined && objective !== "sft" && objective !== "dpo" && objective !== "orpo")
        || (source !== "pairs" && source !== "dataset")
        || (presetBeta !== undefined && ((typeof presetBeta !== "number" && typeof presetBeta !== "string")
          || !isPreferenceBeta(Number(presetBetaText))))
        || typeof trait !== "string" || typeof checkpoint !== "string"
        || (fallbackOrder !== undefined && (!Array.isArray(fallbackOrder) || fallbackOrder.length === 0
          || !fallbackOrder.every((gpu) => COLAB_FALLBACK_GPUS.includes(gpu))
          || new Set(fallbackOrder).size !== fallbackOrder.length))) throw new Error("invalid");
      for (const key of ["epochs", "loraR", "learningRate", "lisaLayers"] as const) {
        const value = parsed[key];
        if ((typeof value !== "number" && typeof value !== "string")
          || (typeof value === "string" && !value.trim())) throw new Error("invalid");
        const number = Number(value);
        if ((key === "epochs" || key === "loraR") ? !isPositiveInteger(number)
          : key === "lisaLayers" ? !Number.isSafeInteger(number) || number < 0
          : !Number.isFinite(number) || number <= 0) {
          throw new Error("invalid");
        }
      }
      // Validate the entire preset before changing any live form state.
      setBaseModel(model.trim());
      setCustomModelSelected(!MODEL_PRESETS.some((p) => p.id === model.trim()));
      setEpochs(String(Number(parsed.epochs)));
      setLoraR(String(Number(parsed.loraR)));
      setLearningRate(String(parsed.learningRate));
      setLisaLayers(String(parsed.lisaLayers));
      setDefaultSpec(runtimeSpec.trim());
      setExecutionMode(mode as StudioExecutionMode);
      setVaccineVectorId(typeof vaccine === "string" ? vaccine.trim() : "");
      setTrainingObjective(objective);
      setBeta(presetBetaText === undefined ? undefined : String(presetBetaText));
      setPreferenceSource(source);
      setPairTraitFilter(trait.trim());
      setResumeFromCheckpoint(checkpoint.trim());
      setColabGpuFallbackOrder(fallbackOrder);
      setPreferenceQa(null);
      setPresetImportError(null);
      setPresetImportOpen(false);
      pushToast({ kind: "success", title: t("studio.presetApplied") });
    } catch {
      setPresetImportError(t("studio.presetInvalid"));
    }
  }

  const renderExecutionModeField = (label = t("studio.executionMode")) => (
    <label className="studio-field">
      <span>{label}</span>
      <select
        value={executionMode}
        onChange={(e) => changeExecutionMode(e.currentTarget.value as StudioExecutionMode)}
        disabled={busy}
      >
        <option value="notebook_fallback">{t("studio.modeNotebook")}</option>
        <option value="colab_api">{t("studio.modeColabApi")}</option>
        <option value="local">{t("studio.modeLocal")}</option>
        <option value="local_mlx">{t("studio.modeLocalMlx")}</option>
        <option value="ssh_remote">{t("studio.modeSshRemote")}</option>
      </select>
    </label>
  );

  return (
    <div className={`studio-stack ${activeCell === "models" ? "is-model-hub" : ""}`.trim()}>
      <NotebookToolbar
        tabs={studioTabs}
        active={activeCell}
        onSelect={setActiveCell}
        ariaLabel={t("studio.cellsAria")}
        runtimeBadge={studioRuntimeBadge}
        allCollapsed={allStudioCollapsed}
        onToggleCollapseAll={toggleCollapseAllStudio}
        collapseAllLabel={t("studio.collapseAll")}
        expandAllLabel={t("studio.expandAll")}
        onClearOutputs={clearStudioOutputs}
        clearOutputsLabel={t("studio.clearOutputs")}
        onRuntimeClick={() => {
          setActiveCell("finetune");
          resourceRef.current?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
        }}
        onColabSetupClick={() => {
          if (activeCell !== "all" && activeCell !== "finetune") setActiveCell("finetune");
          if (collapsedCells.includes("finetune")) {
            setCollapsedCells((prev) => prev.filter((id) => id !== "finetune"));
          }
          if (!isColabMode) {
            executionModeEdited.current = true;
            setExecutionMode(overview?.colab.connected ? "colab_api" : "notebook_fallback");
            setPreferredGpuTarget("");
            setFineTuneConfig("colab");
          } else {
            setFineTuneConfig((prev) => (prev === "colab" ? null : "colab"));
          }
        }}
        colabSetupLabel={t("studio.colabGearSetup")}
        colabSetupActive={showColabSurface}
      />
      {showResourceMonitor && (
        <div ref={resourceRef}>
          <ResourceMonitorStrip
            executionMode={executionMode}
            localDevice={localDevice}
            defaultSpec={defaultSpec}
            localProbe={localProbe}
            specs={specs}
            latestRun={overview?.runs.find((run) => run.execution_mode === executionMode) ?? null}
            gpuPowerOn={gpuPowerOn}
            preferredGpuTarget={preferredGpuTarget}
            onChangePreferredGpuTarget={setPreferredGpuTarget}
            onToggleGpuPower={(nextOn) => void handleToggleGpuPower(nextOn)}
            sshProbe={sshProbe}
            sshTarget={overview?.colab.ssh?.target}
            onReprobeLocal={isLocalExecutionMode(executionMode) ? probeLocalHardware : executionMode === "ssh_remote" ? probeSshHardware : undefined}
            busy={busy || (isLocalExecutionMode(executionMode) ? probingLocal : executionMode === "ssh_remote" && probingSsh)}
          />
        </div>
      )}
      {notice && <div className="source-result" role="status">{notice}</div>}
      {errorMsg && <div className="action-error" role="alert">{errorMsg}</div>}

      {(activeCell === "all" || activeCell === "models") && (
        <Suspense fallback={null}>
          <HuggingFaceHubSearchPullPanel
            ready={ready}
            onSelectBaseModel={(modelPath) => {
              setCustomModelSelected(true);
              setBaseModel(modelPath);
              setActiveCell("finetune");
              pushToast({ kind: "info", title: t("studio.hf.baseModelSelected", { model: modelPath }) });
            }}
          />
        </Suspense>
      )}

      {(activeCell === "all" || activeCell === "finetune") && (
      <ColabCell
        index={1}
        status={hasCompletedFinetune ? "done" : trainingDataReady ? "active" : "idle"}
        ariaLabelledBy="unsloth-ft-title"
        onRun={launchFinetune}
        onStop={activeFinetuneRun ? () => void cancelActiveRun(activeFinetuneRun.run_id) : undefined}
        running={Boolean(activeFinetuneRun)}
        runDisabled={launchDisabled}
        runLabel={`${t("studio.cellRun")}: ${t("studio.finetuneTitle")}`}
        stopLabel={t("studio.cellStop")}
        collapsed={collapsedCells.includes("finetune")}
        onToggleCollapse={() => toggleStudioCell("finetune")}
        collapseLabel={t("studio.cellCollapse")}
        expandLabel={t("studio.cellExpand")}
        collapsedTitle={t("studio.finetuneTitle")}
      >
        <div className="d5-toolbar">
          <div className="d5-inline-head">
            <h2 id="unsloth-ft-title">{t("studio.finetuneTitle")}</h2>
            <InfoPopover label={t("studio.infoPopoverLabel")} text={t("studio.finetuneSubtitle")} />
          </div>
          <div className="d5-actions">
            <button
              type="button"
              className="secondary-action"
              disabled={notebookExportDisabled}
              onClick={() => void handleExportNotebook()}
            >
              {t("studio.exportIpynb")}
            </button>
            <button
              type="button"
              className="secondary-action"
              aria-expanded={showFinetuneCode}
              onClick={() => setShowFinetuneCode((prev) => !prev)}
            >
              {showFinetuneCode ? t("studio.hideCode") : t("studio.showCode")}
            </button>
          </div>
        </div>
        <FineTuneComputeTabs
          executionMode={executionMode}
          onChangeExecutionMode={changeExecutionMode}
          sshTarget={isSshReady ? overview?.colab.ssh?.target : undefined}
          colabConnected={Boolean(overview?.colab.connected)}
          colabGpu={defaultSpec}
          onOpenLocalConfig={() => setFineTuneConfig((prev) => (prev === "local" ? null : "local"))}
          localConfigOpen={fineTuneConfig === "local"}
          configOpen={fineTuneConfig === "ssh" || showColabSurface}
          onOpenSshConfig={() => setFineTuneConfig((prev) => (prev === "ssh" ? null : "ssh"))}
          onOpenColabConfig={() => setFineTuneConfig((prev) => (prev === "colab" ? null : "colab"))}
          disabled={busy}
        />
        {isLocalExecutionMode(executionMode) && fineTuneConfig === "local" && <LocalConfig {...{
            localPython, setLocalPython, busy, probingLocal, executionMode, localDevice, setLocalDevice,
            localProbe, runBusy, clientId, defaultSpec, allowGpuFallback, idleTimeoutMinutes,
            colabInitRef, setNotice, probeLocalHardware,
          }} />}
        {executionMode === "ssh_remote" && fineTuneConfig === "ssh" && <SshConfig {...{
            overview, sshHostId, setSshHostId, busy, sshHostname, setSshHostname, sshPort, setSshPort,
            sshUsername, setSshUsername, sshWorkDir, setSshWorkDir, sshPython, setSshPython,
            sshHostKeyPolicy, setSshHostKeyPolicy, sshKnownHosts, setSshKnownHosts, runBusy,
            setSavedSshConfigKey, sshConfigKey, colabInitRef, setNotice, probingSsh, savedSshConfigKey,
            probeSshHardware, sshPrivateKey, setSshPrivateKey, setSshKeyWarning, sshKeyWarning, sshProbe,
          }} />}
        {showColabSurface && <ColabConfig {...{
            overview, busy, colabConnecting, handleColabConnect, colabNeedsClientId, clientId,
            setClientId, defaultSpec, setDefaultSpec, specs, idleTimeoutMinutes, setIdleTimeoutMinutes,
            allowGpuFallback, setAllowGpuFallback, colabGpuFallbackOrder, setColabGpuFallbackOrder,
            savedFallbackOrder, disconnectingRuntime, handleDisconnectRuntime, runBusy, executionMode,
            colabInitRef, setNotice,
          }} />}
        {showFinetuneCode && (
          <div className="colab-code-preview-box">
            <div className="colab-code-preview-bar">
              <span>{t("studio.configPreviewTitle")}</span>
              <div className="colab-console-actions">
                <button type="button" className="bottom-panel-btn" onClick={copyFinetunePreset}>
                  {t("studio.copyPreset")}
                </button>
                <button
                  type="button"
                  className="bottom-panel-btn"
                  onClick={() => {
                    setPresetJsonDraft(finetunePresetJson);
                    setPresetImportError(null);
                    setPresetImportOpen((prev) => !prev);
                  }}
                >
                  {t("studio.importPreset")}
                </button>
              </div>
            </div>
            <pre className="colab-code-preview">{finetunePresetJson}</pre>
            {presetImportOpen && (
              <div className="colab-preset-import">
                <textarea
                  rows={4}
                  value={presetJsonDraft}
                  onChange={(e) => setPresetJsonDraft(e.currentTarget.value)}
                  aria-label={t("studio.importPreset")}
                />
                {presetImportError && <div className="action-error" role="alert">{presetImportError}</div>}
                <div className="d5-actions">
                  <button type="button" className="primary-action" disabled={busy} onClick={applyFinetunePreset}>
                    {t("studio.applyPreset")}
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
        <div className="ft-layout">
          <section className="ft-card">
            <h3 className="ft-card-head">{t("studio.ft.cardDataModel")}</h3>
            <div className="ft-grid-2" role="group" aria-label={t("studio.pro.basic")}>
              {!usesPreferencePairs && (
                <div className="studio-stack">
                  {overview?.datasets.length === 0 && (
                    <div className="studio-empty-guide" role="status">
                      <strong>{t("studio.noDatasetTitle")}</strong>
                      <p>{t("studio.noDatasetBody")}</p>
                      <a className="secondary-action" href="#/sources">{t("studio.goToImport")}</a>
                    </div>
                  )}
                  <label className="studio-field">
                    <span>{t("studio.dataset")}</span>
                    <select
                      value={manifestId}
                      onChange={(e) => setManifestId(e.currentTarget.value)}
                      disabled={busy}
                    >
                      <option value="">{t("studio.chooseDataset")}</option>
                      {(overview?.datasets ?? []).map((ds) => (
                        <option key={ds.manifestArtifactId} value={ds.manifestArtifactId}>
                          {ds.displayName ?? ds.datasetId ?? ds.manifestArtifactId} ({ds.counts?.accepted ?? 0})
                        </option>
                      ))}
                    </select>
                  </label>
                </div>
              )}
              <div className="studio-field">
                <div className="hf-section-head">
                  <span>{t("studio.baseModel")}</span>
                  <button
                    type="button"
                    className="hf-link-btn hf-inline-browse-btn"
                    onClick={() => setActiveCell("models")}
                  >
                    {t("studio.browseHfHub")}
                  </button>
                </div>
                <select
                  aria-label={t("studio.baseModel")}
                  value={customModelSelected ? "__custom__" : baseModel}
                  onChange={(e) => {
                    const chosen = e.currentTarget.value;
                    if (chosen === "__custom__") {
                      setCustomModelSelected(true);
                    } else {
                      setCustomModelSelected(false);
                      setBaseModel(chosen);
                    }
                  }}
                  disabled={busy}
                >
                  {MODEL_PRESETS.map((preset) => (
                    <option key={preset.id} value={preset.id}>{t(preset.labelKey)}</option>
                  ))}
                  <option value="__custom__">{t("studio.modelPresetCustom")}</option>
                </select>
                {customModelSelected && (
                  <label className="studio-field">
                    <span>{t("studio.baseModel")}</span>
                    <input
                      type="text"
                      value={baseModel}
                      onChange={(e) => setBaseModel(e.currentTarget.value)}
                      disabled={busy}
                    />
                  </label>
                )}
              </div>
            </div>
          </section>
          <section className="ft-card">
            <h3 className="ft-card-head">{t("studio.ft.cardTraining")}</h3>
            <div className="ft-grid-2">
              <label className="studio-field">
                <span>{t("studio.trainingObjective")}</span>
                <select
                  value={effectiveTrainingObjective}
                  onChange={(e) => setTrainingObjective(e.currentTarget.value as StudioTrainingObjective)}
                  disabled={busy || seq2seq}
                >
                  <option value="sft">SFT</option>
                  <option value="dpo" disabled={mlxTraining}>DPO</option>
                  <option value="orpo" disabled={mlxTraining}>ORPO</option>
                </select>
                {seq2seq && <small className="d5-subcopy">{t("studio.seq2seqSftOnly")}</small>}
              </label>
              {renderExecutionModeField()}
              {isPreferenceTraining && (
                <>
                  <div className="studio-field">
                    <label className="studio-field">
                      <span>{t("studio.preferenceBeta")}</span>
                      <input type="number" min={0.01} max={5} step="any" value={beta}
                        onChange={(e) => setBeta(e.currentTarget.value)} disabled={busy}
                        aria-invalid={!validBeta} aria-describedby={betaHintId} />
                    </label>
                    <small id={betaHintId} className="d5-subcopy" hidden={validBeta}>{t("studio.preferenceBetaRange")}</small>
                  </div>
                  <label className="studio-field">
                    <span>{t("studio.preferenceSource")}</span>
                    <select value={preferenceSource} disabled={busy}
                      onChange={(e) => setPreferenceSource(e.currentTarget.value as StudioPreferenceSource)}>
                      <option value="pairs">{t("studio.preferencePairs")}</option>
                      <option value="dataset">{t("studio.preferenceDataset")}</option>
                    </select>
                  </label>
                  <label className="studio-field">
                    <span>{t("studio.pairTraitFilter")}</span>
                    <input value={pairTraitFilter} maxLength={128} disabled={busy}
                      onChange={(e) => setPairTraitFilter(e.currentTarget.value)} />
                  </label>
                </>
              )}
            </div>
            <div className="ft-grid-3">
              <label className="studio-field">
                <span>{t("studio.epochs")}</span>
                <input type="number" min={1} max={20} step={1} value={epochs}
                  onChange={(e) => setEpochs(e.currentTarget.value)} disabled={busy} aria-invalid={!validEpochs} />
              </label>
              <label className="studio-field">
                <span>{t("studio.loraRank")}</span>
                <select value={loraR} onChange={(e) => setLoraR(e.currentTarget.value)} disabled={busy}>
                  {!LORA_RANKS.includes(loraR) && <option value={loraR}>{loraR ? `r=${loraR}` : "—"}</option>}
                  {LORA_RANKS.map((r) => <option key={r} value={r}>r={r}</option>)}
                </select>
              </label>
              <label className="studio-field">
                <span>{t("studio.learningRate")}</span>
                <input type="text" value={learningRate} onChange={(e) => setLearningRate(e.currentTarget.value)} disabled={busy} />
              </label>
              <label className="studio-field">
                <span>{t("studio.pro.lora_alpha")}</span>
                <input type="number" min={1} step={1} value={proOverrides.lora_alpha ?? ""} disabled={busy || workingOnPreset}
                  placeholder={t("studio.pro.runtimeDefault")}
                  onChange={(e) => setProValue("lora_alpha", e.currentTarget.value ? e.currentTarget.valueAsNumber : undefined)} />
              </label>
              <label className="studio-field">
                <span>{t("studio.ft.batchSize")}</span>
                <input value={t("studio.pro.runtimeDefault")} readOnly />
              </label>
            </div>
            {mlxTraining && proOverrides.eval_split_ratio !== 0 && (
              <p className="d5-subcopy">{t("studio.mlxValidationBatch")}</p>
            )}
            {mlxTraining && <p className="d5-subcopy" role={unsupportedMlxTraining ? "alert" : undefined}>{t("studio.mlxTrainingLimits")}</p>}
            {(!validEpochs || !validLoraRank) && <p className="d5-subcopy" role="alert">{t("studio.trainingIntegerInputs")}</p>}
            {usesPreferencePairs && (
              <>
                {!trainingDataReady && <p className="d5-subcopy">{t("studio.preferencePairsMissing")}</p>}
                <div className="d5-actions">
                  <button type="button" className="secondary-action" disabled={busy} onClick={exportPreferencePairs}>
                    {t("studio.preferenceExport")}
                  </button>
                </div>
                {qaResult && (
                  <div className="studio-path" role="status">
                    <span className="d5-badge">{t("studio.preferenceQaSummary", { valid: qaResult.valid_count, dropped: qaResult.dropped_count })}</span>
                    <div>SHA-256 <code>{qaResult.sha256}</code></div>
                    <div><code>{qaResult.path}</code></div>
                    {qaWarnings.map(([key, count]) => count > 0 &&
                      <div className="d5-subcopy" key={key}>{t(key, { count })}</div>)}
                    {qaResult.valid_count === 0 && <div className="d5-subcopy">{t("studio.preferenceQaEmpty")}</div>}
                  </div>
                )}
              </>
            )}
          </section>
          <section className="ft-card ft-advanced-card">
            <h3 className="ft-card-head">{t("studio.ft.cardAdvanced")}</h3>
            <div className="ft-pro-row">
              <div>
                <strong>{t("studio.pro.advanced")}</strong>
                <p className="d5-subcopy">{t("studio.ft.proDesc")}</p>
              </div>
              <button type="button" className={`ft-pro-toggle-btn${proOpen ? " is-open" : ""}`}
                aria-expanded={proOpen} aria-controls={proPanelId} onClick={() => setProOpen((open) => !open)}>
                {t("studio.pro.advanced")}
              </button>
            </div>
            <section id={proPanelId} hidden={!proOpen}>
              {proOpen && <div className="ft-pro-drawer studio-stack">
                <div className="studio-form-grid studio-advanced-grid">
                  {(Object.keys(PRO_SELECT_FIELDS) as Array<keyof typeof PRO_SELECT_FIELDS>).map((key) => (
                    <label className="studio-field" key={key}>
                      <span>{t(`studio.pro.${key}`)}</span>
                      <select value={proOverrides[key] ?? ""} disabled={busy || workingOnPreset}
                        onChange={(e) => setProValue(key, (e.currentTarget.value || undefined) as ProTrainingConfig[typeof key])}>
                        <option value="">{t("studio.pro.runtimeDefault")}</option>
                        {PRO_SELECT_FIELDS[key].map((choice) => <option key={choice} value={choice}>{choice}</option>)}
                      </select>
                    </label>
                  ))}
                  {PRO_NUMBER_FIELDS.filter(({ key }) => key !== "lora_alpha").map(({ key, ...bounds }) => (
                    <label className="studio-field" key={key}>
                      <span>{t(`studio.pro.${key}`)}</span>
                      <input type="number" {...bounds} value={proOverrides[key] ?? ""} disabled={busy || workingOnPreset}
                        placeholder={t("studio.pro.runtimeDefault")}
                        onChange={(e) => setProValue(key, e.currentTarget.value ? e.currentTarget.valueAsNumber : undefined)} />
                    </label>
                  ))}
                  <label className="studio-field">
                    <span>{t("studio.pro.target_modules")}</span>
                    <input value={targetModules} disabled={busy || workingOnPreset} placeholder="q_proj, v_proj"
                      onChange={(e) => changeTargetModules(e.currentTarget.value)} />
                    <small className="d5-subcopy">{t("studio.pro.targetModulesHint", { presets: TARGET_MODULE_PRESETS.join(", ") })}</small>
                  </label>
                  <label className="studio-field">
                    <span>{t("studio.pro.packing")}</span>
                    <select value={proOverrides.packing === undefined ? "" : String(proOverrides.packing)} disabled={busy || workingOnPreset}
                      onChange={(e) => setProValue("packing", e.currentTarget.value ? e.currentTarget.value === "true" : undefined)}>
                      <option value="">{t("studio.pro.runtimeDefault")}</option>
                      <option value="true">{t("studio.pro.enabled")}</option>
                      <option value="false">{t("studio.pro.disabled")}</option>
                    </select>
                  </label>
                </div>
                <div className="studio-stack" role="group" aria-labelledby={vramEstimatorId}>
                  <strong id={vramEstimatorId}>{t("studio.pro.vramEstimator")}</strong>
                  <div className="studio-form-grid">
                    <label className="studio-field">
                      <span>{t("studio.pro.estimatorContextLength")}</span>
                      <input type="number" min={1} step={1} value={estimatorContextLength}
                        onChange={(e) => setEstimatorContextLength(e.currentTarget.value)} />
                    </label>
                    <label className="studio-field">
                      <span>{t("studio.pro.availableVram")}</span>
                      <input type="number" min={0} step="any" value={availableVram} onChange={(e) => setAvailableVram(e.currentTarget.value)} />
                    </label>
                  </div>
                  <div className="d5-actions">
                    <button type="button" className="secondary-action" disabled={!canEstimate || estimatingVram}
                      onClick={() => void estimateVram()}>
                      {estimatingVram ? t("common.loading") : t("studio.pro.estimateVram")}
                    </button>
                    <span className="d5-badge" role="status">
                      {supported
                        ? t("studio.pro.vramStatus", { status: t(`studio.pro.vram.${estimate?.status ?? "unknown"}`) })
                        : t("studio.pro.vramUnavailable", { objective: effectiveTrainingObjective.toUpperCase() })}
                      {estimate?.min_gb != null && estimate.max_gb != null && ` · ${estimate.min_gb}–${estimate.max_gb} GiB`}
                    </span>
                  </div>
                  {supported && <small className="d5-subcopy">{t("studio.pro.vramHint")}</small>}
                </div>
                <div className="d5-actions">
                  <button type="button" className="secondary-action" disabled={busy || workingOnPreset}
                    onClick={() => void exportProTrainingPreset()}>{t("studio.pro.exportPreset")}</button>
                  <button type="button" className="secondary-action" disabled={busy || workingOnPreset}
                    aria-expanded={proPresetDraft !== null}
                    onClick={() => { setProPresetDraft((draft) => draft === null ? "" : null); setProPresetError(null); }}>
                    {t("studio.pro.importPreset")}
                  </button>
                </div>
                {proPresetError && <div className="action-error" role="alert">{proPresetError}</div>}
                {proPresetDraft !== null && (
                  <div className="colab-preset-import">
                    <textarea rows={5} aria-label={t("studio.pro.presetJson")} value={proPresetDraft}
                      disabled={busy || workingOnPreset} onChange={(e) => setProPresetDraft(e.currentTarget.value)} />
                    <div className="d5-actions">
                      <button type="button" className="primary-action" disabled={busy || workingOnPreset || !proPresetDraft.trim()}
                        onClick={() => void importProTrainingPreset()}>{t("studio.applyPreset")}</button>
                    </div>
                  </div>
                )}
              </div>}
            </section>
            <details className="d5-advanced ft-basic-advanced">
              <summary>{t("studio.advancedOptions")}</summary>
              <div className="studio-form-grid studio-advanced-grid">
                <label className="studio-field">
                  <span>{t("studio.resumeFromCheckpoint")}</span>
                  <input value={resumeFromCheckpoint} maxLength={1024} disabled={busy || (mlxTraining && !resumeFromCheckpoint)}
                    onChange={(e) => setResumeFromCheckpoint(e.currentTarget.value)} />
                </label>
                <label className="studio-field">
                  <span>{t("studio.ft.outputName")}</span>
                  <input value={t("studio.ft.outputNameDefault")} readOnly />
                </label>
                <label className="studio-field">
                  <span>{t("studio.lisaLayers")}</span>
                  <select value={lisaLayers} onChange={(e) => setLisaLayers(e.currentTarget.value)} disabled={busy}>
                    {["0", "1", "2", "4", "8", "16"].map((k) => (
                      <option key={k} value={k}>
                        {k === "0" ? t("studio.noneOption") : `${k} layers`}
                      </option>
                    ))}
                  </select>
                  <small className="d5-subcopy">{t("studio.lisaLayersHint")}</small>
                </label>
                <label className="studio-field">
                  <span>{t("studio.vaccineVector")}</span>
                  <select value={vaccineVectorId} onChange={(e) => setVaccineVectorId(e.currentTarget.value)} disabled={busy}>
                    <option value="">{t("studio.noneOption")}</option>
                    {(overview?.vectors ?? []).map((v) => (
                      <option key={v.vector_id} value={v.vector_id}>{v.trait} ({v.vector_id})</option>
                    ))}
                  </select>
                </label>
              </div>
            </details>
          </section>
          <div className="ft-launch-bar">
            <span>{t(trainingDataReady ? "studio.ft.readyLaunch" : "studio.ft.launchTarget", { mode: t(fineTuneTargetKey) })}</span>
            <div className="d5-actions">
              <button
                type="button"
                className="primary-action"
                disabled={launchDisabled}
                onClick={launchFinetune}
              >
                {t("studio.launchFinetune")}
              </button>
              {((overview?.vectors.length ?? 0) > 0 || hasCompletedFinetune) && (
                <a className="secondary-action" href="#/eval">{t("studio.openEvalLab")}</a>
              )}
            </div>
          </div>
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
        </div>
      </ColabCell>
      )}

      {(activeCell === "all" || activeCell === "steering") && (
      <SteeringCell {...{
        overview, pairs, extractSteeringVector, busy, gpuPowerOn, traitName, collapsedCells,
        toggleStudioCell, setTraitName, layerFraction, setLayerFraction, pairPrompt, setPairPrompt,
        positiveResp, setPositiveResp, negativeResp, setNegativeResp, runBusy, setNotice, manifestId,
      }} />
      )}

      {hasRuns && (activeCell === "all" || activeCell === "runs") && (
        <RunHistoryCell {...{
          hasActiveRun, manualRefresh, busy, collapsedCells, toggleStudioCell, overview, cancellingRunId,
          cancelActiveRun, hideTelemetryOutputs,
        }} />
      )}
    </div>
  );
}
