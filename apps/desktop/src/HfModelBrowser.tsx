import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { redactSensitiveText } from "./cliRedaction";
import {
  DesktopIpcError,
  desktopIpc,
  type StudioHfCatalogFile,
  type StudioHfHardwareFit,
  type StudioHfPullResult,
  type StudioHfPulledItem,
  type StudioHfSearchItem,
  type StudioHfTreeResult,
} from "./desktopIpc";
import { hfBrowserStrings, type HfBrowserLabels } from "./hfBrowserStrings";
import { useI18n } from "./i18n";
import { LocalChatShell } from "./LocalChatShell";
import { LocalServePanel } from "./LocalServePanel";
import { createLocalServingSession, type LocalServingSession } from "./localServingAdapter";
import { BRAND_META, detectModelBrand, isSafeAvatarDataUrl, OfficialBrandMark } from "./studio/modelLogos";
import { pushToast } from "./workbenchBus";

export function formatHfError(error: unknown, fallback: string): string {
  if (error instanceof DesktopIpcError) {
    return redactSensitiveText(`${error.diagnostic.code}: ${error.diagnostic.summary}`);
  }
  if (error instanceof Error && error.message.trim()) return redactSensitiveText(error.message);
  return fallback;
}

export function formatBytesCompact(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${bytes} B`;
}

export function formatCompactCount(count: number): string {
  if (!Number.isFinite(count) || count < 0) return "0";
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}K`;
  return count.toLocaleString();
}

export function ModelAvatar({
  repoId,
  family,
  avatarDataUrl,
  size = "md",
}: {
  repoId: string;
  family?: string;
  avatarDataUrl?: string;
  size?: "sm" | "md" | "lg";
}) {
  const brand = detectModelBrand(repoId, family);
  const meta = BRAND_META[brand];
  const [imgFailed, setImgFailed] = useState(false);
  useEffect(() => { setImgFailed(false); }, [avatarDataUrl]);
  const showPhoto = Boolean(!imgFailed && isSafeAvatarDataUrl(avatarDataUrl));
  const variant = showPhoto ? "photo" : brand === "generic" ? "generic" : "brand";

  return (
    <span
      aria-hidden="true"
      data-brand={brand}
      className={`hf-avatar hf-avatar-${size} hf-avatar-${variant}`}
      style={showPhoto ? undefined : { backgroundColor: meta.bg, color: meta.fg, borderColor: meta.border }}
    >
      {showPhoto
        ? <img src={avatarDataUrl} alt="" className="hf-avatar-img" onError={() => setImgFailed(true)} />
        : <OfficialBrandMark brand={brand} />}
    </span>
  );
}

export type HfHardware = { vramMb?: number; ramMb?: number; unified?: boolean };

export function HfHardwareBar({ hardware, labels }: { hardware: HfHardware; labels: HfBrowserLabels }) {
  const { vramMb, ramMb, unified } = hardware;
  return (
    <div className="d5-actions hf-hw-bar">
      {ramMb && (
        <span className="d5-badge" title={labels.hardware}>
          {unified ? labels.unified : labels.ram} {formatBytesCompact(ramMb * 1024 ** 2)}
        </span>
      )}
      {vramMb && !unified && (
        <span className="d5-badge" title={labels.hardware}>
          {labels.vram} {formatBytesCompact(vramMb * 1024 ** 2)}
        </span>
      )}
      {!ramMb && !vramMb && <span className="d5-subcopy">{labels.hardwareUnknown}</span>}
    </div>
  );
}

export function FitBadge({ fit, labels }: { fit: StudioHfHardwareFit; labels: HfBrowserLabels }) {
  return (
    <span
      className="hf-fit-pill"
      title={fit.fit_tier !== "UNKNOWN" ? `${labels.estimatedMemory} ${formatBytesCompact(fit.estimated_memory_bytes)}` : undefined}
      data-fit-tier={fit.fit_tier}
    >
      {labels[fit.fit_tier]}
    </span>
  );
}

// Do not derive action paths from the (bounded and potentially redacted) display projection.
export function hfPreview(value: string): string {
  if (/\bhf_[A-Za-z0-9_-]{6,}|\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{12,}\b|\bAIza[\w-]{20,}|ya29\./.test(value)) {
    return "[REDACTED]";
  }
  return redactSensitiveText(value);
}

