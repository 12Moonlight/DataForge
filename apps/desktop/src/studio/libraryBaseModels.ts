import type { LocalModel, StudioHfPulledItem } from "../desktopIpc";
import { formatBytesCompact } from "../HfModelBrowser";

export type LibraryBaseModelOption = {
  value: string;
  label: string;
  repoId: string | null;
  format: ".safetensors" | ".gguf" | "unknown";
  source: "pulled" | "global" | "workspace" | "external";
  sizeBytes: number;
};

function normalizePath(path: string): string {
  return path.trim().replace(/[\\/]+$/, "");
}

function basename(path: string): string {
  const parts = normalizePath(path).split(/[\\/]/);
  return parts[parts.length - 1] || normalizePath(path);
}

function dirname(path: string): string {
  const normalized = normalizePath(path);
  const idx = Math.max(normalized.lastIndexOf("/"), normalized.lastIndexOf("\\"));
  return idx > 0 ? normalized.slice(0, idx) : "";
}

function formatRank(format: LibraryBaseModelOption["format"]): number {
  if (format === ".safetensors") return 0;
  if (format === ".gguf") return 1;
  return 2;
}

export function isLocalFilesystemPath(value: string): boolean {
  return /^(?:[a-zA-Z]:[\\/]|\/|~\/)/.test(value.trim());
}

export function buildLibraryBaseModels(
  pulledModels: StudioHfPulledItem[],
  localModels: LocalModel[],
): LibraryBaseModelOption[] {
  const seenPaths = new Set<string>();
  const pulledDirs = new Set<string>();
  const options: LibraryBaseModelOption[] = [];

  for (const item of pulledModels) {
    if (item.kind !== "model") continue;
    const rawValue = (item.base_model_path || item.local_dir || "").trim();
    if (!rawValue) continue;
    const normValue = normalizePath(rawValue);
    if (seenPaths.has(normValue)) continue;

    const isGguf = normValue.toLowerCase().endsWith(".gguf") || Boolean(item.gguf_origin);
    const format: LibraryBaseModelOption["format"] = isGguf ? ".gguf" : ".safetensors";
    const repoId = isGguf
      ? item.gguf_origin?.base_models?.[0]?.trim()
        || item.gguf_origin?.repo_id?.trim()
        || item.repo_id?.trim()
        || null
      : item.repo_id?.trim() || null;

    const fileBase = basename(normValue);
    const baseName = item.repo_id?.trim() || fileBase;
    const displayName = isGguf && fileBase && fileBase !== baseName
      ? `${baseName} (${fileBase})`
      : baseName;
    const sizeBytes = typeof item.total_bytes === "number" && item.total_bytes > 0 ? item.total_bytes : 0;
    const sizeSuffix = sizeBytes > 0 ? ` · ${formatBytesCompact(sizeBytes)}` : "";
    const label = `${displayName} · ${isGguf ? "GGUF" : "safetensors"}${sizeSuffix}`;

    options.push({
      value: rawValue,
      label,
      repoId,
      format,
      source: "pulled",
      sizeBytes,
    });
    seenPaths.add(normValue);
    if (item.local_dir?.trim()) {
      const normDir = normalizePath(item.local_dir);
      seenPaths.add(normDir);
      pulledDirs.add(normDir);
    }
  }

  for (const model of localModels) {
    if (model.format === "adapter") continue;
    const rawPath = model.path?.trim() || "";
    if (!rawPath) continue;
    const normPath = normalizePath(rawPath);
    if (seenPaths.has(normPath)) continue;
    if (model.format === ".gguf" && pulledDirs.has(dirname(normPath))) continue;

    const format: LibraryBaseModelOption["format"] = model.format === ".gguf"
      ? ".gguf"
      : model.format === ".safetensors"
        ? ".safetensors"
        : "unknown";
    const quantSuffix = model.quantization ? ` (${model.quantization})` : "";
    const sizeBytes = typeof model.size_bytes === "number" && model.size_bytes > 0 ? model.size_bytes : 0;
    const sizeSuffix = sizeBytes > 0 ? ` · ${formatBytesCompact(sizeBytes)}` : "";
    const formatLabel = format === ".gguf" ? "GGUF" : format === ".safetensors" ? "safetensors" : "model";
    const label = `${model.name} · ${formatLabel}${quantSuffix}${sizeSuffix}`;

    options.push({
      value: rawPath,
      label,
      repoId: null,
      format,
      source: model.source,
      sizeBytes,
    });
    seenPaths.add(normPath);
  }

  options.sort((a, b) => {
    const rankDiff = formatRank(a.format) - formatRank(b.format);
    if (rankDiff !== 0) return rankDiff;
    return a.label.localeCompare(b.label);
  });

  return options;
}
