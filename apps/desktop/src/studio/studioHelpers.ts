import { type StudioExecutionMode, type TrainingPresetHyperparameters } from "../desktopIpc";
import { readQueryParamFromHash } from "./NotebookWidgets";

export function isLocalExecutionMode(mode: StudioExecutionMode): boolean {
  return mode === "local" || mode === "local_mlx";
}

export function downloadStudioFile(contents: string, filename: string, mimeType: string) {
  if (typeof URL.createObjectURL !== "function") return;
  const url = URL.createObjectURL(new Blob([contents], { type: mimeType }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function isPreferenceBeta(value: number): boolean {
  return value >= 0.01 && value <= 5;
}

export function isPositiveInteger(value: number): boolean {
  return Number.isSafeInteger(value) && value > 0;
}

export function readTextPresetSettings(settings: TrainingPresetHyperparameters) {
  function positiveNumber(value: unknown, integer = false) {
    if (value === undefined) return undefined;
    if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) throw new Error();
    const number = Number(value);
    if ((!Number.isFinite(number) || number <= 0) || (integer && !isPositiveInteger(number))) throw new Error();
    return String(number);
  }
  const { runtime_spec: runtimeSpec, training_objective: objective, preference_source: source, pair_trait_filter: trait } = settings;
  const beta = positiveNumber(settings.beta);
  const lisaLayers = settings.lisa_layers === 0 || settings.lisa_layers === "0"
    ? "0" : positiveNumber(settings.lisa_layers, true);
  if ((runtimeSpec !== undefined && (typeof runtimeSpec !== "string" || !runtimeSpec.trim()))
    || (objective !== undefined && objective !== "sft" && objective !== "dpo" && objective !== "orpo")
    || (source !== undefined && source !== "pairs" && source !== "dataset")
    || (trait !== undefined && (typeof trait !== "string" || trait.length > 128))
    || (beta !== undefined && !isPreferenceBeta(Number(beta)))) throw new Error();
  return {
    epochs: positiveNumber(settings.epochs, true),
    loraR: positiveNumber(settings.lora_r, true),
    learningRate: positiveNumber(settings.learning_rate),
    lisaLayers, runtimeSpec: runtimeSpec?.trim(), objective, beta, source, trait: trait?.trim(),
  } as const;
}

export function formatRunDuration(createdAt: string, updatedAt: string): string {
  const start = Date.parse(createdAt);
  const end = Date.parse(updatedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end)) return "";
  const secs = Math.max(0, Math.round((end - start) / 1000));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  const rem = secs % 60;
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
}

export const readDatasetParamFromHash = () => readQueryParamFromHash("dataset");

export function canListenTauriEvents(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}