// Only the private verify worker can supply this evidence. A library row, fit
// estimate or successful engine probe alone does not attest to a chat model.
const chatReasons = {
  unsupported_version: "chatVersion",
  unsupported_architecture: "chatArch",
  unsupported_tokenizer: "chatTokenizer",
  unsupported_template: "chatTemplate",
  unknown_architecture: "chatNoArch",
  unknown_tokenizer: "chatNoTokenizer",
  unknown_template: "chatNoTemplate",
  unknown_artifact: "chatUnverified",
} as const satisfies Record<string, keyof HfBrowserLabels>;

function chatResult(row: StudioHfPulledItem): keyof HfBrowserLabels {
  if (!("chat_preflight" in row)) return "chatUnknown";
  const report = row.chat_preflight;
  if (!report || typeof report !== "object" || !("profile" in report)
      || report.profile !== "smollm2-135m-instruct-b13171-linux-cpu-v1"
      || !("result" in report) || typeof report.result !== "string"
      || !("model_sha256" in report)) return "chatUnknown";
  if (row.file_count > 1) {
    return report.model_sha256 === null && report.result === "unsupported_shards" ? "chatShards" : "chatUnknown";
  }
  if (row.file_count !== 1 || row.gguf_origin?.file_count !== 1
      || typeof report.model_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(report.model_sha256)
      || report.model_sha256 !== row.gguf_origin.files[0]?.sha256) return "chatUnknown";
  if (report.result === "compatible") {
    return report.model_sha256 === "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d"
      && row.total_bytes === 105454432 ? "chatMatch" : "chatUnknown";
  }
  return Object.hasOwn(chatReasons, report.result)
    ? chatReasons[report.result as keyof typeof chatReasons] : "chatUnknown";
}

// A single-file compatibility check is not authorization to launch. The 512
// tokens describe the reviewed profile, not a live session or the fit estimate.
function RunReadiness({ entry, hardware, labels, localServeEnabled }: {
  entry: StudioHfPulledItem;
  hardware: HfHardware;
  labels: HfBrowserLabels;
  localServeEnabled: boolean;
}) {
  const reason = useId();
  const { language } = useI18n();
  const file = entry.gguf_origin?.files?.[0];
  const snapshotId = entry.gguf_verify_id;
  const [liveSession, setLiveSession] = useState<LocalServingSession | null>(null);
  const [launching, setLaunching] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);

  useEffect(() => {
    return () => {
      liveSession?.dispose();
    };
  }, [liveSession]);

  useLayoutEffect(() => {
    setLiveSession(null);
    setLaunchError(null);
    setLaunching(false);
  }, [snapshotId, file?.sha256]);

  if (!file || !snapshotId) return null;
  const ram = hardware.ramMb;
  const selection = { snapshotId, model: "df-" + file.sha256 };

  async function launchModel() {
    if (!localServeEnabled || launching || !snapshotId) return;
    setLaunching(true);
    setLaunchError(null);
    try {
      const status = await desktopIpc.localServeLoad(snapshotId);
      const next = createLocalServingSession(selection, status);
      setLiveSession(next);
    } catch (err) {
      setLaunchError(formatHfError(err, labels.runUnavailable));
    } finally {
      setLaunching(false);
    }
  }

  return (
    <section aria-label={labels.runReadiness} className="hf-stack">
      <div><code>{hfPreview(file.filename)}</code> · {labels.fileSize}: {formatBytesCompact(entry.total_bytes)}</div>
      <div>SHA-256 <code>{file.sha256}</code></div>
      <div>{labels.referenceContext}</div>
      <div>{labels.deviceRam}: {ram && ram > 0 && Number.isFinite(ram)
        ? formatBytesCompact(ram * 1024 ** 2) : labels.preflightUnknown}</div>
      <div className="d5-actions">
        {localServeEnabled ? (
          <button type="button" className="secondary-action" disabled={launching} onClick={() => void launchModel()}>
            {launching ? "…" : labels.runModel}
          </button>
        ) : (
          <>
            <button type="button" className="secondary-action" disabled aria-describedby={reason}>{labels.runModel}</button>
            <span id={reason}>{labels.runUnavailable}</span>
          </>
        )}
      </div>
      {launchError && <span className="action-error" role="alert">{launchError}</span>}
      {liveSession ? (
        <LocalServePanel
          key={snapshotId + ":" + liveSession.ownerEpoch}
          language={language}
          selection={selection}
          owner={liveSession.owner}
          chatView={<LocalChatShell language={language} selection={selection} session={liveSession.chatLease} />}
        />
      ) : (
        /* Only a verified file identity. A readiness result never grants a worker lease. */
        <details key={snapshotId + ":" + file.sha256}>
          <summary>{labels.chatPreview}</summary>
          <LocalChatShell language={language} selection={selection}
            session={null} previewLabel={labels.chatPreview + " · " + hfPreview(file.filename)} />
        </details>
      )}
    </section>
  );
}

export function HfModelActions({ entry, hardware, onSelectBaseModel, localServeEnabled }: {
  hardware: HfHardware;
  entry: StudioHfPulledItem;
  onSelectBaseModel?: (path: string) => void;
  localServeEnabled?: boolean;
}) {
  const { language, t } = useI18n();
  const labels = hfBrowserStrings[language];
  const serveRuntimeReady = localServeEnabled ?? (typeof window !== "undefined" && "__TAURI_INTERNALS__" in window);
  const [busy, setBusy] = useState(false);
  // Resolve the generic verification alert at render time, not in the async request's locale.
  const [error, setError] = useState<{ kind: "verification" } | { kind: "action"; message: string } | null>(null);
  const [chat, setChat] = useState<keyof HfBrowserLabels | null>(null);
  const verification = entry.gguf_verify_id;
  const origin = entry.gguf_origin;
  const file = origin?.files?.[0];
  const generation = useRef(0);
  // local_dir identifies a snapshot, not an actionable file or a safe bundle.
  const base = entry.base_model_path;
  const artifact = entry.artifact_path;
  // A verification can take seconds. Never apply its result to a different selection.
  useLayoutEffect(() => {
    setError(null);
    setChat(null);
    setBusy(false);
    return () => { generation.current++; };
  }, [verification, base, artifact, entry.repo_id, entry.kind, entry.revision, entry.local_dir,
    origin?.source, origin?.repo_id, origin?.revision, origin?.file_count, origin?.files?.length,
    file?.filename, file?.sha256, entry.total_bytes, entry.file_count]);

  // Older or ambiguous GGUF entries may be displayed, never used without re-verification.
  if (entry.kind !== "model" || (!base && !artifact)) return null;
  if (entry.gguf_origin || [base, artifact].some((path) => path?.toLowerCase().endsWith(".gguf"))) {
    if (!entry.gguf_origin || !/^[a-f0-9]{64}$/.test(verification ?? "")
        || !base?.toLowerCase().endsWith(".gguf") || (artifact != null && artifact !== base)) return null;
  }

  async function useFile(path: string, action: "base" | "impact" | "check") {
    const request = ++generation.current;
    setBusy(true);
    setError(null);
    setChat(action === "check" ? "chatChecking" : null);
    try {
      if (verification) {
        const reply = await desktopIpc.hfDownloadsList(verification);
        if (request !== generation.current) return;
        const current = reply?.pulled_models?.[0];
        if (reply?.verified_gguf !== verification || !Array.isArray(reply.pulled_models) || reply.pulled_models.length !== 1
            || current?.gguf_verify_id !== verification || current.kind !== entry.kind
            || current.repo_id !== entry.repo_id || current.revision !== entry.revision
            || current.local_dir !== entry.local_dir || current.base_model_path !== base || current.artifact_path !== artifact
            || current.gguf_origin?.source !== entry.gguf_origin?.source
            || current.gguf_origin?.files[0]?.sha256 !== entry.gguf_origin?.files[0]?.sha256) {
          throw new Error(labels.checkFailed);
        }
        if (action === "check") {
          // A different snapshot can have the same path and even the same file
          // bytes. Don't let an old or malformed projection qualify for Run.
          const verified = current.gguf_origin;
          if (current.total_bytes !== entry.total_bytes || current.file_count !== entry.file_count
              || !origin || !verified || verified.file_count !== origin.file_count
              || origin.file_count !== entry.file_count || verified.repo_id !== origin.repo_id
              || verified.revision !== origin.revision || !Array.isArray(verified.files)
              || !Array.isArray(origin.files) || verified.files.length !== origin.files.length
              || !file || typeof file.filename !== "string" || !file.filename.trim()
              || verified.files[0]?.filename !== file.filename
              || (entry.file_count === 1 && verified.files.length !== 1)
              || (origin.source === "hub"
                ? origin.repo_id !== entry.repo_id || origin.revision !== entry.revision
                : origin.source !== "unknown" || origin.repo_id !== null || origin.revision !== null)) {
            throw new Error(labels.checkFailed);
          }
          setChat(chatResult(current));
          return;
        }
      }
      if (action === "check") throw new Error(labels.checkFailed);
      if (action === "base") onSelectBaseModel?.(path);
      else {
        await desktopIpc.impactImportArtifact({ path });
        pushToast({ kind: "success", title: labels.imported });
      }
    } catch (err) {
      if (request === generation.current) {
        setChat(null);
        setError(action === "check"
          ? { kind: "verification" }
          : { kind: "action", message: formatHfError(err, labels.checkFailed) });
      }
    } finally {
      if (request === generation.current) setBusy(false);
    }
  }
  return (
    <>
      {verification && entry.gguf_origin && base && (
        <button type="button" className="secondary-action" disabled={busy} onClick={() => void useFile(base, "check")}>
          {labels.checkChat}
        </button>
      )}
      {base && onSelectBaseModel && (
        <button type="button" className="secondary-action" disabled={busy} onClick={() => void useFile(base, "base")}>
          {t("studio.hf.useAsBaseModel")}
        </button>
      )}
      {artifact && (
        <button type="button" className="secondary-action" disabled={busy} onClick={() => void useFile(artifact, "impact")}>
          {labels.importImpact}
        </button>
      )}
      {chat && (
        <div className="d5-subcopy" style={{ overflowWrap: "anywhere" }}>
          <strong>{labels.chatProfile}</strong>
          <div role="status">{labels[chat]}</div>
          {chat === "chatMatch" && (
            <RunReadiness entry={entry} hardware={hardware} labels={labels} localServeEnabled={serveRuntimeReady} />
          )}
          {chat !== "chatMatch" && chat !== "chatUnknown" && chat !== "chatChecking" && (
            <details>
              <summary>{labels.chatAlternative}</summary>
              <code>https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/f0a2b81d63eb57be0e90e82e327e03a7fc66a7dc/SmolLM2-135M-Instruct-Q4_K_M.gguf</code>
            </details>
          )}
        </div>
      )}
      {error && <span className="action-error" role="alert">
        {error.kind === "verification" ? labels.checkFailed : error.message}
      </span>}
    </>
  );
}

function CatalogFiles({ label, files, labels }: { label: string; files: StudioHfCatalogFile[]; labels: HfBrowserLabels }) {
  if (!files.length) return null;
  return (
    <details className="hf-file-group">
      <summary>{label} ({files.length})</summary>
      <ul className="hf-file-list">
        {files.map((file) => (
          <li key={file.path}>
            <code>{hfPreview(file.path)}</code> · {file.size_bytes ? formatBytesCompact(file.size_bytes) : labels.diskSizeUnknown}
          </li>
        ))}
      </ul>
    </details>
  );
}

type DownloadOption = {
  key: string;
  kind: "gguf" | "safetensors" | "dataset" | "pinned_all";
  label: string;
  sizeBytes: number;
  path?: string;
  shardCount?: number;
  digest?: string | null;
  recommended?: boolean;
  fit?: StudioHfHardwareFit;
};

type Props = {
  item: StudioHfSearchItem;
  hardware: HfHardware;
  ready?: boolean;
  pulling: boolean;
  pulledEntries?: StudioHfPulledItem[];
  onSelectBaseModel?: (modelIdOrPath: string) => void;
  onPull: (option: { path?: string }) => Promise<StudioHfPullResult | undefined>;
};

function safeHubUrl(repoId: string, kind: "model" | "dataset"): string {
  const segments = repoId.split("/").filter(Boolean).map((segment) => encodeURIComponent(segment));
  const prefix = kind === "dataset" ? "datasets/" : "";
  return `https://huggingface.co/${prefix}${segments.join("/")}`;
}

const README_PREVIEW_BLOCKS = 10;

type ReadmeBlock =
  | { kind: "heading"; text: string }
  | { kind: "list"; items: string[] }
  | { kind: "paragraph"; text: string };

function parseSafeReadme(markdown: string): ReadmeBlock[] {
  const cleaned = markdown
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<\/?[a-zA-Z](?:[^>"']|"[^"]*"|'[^']*')*>/g, "")
    .replace(/\[!\[[^\]\n]*\]\((?:[^()\n]|\([^()\n]*\))*\)\]\((?:[^()\n]|\([^()\n]*\))*\)/g, "")
    .replace(/!\[[^\]\n]*\]\((?:[^()\n]|\([^()\n]*\))*\)/g, "");
  const blocks: ReadmeBlock[] = [];
  let previous: ReadmeBlock | undefined;
  let fenced = false;

  for (const rawLine of cleaned.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (line.startsWith("```")) {
      fenced = !fenced;
      previous = undefined;
      continue;
    }
    if (!line) {
      previous = undefined;
      continue;
    }

    const heading = !fenced && line.match(/^#{1,4}\s+(.+)$/);
    const listItem = !fenced && line.match(/^(?:[-*+]|\d+\.)\s+(.+)$/);
    if (heading) {
      previous = { kind: "heading", text: heading[1] };
    } else if (listItem) {
      if (previous?.kind === "list") {
        previous.items.push(listItem[1]);
        continue;
      }
      previous = { kind: "list", items: [listItem[1]] };
    } else {
      if (previous?.kind === "paragraph") {
        previous.text += ` ${line}`;
        continue;
      }
      previous = { kind: "paragraph", text: line };
    }
    blocks.push(previous);
  }

  return blocks;
}

function renderInlineMarkdown(text: string): ReactNode[] {
  const plainLinks = text.replace(/\[([^\]\n]+)\]\((?:[^()\n]|\([^()\n]*\))*\)/g, "$1");
  const nodes: ReactNode[] = [];
  let offset = 0;
  for (const match of plainLinks.matchAll(/`([^`]+)`|\*\*([^*]+)\*\*/g)) {
    const index = match.index;
    if (index > offset) nodes.push(plainLinks.slice(offset, index));
    nodes.push(match[1] !== undefined
      ? <code key={index}>{match[1]}</code>
      : <strong key={index}>{match[2]}</strong>);
    offset = index + match[0].length;
  }
  if (offset < plainLinks.length) nodes.push(plainLinks.slice(offset));
  return nodes;
}

export function HfModelBrowser({
  item,
  hardware,
  ready = true,
  pulling,
  pulledEntries = [],
  onSelectBaseModel,
  onPull,
}: Props) {
  const { language, t } = useI18n();
  const labels = hfBrowserStrings[language];
  const [tree, setTree] = useState<StudioHfTreeResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [choice, setChoice] = useState<{ key: string; digest: DownloadOption["digest"] } | null>(null);
  const [readmeExpanded, setReadmeExpanded] = useState(false);
  const { repo_id: repoId, sha: revision, kind } = item;
  const hasValidSha = /^[0-9a-f]{40}$/.test(revision);

  // Hardware changes can refresh the same repository, but never carry a
  // choice into another pinned selection or a disconnected view.
  useLayoutEffect(() => { setChoice(null); }, [ready, repoId, revision, kind, item.linked_file]);

  useEffect(() => {
    setTree(null);
    setError(null);
    setReadmeExpanded(false);
    if (!ready || !hasValidSha) {
      setLoading(false);
      return;
    }
    let active = true;
    setLoading(true);
    void (async () => {
      try {
        const next = await desktopIpc.hfModelTree({
          repoId,
          revision,
          kind,
          ...(hardware.ramMb ? { ramMb: hardware.ramMb } : {}),
          ...(hardware.vramMb ? { vramMb: hardware.vramMb } : {}),
          ...(hardware.unified !== undefined ? { unified: hardware.unified } : {}),
        });
        if (!Array.isArray(next?.gguf_variants) || !next.safetensors_bundle
            || next.repo_id !== repoId || next.revision !== revision || next.kind !== kind) {
          throw new Error();
        }
        if (active) setTree(next);
      } catch (err) {
        if (active) setError(formatHfError(err, ""));
      } finally {
        if (active) setLoading(false);
      }
    })();
    return () => { active = false; };
  }, [ready, repoId, revision, kind, hasValidSha, hardware.ramMb, hardware.vramMb, hardware.unified]);

  const readmeBlocks = useMemo(() => parseSafeReadme(tree?.readme_markdown ?? ""), [tree?.readme_markdown]);
  const visibleReadmeBlocks = readmeExpanded ? readmeBlocks : readmeBlocks.slice(0, README_PREVIEW_BLOCKS);

  const downloadOptions = useMemo<DownloadOption[]>(() => {
    const options: DownloadOption[] = [];
    if (tree) {
      const dedupedGguf = tree.gguf_variants
        .filter((variant) => !variant.shard_count || /-00001-of-\d{5}\.gguf$/i.test(variant.path))
        .sort((a, b) => {
          if (a.recommended !== b.recommended) return a.recommended ? -1 : 1;
          return (a.variant_size_bytes ?? a.size_bytes) - (b.variant_size_bytes ?? b.size_bytes);
        });
      for (const variant of dedupedGguf) {
        const sizeBytes = variant.variant_size_bytes ?? variant.size_bytes;
        const sizeText = sizeBytes ? formatBytesCompact(sizeBytes) : labels.diskSizeUnknown;
        const shardText = variant.shard_count ? ` · ${variant.shard_count} ${labels.shards}` : "";
        const recText = variant.recommended ? ` · ★ ${labels.recommended}` : "";
        options.push({
          key: `gguf:${variant.path}`,
          kind: "gguf",
          label: `GGUF · ${variant.quant} · ${labels[variant.quality_tier]} · ${sizeText}${recText}${shardText}`,
          sizeBytes,
          path: variant.path,
          shardCount: variant.shard_count,
          digest: variant.lfs_oid,
          recommended: variant.recommended,
          fit: variant.hardware_fit,
        });
      }
      if (tree.safetensors_bundle.files.length > 0) {
        const bundleName = tree.safetensors_bundle.is_lora_adapter
          ? labels.adapterBundle
          : labels.safeTensorsBundle;
        const total = tree.safetensors_bundle.total_bytes;
        options.push({
          key: "bundle:safetensors",
          kind: "safetensors",
          label: `${bundleName} · ${tree.safetensors_bundle.files.length} ${labels.allSafeFiles} · ${formatBytesCompact(total)}`,
          sizeBytes: total,
          fit: tree.safetensors_bundle.hardware_fit,
        });
      }
      if (kind === "dataset" && tree.dataset_files.length > 0) {
        const total = tree.dataset_files.reduce((sum, f) => sum + (f.size_bytes || 0), 0);
        options.push({
          key: "bundle:dataset",
          kind: "dataset",
          label: `${labels.datasetFiles} (${tree.dataset_files.length}) · ${total ? formatBytesCompact(total) : labels.diskSizeUnknown}`,
          sizeBytes: total,
        });
      }
    }
    // A link to one file must never silently select another quant or download the full repository.
    if (item.linked_file) return options.filter((option) => option.path === item.linked_file);
    const fallbackCanPull = hasValidSha && (kind === "dataset" || item.has_safetensors || item.has_gguf);
    if (!options.length && fallbackCanPull) {
      const sizeBytes = item.total_safetensors_bytes || item.total_gguf_bytes || 0;
      options.push({
        key: "pinned:all",
        kind: "pinned_all",
        label: `${t("studio.hf.pullPinnedAction")}${sizeBytes ? ` · ${formatBytesCompact(sizeBytes)}` : ""}`,
        sizeBytes,
      });
    }
    return options;
  }, [tree, kind, hasValidSha, item.linked_file, item.has_safetensors, item.has_gguf, item.total_safetensors_bytes, item.total_gguf_bytes, labels, t]);

  const chosen = choice && downloadOptions.find((opt) => opt.key === choice.key && opt.digest === choice.digest);
  useEffect(() => {
    // While refreshing, fallback options are not evidence that the chosen
    // file disappeared. Only the completed tree can discard an old choice.
    if (tree && !loading && choice && !chosen) setChoice(null);
  }, [tree, loading, choice, chosen]);

  const selected = chosen || downloadOptions[0];
  const diskFree = tree?.free_disk_bytes;
  const diskKnown = typeof diskFree === "number" && Number.isFinite(diskFree) && diskFree >= 0;
  const isQuant = selected?.kind === "gguf";
  const isFallback = selected?.kind === "pinned_all" && kind === "model" && item.has_gguf;
  // Scope both the cache badge and actions to the *selected* file, not the first
  // pull at this commit. A GGUF path must come from the current library index.
  const pulledEntry = ready && !loading && selected && hasValidSha && tree?.repo_id === repoId
    && tree.revision === revision && tree.kind === kind ? pulledEntries.find((entry) => {
      if (entry.repo_id !== repoId || entry.revision !== revision || entry.kind !== kind) return false;
      if (!isQuant) return !entry.gguf_origin && entry.base_model_path === entry.local_dir;
      const origin = entry.gguf_origin;
      if (!selected.path || kind !== "model" || !entry.local_dir || origin?.source !== "hub"
          || origin.repo_id !== repoId || origin.revision !== revision
          || !/^[a-f0-9]{64}$/.test(entry.gguf_verify_id ?? "")
          || origin.file_count !== (selected.shardCount || 1) || entry.file_count !== origin.file_count
          || (selected.sizeBytes && selected.sizeBytes !== entry.total_bytes)) return false;
      const sep = entry.local_dir.includes("\\") ? "\\" : "/";
      const path = [entry.local_dir, ...selected.path.split("/")].join(sep);
      const file = origin.files.find((row) => row.filename === selected.path)
        ?? (hfPreview(selected.path) !== selected.path ? origin.files[0] : undefined);
      return entry.base_model_path === path && (entry.artifact_path === null || entry.artifact_path === path)
        && !!file && /^[a-f0-9]{64}$/.test(file.sha256) && (!selected.digest || file.sha256 === selected.digest);
    }) : undefined;
  const cacheCandidate = isQuant && !!pulledEntry;
  const shortDisk = isQuant && diskKnown && selected.sizeBytes > diskFree;
  // Disk is a hard gate for new transfers. A cached copy must still be rehashed by the backend.
  const canDownload = ready && !loading && Boolean(selected) && hasValidSha && (!shortDisk || !!cacheCandidate);
  const memory = selected?.sizeBytes && selected.fit?.estimated_memory_bytes;

  const shortTitle = repoId.includes("/") ? repoId.split("/").slice(1).join("/") : repoId;
  const familyLabel = item.model_family_hint === "vlm"
    ? labels.familyVlm
    : item.model_family_hint === "whisper_asr"
      ? labels.familyWhisper
      : labels.familyTextLlm;
  const formatTags = [
    ...(item.has_gguf ? ["GGUF"] : []),
    ...(item.has_safetensors ? ["Safetensors"] : []),
  ];
  const capabilityTags = item.tags
    .filter((tag) => !/^(safetensors|gguf|license:|region:|arxiv:|base_model:)/i.test(tag))
    .slice(0, 6);

  return (
    <section className="hf-detail-pane hf-tui-detail" aria-label={labels.inspect}>
      <header className="hf-hero">
        <div className="hf-hero-main">
          <ModelAvatar repoId={repoId} family={item.model_family_hint} avatarDataUrl={item.avatar_data_url} size="lg" />
          <div className="hf-hero-title">
            <h3 className="hf-tui-legend">{hfPreview(shortTitle)}</h3>
            <code className="hf-repo-id">{hfPreview(repoId)}</code>
          </div>
        </div>
        <a
          className="secondary-action hf-web-link"
          href={safeHubUrl(repoId, kind)}
          target="_blank"
          rel="noopener noreferrer"
        >
          {labels.openOnWeb} ↗
        </a>
      </header>

      <div className="hf-stats-strip">
        <span className="d5-badge">↓ {formatCompactCount(item.downloads)}</span>
        <span className="d5-badge">♥ {formatCompactCount(item.likes)}</span>
        {item.license && <span className="d5-badge">{item.license}</span>}
        {hasValidSha && (
          <span className="d5-badge" title={revision}>
            SHA {revision.slice(0, 10)}
          </span>
        )}
        {pulledEntry && <span className="d5-badge hf-downloaded-badge">{labels.downloaded}</span>}
      </div>

      <div className="hf-download-card">
        <div className="hf-section-head">
          <strong>{labels.downloadOptions}</strong>
          <span className="d5-badge">{labels.downloadTargetLocal}</span>
        </div>

        {loading && <p className="d5-subcopy" role="status">{labels.loading}</p>}
        {error !== null && <p className="action-error" role="alert">{error || t("common.error.action")}</p>}

        {tree && item.linked_file && !downloadOptions.length && <p role="alert">{labels.missingQuant}</p>}
        {downloadOptions.length > 0 && (
          <select
            className="hf-quant-select"
            aria-label={labels.selectFormatLabel}
            value={selected?.key ?? ""}
            onChange={(event) => {
              const option = downloadOptions.find((opt) => opt.key === event.target.value);
              if (option) setChoice({ key: option.key, digest: option.digest });
            }}
            disabled={pulling}
          >
            {downloadOptions.map((option) => (
              <option key={option.key} value={option.key}>
                {option.label}
              </option>
            ))}
          </select>
        )}

        {selected && (isQuant || isFallback) && !loading && (
          <section aria-label={labels.beforeDownload} className="d5-subcopy" style={{ overflowWrap: "anywhere" }}>
            <div>SHA <code>{revision}</code></div>
            {selected.path && <div><code>{hfPreview(selected.path)}</code></div>}
            <div>{labels.fileSize}: {isQuant && selected.sizeBytes ? formatBytesCompact(selected.sizeBytes) : labels.preflightUnknown}
              {" · "}{labels.freeDisk}: {diskKnown ? formatBytesCompact(diskFree) : labels.preflightUnknown}</div>
            <div>{labels.fileLicense}: {item.license || labels.preflightUnknown}</div>
            <div>{selected.fit?.unified_memory ? labels.sharedEstimate : labels.runEstimate}:{" "}
              {memory ? formatBytesCompact(memory) : labels.preflightUnknown}</div>
            <div>{labels.trainingSeparate}</div>
            {shortDisk && <p role="alert">{labels.diskLow}</p>}
            {selected.fit?.fit_tier === "TOO_LARGE" && <p role="status">{labels.memoryLow}</p>}
          </section>
        )}
        <div className="hf-download-footer">
          <div className="d5-actions">
            {selected?.fit && <FitBadge fit={selected.fit} labels={labels} />}
          </div>
          <div className="d5-actions">
            {pulledEntry && (
              <HfModelActions key={selected.key} entry={pulledEntry} hardware={hardware} onSelectBaseModel={onSelectBaseModel} />
            )}
            <button
              type="button"
              className="primary-action hf-download-btn"
              disabled={!canDownload || pulling}
              onClick={() => selected && void onPull(selected.path ? { path: selected.path } : {})}
            >
              {pulling
                ? labels.downloadingAction
                : selected?.kind === "gguf"
                  ? `${labels.downloadQuant}${selected.sizeBytes ? ` (${formatBytesCompact(selected.sizeBytes)})` : ""}`
                  : `${labels.downloadAction}${selected?.sizeBytes ? ` (${formatBytesCompact(selected.sizeBytes)})` : ""}`}
            </button>
          </div>
        </div>
      </div>

      <div className="hf-details-card">
        <h4>{labels.detailsHeading}</h4>
        <div className="hf-details-grid">
          {item.parameter_count_hint && (
            <div className="hf-meta-item">
              <span className="hf-meta-label">{labels.parameters}</span>
              <span className="d5-badge">{item.parameter_count_hint}</span>
            </div>
          )}
          {kind === "model" && (
            <div className="hf-meta-item">
              <span className="hf-meta-label">{labels.family}</span>
              <span className="d5-badge">{familyLabel}</span>
            </div>
          )}
          {formatTags.length > 0 && (
            <div className="hf-meta-item">
              <span className="hf-meta-label">{labels.formats}</span>
              <span className="d5-badge">{formatTags.join(" · ")}</span>
            </div>
          )}
          {item.license && (
            <div className="hf-meta-item">
              <span className="hf-meta-label">{labels.license}</span>
              <span className="d5-badge">{item.license}</span>
            </div>
          )}
        </div>
        {capabilityTags.length > 0 && (
          <div className="d5-actions">
            <span className="hf-meta-label">{labels.capabilities}</span>
            {capabilityTags.map((tag) => (
              <span key={tag} className="d5-badge">{tag}</span>
            ))}
          </div>
        )}
        <p className="d5-subcopy">{labels.securityNote}</p>
      </div>

      {readmeBlocks.length > 0 && (
        <div className="hf-readme-card" data-testid="hf-readme-card">
          <h4>{labels.readmeHeading}</h4>
          <div className="hf-readme-body">
            {visibleReadmeBlocks.map((block, index) => {
              if (block.kind === "heading") {
                return <h5 key={index}>{renderInlineMarkdown(block.text)}</h5>;
              }
              if (block.kind === "list") {
                return (
                  <ul key={index}>
                    {block.items.map((itemText, itemIdx) => (
                      <li key={itemIdx}>{renderInlineMarkdown(itemText)}</li>
                    ))}
                  </ul>
                );
              }
              return <p key={index}>{renderInlineMarkdown(block.text)}</p>;
            })}
          </div>
          {readmeBlocks.length > README_PREVIEW_BLOCKS && (
            <button
              type="button"
              className="secondary-action hf-readme-toggle"
              aria-expanded={readmeExpanded}
              onClick={() => setReadmeExpanded((prev) => !prev)}
            >
              {readmeExpanded ? labels.readmeCollapse : labels.readmeExpand}
            </button>
          )}
        </div>
      )}

      {tree && (
        <div className="hf-files-card">
          <h4>{labels.files}</h4>
          {!!tree.safetensors_bundle.files.length && (
            <CatalogFiles
              label={tree.safetensors_bundle.is_lora_adapter ? labels.adapterBundle : labels.safeTensorsBundle}
              files={tree.safetensors_bundle.files}
              labels={labels}
            />
          )}
          <CatalogFiles label={labels.configFiles} files={tree.config_files} labels={labels} />
          <CatalogFiles label={labels.datasetFiles} files={tree.dataset_files} labels={labels} />
          {!tree.safetensors_bundle.files.length && !tree.config_files.length && !tree.dataset_files.length && (
            <p className="d5-subcopy">{labels.noFiles}</p>
          )}
          {!!tree.blocked_files.length && (
            <details className="hf-file-group">
              <summary>{labels.blockedFiles} ({tree.blocked_files.length})</summary>
              <ul className="hf-file-list">
                {tree.blocked_files.map(({ path, reason }) => (
                  <li key={path}>
                    <code>{hfPreview(path)}</code> · {labels[reason as keyof HfBrowserLabels] ?? reason}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  );
}
