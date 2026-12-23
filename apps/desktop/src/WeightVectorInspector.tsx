import { memo, useEffect, useMemo, useRef, useState } from "react";
import {
  DesktopIpcError,
  desktopIpc,
  isCheckpointDirectoryInspection,
  type CheckpointInspectionResult,
  type StudioRun,
  type StudioVector,
  type StudioWeightsInspectResult,
  type VectorInspectionResult,
  type WeightHistogramBin,
  type WeightInspectionResult,
  type WeightTensorSummary,
} from "./desktopIpc";
import { InfoPopover } from "./ContextHelp";
import { type TranslationKey, useI18n } from "./i18n";
import { appendOutput, pushToast } from "./workbenchBus";

export function formatLayerRanges(selected: string[], orderedAll: string[]): string {
  if (!selected.length || !orderedAll.length) return "";
  const indexMap = new Map(orderedAll.map((key, idx) => [key, idx]));
  const indices = selected
    .map((key) => indexMap.get(key))
    .filter((idx): idx is number => idx !== undefined)
    .sort((a, b) => a - b);
  if (!indices.length) return "";

  const out: string[] = [];
  let start = indices[0];
  let prev = indices[0];
  for (let i = 1; i < indices.length; i += 1) {
    const cur = indices[i];
    if (cur === prev + 1) {
      prev = cur;
      continue;
    }
    out.push(start === prev ? orderedAll[start] : `${orderedAll[start]}-${orderedAll[prev]}`);
    start = cur;
    prev = cur;
  }
  out.push(start === prev ? orderedAll[start] : `${orderedAll[start]}-${orderedAll[prev]}`);
  return out.join(", ");
}

export function formatCompactCount(n: number): string {
  if (!Number.isFinite(n)) return "0";
  const abs = Math.abs(n);
  if (abs >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`;
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (abs >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(Math.round(n));
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${Math.round(bytes)} B`;
}

export function formatInspectorError(err: unknown, t: (key: TranslationKey) => string): string {
  if (!(err instanceof DesktopIpcError)) return t("common.error.action");
  return `${t("common.error.action")} (${err.diagnostic.code})`;
}

type LayerPickerProps = {
  all: string[];
  value: string[];
  onChange: (next: string[]) => void;
  layerScales?: Record<string, number>;
  disabled?: boolean;
};

export function LayerPicker({ all, value, onChange, layerScales, disabled = false }: LayerPickerProps) {
  const { t } = useI18n();
  const [anchor, setAnchor] = useState<string | null>(null);
  const selectedSet = useMemo(() => new Set(value), [value]);
  const indexMap = useMemo(() => new Map(all.map((key, idx) => [key, idx])), [all]);
  const dragRef = useRef<{ turnOn: boolean; sel: Set<string> } | null>(null);

  useEffect(() => {
    const clearDrag = () => {
      dragRef.current = null;
    };
    window.addEventListener("mouseup", clearDrag);
    return () => window.removeEventListener("mouseup", clearDrag);
  }, []);

  if (!all.length) return null;

  const sortSelected = (sel: Set<string>) => all.filter((key) => sel.has(key));
  const hasEncoderDecoder = all.some((k) => k.startsWith("E")) && all.some((k) => k.startsWith("D"));

  function onCellMouseDown(layerKey: string, ev: React.MouseEvent<HTMLButtonElement>) {
    if (disabled) return;
    ev.preventDefault();
    if (ev.shiftKey && anchor !== null) {
      const aIdx = indexMap.get(anchor);
      const bIdx = indexMap.get(layerKey);
      if (aIdx !== undefined && bIdx !== undefined) {
        const [lo, hi] = aIdx <= bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
        const turnOn = !selectedSet.has(layerKey);
        const next = new Set(selectedSet);
        for (let i = lo; i <= hi; i += 1) {
          if (turnOn) next.add(all[i]);
          else next.delete(all[i]);
        }
        setAnchor(layerKey);
        onChange(sortSelected(next));
        return;
      }
    }
    const turnOn = !selectedSet.has(layerKey);
    const sel = new Set(selectedSet);
    if (turnOn) sel.add(layerKey);
    else sel.delete(layerKey);
    dragRef.current = { turnOn, sel };
    setAnchor(layerKey);
    onChange(sortSelected(sel));
  }

  function onCellMouseEnter(layerKey: string) {
    if (disabled) return;
    const drag = dragRef.current;
    if (!drag) return;
    if (drag.turnOn === drag.sel.has(layerKey)) return;
    if (drag.turnOn) drag.sel.add(layerKey);
    else drag.sel.delete(layerKey);
    onChange(sortSelected(drag.sel));
  }

  function onCellKeyDown(layerKey: string, ev: React.KeyboardEvent<HTMLButtonElement>) {
    if (disabled) return;
    if (ev.key !== "Enter" && ev.key !== " ") return;
    ev.preventDefault();
    const next = new Set(selectedSet);
    if (next.has(layerKey)) next.delete(layerKey);
    else next.add(layerKey);
    setAnchor(layerKey);
    onChange(sortSelected(next));
  }

  return (
    <div className="wvi-layerpicker">
      <div className="wvi-lp-cells" role="group" aria-label={t("weights.layerPickerLabel")}>
        {all.map((layerKey) => {
          const isSelected = selectedSet.has(layerKey);
          const customScale = layerScales?.[layerKey];
          const isScaled = customScale !== undefined && Math.abs(customScale - 1) > 1e-6;
          return (
            <button
              key={layerKey}
              type="button"
              disabled={disabled}
              aria-pressed={isSelected}
              className={`wvi-lp-cell${isSelected ? " on" : ""}${isScaled ? " scaled" : ""}`}
              title={
                isScaled
                  ? `${layerKey} (${customScale.toFixed(2)}×)`
                  : layerKey
              }
              onMouseDown={(e) => onCellMouseDown(layerKey, e)}
              onMouseEnter={() => onCellMouseEnter(layerKey)}
              onKeyDown={(e) => onCellKeyDown(layerKey, e)}
            >
              <span>{layerKey}</span>
              {isScaled && <span className="wvi-lp-scale">{customScale.toFixed(1)}×</span>}
            </button>
          );
        })}
      </div>
      <div className="wvi-lp-quick">
        <button type="button" className="secondary-action" disabled={disabled} onClick={() => onChange([...all])}>
          {t("weights.layerSelectAll")}
        </button>
        <button type="button" className="secondary-action" disabled={disabled} onClick={() => onChange([])}>
          {t("weights.layerSelectNone")}
        </button>
        {hasEncoderDecoder && (
          <>
            <button
              type="button"
              className="secondary-action"
              disabled={disabled}
              onClick={() => onChange(all.filter((k) => k.startsWith("E")))}
            >
              {t("weights.layerSelectEncoder")}
            </button>
            <button
              type="button"
              className="secondary-action"
              disabled={disabled}
              onClick={() => onChange(all.filter((k) => k.startsWith("D")))}
            >
              {t("weights.layerSelectDecoder")}
            </button>
          </>
        )}
      </div>
    </div>
  );
}

const WeightTileSvg = memo(function WeightTileSvg({ tile, label }: { tile: number[][]; label: string }) {
  const rows = tile.length;
  const cols = tile[0]?.length ?? 0;
  if (!rows || !cols) return null;
  const maxAbs = Math.max(
    1e-9,
    ...tile.flatMap((row) => row.map((v) => Math.abs(v))),
  );
  const cellSize = 18;
  const gap = 2;
  const w = cols * (cellSize + gap) - gap;
  const h = rows * (cellSize + gap) - gap;

  return (
    <svg
      className="wvi-tile-svg"
      viewBox={`0 0 ${w} ${h}`}
      role="img"
      aria-label={label}
    >
      {tile.map((row, r) =>
        row.map((val, c) => {
          const ratio = Math.min(1, Math.abs(val) / maxAbs);
          const opacity = 0.15 + 0.85 * ratio;
          const fill = val >= 0 ? "#33866f" : "#c75146";
          return (
            <rect
              key={`${r}-${c}`}
              x={c * (cellSize + gap)}
              y={r * (cellSize + gap)}
              width={cellSize}
              height={cellSize}
              rx={2}
              fill={fill}
              fillOpacity={Number(opacity.toFixed(3))}
            >
              <title>{`[${r},${c}] = ${val.toFixed(5)}`}</title>
            </rect>
          );
        }),
      )}
    </svg>
  );
});

const HistogramSvg = memo(function HistogramSvg({ bins, label }: { bins: WeightHistogramBin[]; label: string }) {
  if (!bins.length) return null;
  const useCount = bins.some((b) => b.count > 0);
  const maxVal = Math.max(
    1e-9,
    ...bins.map((b) => (useCount ? b.count : b.norm)),
  );
  const viewW = 240;
  const viewH = 72;
  const step = viewW / bins.length;
  const barW = Math.max(2, step - 3);
  const minEdge = bins[0].start;
  const maxEdge = bins[bins.length - 1].end;

  return (
    <div className="wvi-svg-box">
      <svg className="wvi-hist-svg" viewBox={`0 0 ${viewW} ${viewH}`} role="img" aria-label={label}>
        {bins.map((bin, idx) => {
          const raw = useCount ? bin.count : bin.norm;
          const barH = Math.max(2, (raw / maxVal) * (viewH - 8));
          const x = idx * step + 1.5;
          const y = viewH - barH - 2;
          const mid = (bin.start + bin.end) / 2;
          const fill = mid >= 0 ? "var(--accent)" : "#c75146";
          return (
            <rect key={`${idx}-${bin.start}`} x={x} y={y} width={barW} height={barH} rx={2} fill={fill} fillOpacity={0.85}>
              <title>{`[${bin.start.toFixed(4)}, ${bin.end.toFixed(4)}): ${useCount ? `${bin.count}` : bin.norm.toFixed(4)}`}</title>
            </rect>
          );
        })}
      </svg>
      <div className="wvi-axis-labels">
        <span>{minEdge.toFixed(3)}</span>
        <span>{((minEdge + maxEdge) / 2).toFixed(3)}</span>
        <span>{maxEdge.toFixed(3)}</span>
      </div>
    </div>
  );
});

const MagnitudeWaveformSvg = memo(function MagnitudeWaveformSvg({ profile, label }: { profile: number[]; label: string }) {
  if (!profile.length) return null;
  const maxMag = Math.max(1e-9, ...profile.map((v) => Math.abs(v)));
  const viewW = 320;
  const viewH = 76;
  const step = viewW / profile.length;
  const barW = Math.max(1.5, step - 1.5);

  return (
    <div className="wvi-svg-box">
      <svg className="wvi-hist-svg" viewBox={`0 0 ${viewW} ${viewH}`} role="img" aria-label={label}>
        {profile.map((mag, idx) => {
          const barH = Math.max(2, (Math.abs(mag) / maxMag) * (viewH - 8));
          const fill = mag >= 0 ? "var(--accent)" : "#c75146";
          const formatted = mag >= 0 ? `+${mag.toFixed(4)}` : mag.toFixed(4);
          return (
            <rect
              key={idx}
              x={idx * step + 0.75}
              y={viewH - barH - 2}
              width={barW}
              height={barH}
              rx={1}
              fill={fill}
              fillOpacity={0.85}
            >
              <title>{`#${idx}: ${formatted}`}</title>
            </rect>
          );
        })}
      </svg>
    </div>
  );
});

function computeTotalEffectiveNorm(res: WeightInspectionResult): number {
  return Math.sqrt(
    res.layers.reduce((acc, layer) => acc + layer.effective_norm * layer.effective_norm, 0),
  );
}

export type BehaviorPresetId = "boost_style" | "reduce_overfit" | "preserve_grammar";

export type WeightRegionAnalysis = {
  syntaxRange: string;
  reasoningRange: string;
  styleRange: string;
  syntaxPct: number;
  reasoningPct: number;
  stylePct: number;
  attnPct: number;
  mlpPct: number;
  dominantZone: "syntax" | "reasoning" | "style" | "balanced";
  dominantModule: "attention" | "mlp" | "balanced";
};

const ATTN_MODULES = new Set(["q_proj", "k_proj", "v_proj", "o_proj", "out_proj", "c_attn"]);
const MLP_MODULES = new Set(["gate_proj", "up_proj", "down_proj", "fc1", "fc2", "c_fc", "c_proj"]);

function formatZoneLabel(keys: string[]): string {
  if (keys.length === 0) return "—";
  if (keys.length === 1) return keys[0];
  return `${keys[0]}–${keys[keys.length - 1]}`;
}

export function analyzeWeightRegions(res: WeightInspectionResult): WeightRegionAnalysis {
  const layers = res.layers;
  const n = layers.length;
  if (n === 0) {
    return {
      syntaxRange: "—",
      reasoningRange: "—",
      styleRange: "—",
      syntaxPct: 0,
      reasoningPct: 0,
      stylePct: 0,
      attnPct: 50,
      mlpPct: 50,
      dominantZone: "balanced",
      dominantModule: "balanced",
    };
  }
  const sEnd = Math.max(1, Math.ceil(n / 3));
  const rEnd = Math.max(sEnd, Math.ceil((2 * n) / 3));
  const syntaxSlice = layers.slice(0, sEnd);
  const reasoningSlice = layers.slice(sEnd, rEnd);
  const styleSlice = layers.slice(rEnd);

  const sumNorm = (slice: typeof layers) =>
    slice.reduce((acc, item) => acc + Math.max(0, item.effective_norm), 0);

  const sVal = sumNorm(syntaxSlice);
  const rVal = sumNorm(reasoningSlice);
  const stVal = sumNorm(styleSlice);
  const totalZone = sVal + rVal + stVal;

  const syntaxPct = totalZone > 0 ? Math.round((sVal / totalZone) * 100) : 34;
  const reasoningPct = totalZone > 0 ? Math.round((rVal / totalZone) * 100) : 33;
  const stylePct = Math.max(0, 100 - syntaxPct - reasoningPct);

  let attnSum = 0;
  let mlpSum = 0;
  for (const layer of layers) {
    for (const [sub, stats] of Object.entries(layer.submodules)) {
      const leaf = sub.split(".").pop() ?? sub;
      const val = Math.max(0, stats.effective_norm);
      if (ATTN_MODULES.has(leaf)) attnSum += val;
      else if (MLP_MODULES.has(leaf)) mlpSum += val;
    }
  }
  const modTotal = attnSum + mlpSum;
  const attnPct = modTotal > 0 ? Math.round((attnSum / modTotal) * 100) : 50;
  const mlpPct = modTotal > 0 ? Math.max(0, 100 - attnPct) : 50;

  const maxZ = Math.max(syntaxPct, reasoningPct, stylePct);
  const minZ = Math.min(syntaxPct, reasoningPct, stylePct);
  let dominantZone: WeightRegionAnalysis["dominantZone"] = "balanced";
  if (maxZ - minZ > 8) {
    if (stylePct >= reasoningPct && stylePct >= syntaxPct) dominantZone = "style";
    else if (syntaxPct >= reasoningPct && syntaxPct >= stylePct) dominantZone = "syntax";
    else dominantZone = "reasoning";
  }

  let dominantModule: WeightRegionAnalysis["dominantModule"] = "balanced";
  if (attnPct - mlpPct >= 10) dominantModule = "attention";
  else if (mlpPct - attnPct >= 10) dominantModule = "mlp";

  return {
    syntaxRange: formatZoneLabel(syntaxSlice.map((l) => l.layer_key)),
    reasoningRange: formatZoneLabel(reasoningSlice.map((l) => l.layer_key)),
    styleRange: formatZoneLabel(styleSlice.map((l) => l.layer_key)),
    syntaxPct,
    reasoningPct,
    stylePct,
    attnPct,
    mlpPct,
    dominantZone,
    dominantModule,
  };
}

export function buildBehaviorPresetScales(
  layerKeys: string[],
  preset: BehaviorPresetId,
): { scales: Record<string, number>; focusLayers: string[]; activeScale: number } {
  const n = layerKeys.length;
  if (n === 0) return { scales: {}, focusLayers: [], activeScale: 1.0 };
  const sEnd = Math.max(1, Math.ceil(n / 3));
  const rEnd = Math.max(sEnd, Math.ceil((2 * n) / 3));

  const scales: Record<string, number> = {};
  const early = layerKeys.slice(0, sEnd);
  const mid = layerKeys.slice(sEnd, rEnd);
  const late = layerKeys.slice(rEnd);

  if (preset === "boost_style") {
    for (const k of mid) scales[k] = 1.05;
    for (const k of late) scales[k] = 1.35;
    const focus = late.length > 0 ? late : mid;
    return { scales, focusLayers: focus, activeScale: 1.35 };
  }
  if (preset === "reduce_overfit") {
    for (const k of early) scales[k] = 0.75;
    for (const k of mid) scales[k] = 0.65;
    for (const k of late) scales[k] = 0.85;
    const focus = mid.length > 0 ? mid : early;
    return { scales, focusLayers: focus, activeScale: 0.65 };
  }
  // preserve_grammar
  for (const k of early) scales[k] = 0.25;
  for (const k of mid) scales[k] = 0.9;
  for (const k of late) scales[k] = 1.15;
  return { scales, focusLayers: early, activeScale: 0.25 };
}

const WeightMatrix = memo(function WeightMatrix({
  inspection, maxEffectiveNorm, globalScale, layerScales, zeroModules, selectedCell, onSelect,
}: {
  inspection: WeightInspectionResult;
  maxEffectiveNorm: number;
  globalScale: string;
  layerScales: Record<string, number>;
  zeroModules: string[];
  selectedCell: { layerKey: string; submodule: string } | null;
  onSelect: (cell: { layerKey: string; submodule: string }) => void;
}) {
  const { t } = useI18n();
  const parsedGlobalScale = Number.isFinite(Number(globalScale)) ? Number(globalScale) : 1.0;
  return (
    <div className="wvi-heatmap-wrap">
      <table className="wvi-heatmap-table">
        <thead>
          <tr>
            <th>{t("weights.heatmapLayerCol")}</th>
            {inspection.submodules.map((sub) => (
              <th key={sub} className={zeroModules.includes(sub) ? "wvi-heat-muted" : undefined}>
                {sub}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {inspection.layers.map((layer) => {
            const layerOverride = layerScales[layer.layer_key];
            const layerScaled = layerOverride !== undefined && Math.abs(layerOverride - 1) > 1e-6;
            return (
              <tr key={layer.layer_key}>
                <th>
                  <span className="wvi-layer-tag">{layer.layer_key}</span>
                  {layerScaled && <span className="wvi-lp-scale">{` ${layerOverride.toFixed(2)}×`}</span>}
                </th>
                {inspection.submodules.map((sub) => {
                  const stats = layer.submodules[sub];
                  if (!stats) {
                    return <td key={sub} className="wvi-heat-empty">·</td>;
                  }
                  const ratio = Math.min(1, stats.effective_norm / maxEffectiveNorm);
                  const mixPct = Math.round(8 + 42 * ratio);
                  const isSelected =
                    selectedCell?.layerKey === layer.layer_key &&
                    selectedCell?.submodule === sub;
                  const isMuted = zeroModules.includes(sub);
                  const effectiveFactor = isMuted ? 0 : parsedGlobalScale * (layerOverride ?? 1.0);
                  const isZeroPending = Math.abs(effectiveFactor) < 1e-6;
                  const isChangedPending = Math.abs(effectiveFactor - 1.0) > 1e-6;
                  const projectedNorm = stats.effective_norm * Math.abs(effectiveFactor);
                  return (
                    <td key={sub}>
                      <button
                        type="button"
                        className={`wvi-heat-cell${isSelected ? " selected" : ""}${isZeroPending ? " wvi-heat-muted" : ""}${!isZeroPending && isChangedPending ? " pending" : ""}`}
                        style={{
                          backgroundColor: `color-mix(in srgb, var(--accent) ${mixPct}%, var(--surface-subtle))`,
                        }}
                        aria-label={`${layer.layer_key} ${sub} ${stats.effective_norm.toFixed(2)}`}
                        title={
                          isChangedPending
                            ? `${layer.layer_key} · ${sub}: eff=${stats.effective_norm.toFixed(4)} → ${projectedNorm.toFixed(4)} (${effectiveFactor.toFixed(2)}×), L2=${stats.l2_norm.toFixed(4)}`
                            : `${layer.layer_key} · ${sub}: eff=${stats.effective_norm.toFixed(4)}, L2=${stats.l2_norm.toFixed(4)}, rms=${stats.rms.toFixed(4)}`
                        }
                        onClick={() => onSelect({ layerKey: layer.layer_key, submodule: sub })}
                      >
                        {stats.effective_norm.toFixed(2)}
                      </button>
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
});

function superWeightWarnings(result: object) {
  const rows = "super_weight_warnings" in result ? result.super_weight_warnings : null;
  if (!Array.isArray(rows)) return null;
  return rows.map(row => {
    if (typeof row === "string") return row;
    if (!row || typeof row !== "object") return JSON.stringify(row);
    return Object.entries(row).map(([key, value]) =>
      key === "name" ? String(value) : `${key} = ${typeof value === "object" ? JSON.stringify(value) : value}`
    ).join(" · ");
  });
}

function SuperWeightGuard({ inspection }: { inspection: StudioWeightsInspectResult }) {
  const vi = useI18n().language === "vi";
  const [warnings, setWarnings] = useState(() => superWeightWarnings(inspection));
  const [scanning, setScanning] = useState(false);
  const [failed, setFailed] = useState(false);
  async function scan() {
    setScanning(true);
    try {
      const rows = superWeightWarnings(await desktopIpc.impactXray({ target: inspection.source_path }));
      setWarnings(rows);
      setFailed(!rows);
    } catch {
      setFailed(true);
    } finally {
      setScanning(false);
    }
  }
  return <div className="wvi-notice" role={warnings?.length ? "alert" : "status"}>
    <strong>{vi ? "Cảnh báo trọng số bất thường" : "Super-Weight Guard"}</strong>
    {" · "}{vi ? "Không tự động bảo vệ" : "No automatic protection"}
    {warnings?.length ? <ul className="wvi-warnings">{warnings.map((row, i) =>
      <li key={i}>{row}</li>)}</ul> : warnings ?
      <div>{vi ? "Không phát hiện bất thường" : "No outliers reported"}</div> :
      <div>{failed ? (vi ? "Không có kết quả" : "Scan unavailable") : (vi ? "Chưa quét" : "Not scanned")}
        {" "}<button type="button" disabled={scanning || !inspection.source_path} onClick={scan}>
          {scanning ? "…" : vi ? "Quét bằng X-Ray" : "Scan with X-Ray"}
        </button>
      </div>}
  </div>;
}

function parseDirections(raw: string): number[][] | null {
  try {
    const rows = JSON.parse(raw);
    if (Array.isArray(rows) && rows.length >= 2 && rows.every(row =>
      Array.isArray(row) && row.length === rows[0].length && row.every(Number.isFinite) &&
      row.some(n => n !== 0))) return rows;
  } catch { /* Incomplete JSON while typing. */ }
  return null;
}

const ggufProjection: Record<string, string> = {
  o_proj: "attn_output", q_proj: "attn_q", k_proj: "attn_k", v_proj: "attn_v",
  down_proj: "ffn_down", up_proj: "ffn_up", gate_proj: "ffn_gate",
};

type WorkbenchProps = {
  checkpoint: CheckpointInspectionResult;
  vectors: StudioVector[];
  busy: boolean;
  onBakeBusy?: (busy: boolean) => void;
  onApplied: () => Promise<void> | void;
};

function SurgeryWorkbench({ checkpoint, vectors, busy, onBakeBusy, onApplied }: WorkbenchProps) {
  const { language, t } = useI18n();
  const vi = language === "vi";
  const [goal, setGoal] = useState<"behavior" | "quant" | "sae" | null>(null);
  const [alpha, setAlpha] = useState(1);
  const [output, setOutput] = useState("");
  const [scale, setScale] = useState(false);
  const [applying, setApplying] = useState(false);
  const [receipt, setReceipt] = useState("");
  const [error, setError] = useState("");
  const expert = useRef<HTMLDetailsElement>(null);
  const [norm, setNorm] = useState(false);
  const [heads, setHeads] = useState("");
  const [count, setCount] = useState("");
  const [sae, setSae] = useState(false);
  const [raw, setRaw] = useState("");
  const [vector, setVector] = useState("");
  const [layer, setLayer] = useState(checkpoint.layer_indices[0]);
  const modules = checkpoint.targetable_submodules;
  const preferred = modules.filter(m => /(^|\.)(down_proj|o_proj)$/.test(m));
  const [selected, setSelected] = useState(preferred);

  function choose(next: NonNullable<typeof goal>) {
    setReceipt("");
    setError("");
    setGoal(next);
    setSelected(preferred);
    setHeads("");
    setCount("");
    setNorm(next === "behavior");
    setSae(next === "sae");
    setScale(false);
    if (expert.current) expert.current.open = next !== "behavior";
  }

  const guarded = !!heads.trim();
  const targets = guarded ? selected.filter(m => /(^|\.)o_proj$/.test(m)) : selected;
  const indices = [...new Set(heads.split(",").map(Number))];
  const total = Number(count);
  const invalidHeads = guarded && (!/^\d+(?:\s*,\s*\d+)*$/.test(heads.trim()) ||
    !Number.isSafeInteger(total) || indices.some(n => n >= total) || indices.length >= total);
  const directions = useMemo(() => sae ? parseDirections(raw) : null, [sae, raw]);
  const payload = {
    source_path: checkpoint.checkpoint_dir,
    mode: scale ? "layer_scale" as const : "orthogonalize" as const,
    ...(output.trim() && { output_name: output.trim() }),
    ...(scale ? { layer_scale: alpha } : { alpha }),
    layer_indices: [layer], target_submodules: targets,
    ...(norm && { preserve_norm: true }),
    ...(guarded && { head_surgery: { num_heads: total, protected_heads: indices } }),
    ...(!scale && (sae ? { subspace_directions: directions } : { vector_id: vector.trim() })),
  };
  const rules = targets.map(module => {
    const projection = module.split(".").pop()!;
    const path = module.includes(".") ? module :
      (["down_proj", "up_proj", "gate_proj"].includes(module) ? "mlp." : "self_attn.") + module;
    const name = `model.layers.${layer}.${path}`;
    const mapped = /^(mlp|self_attn)\.\w+$/.test(path) && Object.hasOwn(ggufProjection, projection);
    const gguf = mapped ? `blk.${layer}.${ggufProjection[projection]}` : name;
    const precision = ["o_proj", "down_proj"].includes(projection) ? "Q8_0" : "Q6_K";
    return `^${gguf.replaceAll(".", "\\.")}\\.weight$=${precision}\nMLX  ${name} → 6 bits`;
  });
  const valid = !invalidHeads && targets.length > 0 && layer != null &&
    (scale || (sae ? !!directions : !!vector.trim()));
  async function apply() {
    if (!valid || applying || busy) return;
    setApplying(true);
    onBakeBusy?.(true);
    setError("");
    setReceipt("");
    try {
      const result = await desktopIpc.studioWeightsStreamBake({
        sourcePath: payload.source_path,
        mode: payload.mode,
        ...(payload.output_name && { outputName: payload.output_name }),
        ...(scale ? { layerScale: String(alpha) } : { alpha: String(alpha) }),
        ...(!scale && !sae && { vectorId: vector.trim() }),
        preserveNorm: norm,
        headSurgery: guarded ? JSON.stringify(payload.head_surgery) : undefined,
        subspaceDirections: sae && directions ? JSON.stringify(directions) : undefined,
        layerIndices: JSON.stringify(payload.layer_indices),
        targetSubmodules: JSON.stringify(payload.target_submodules),
      });
      setReceipt(result.output_dir);
      await onApplied();
    } catch (err) {
      setError(formatInspectorError(err, t));
    } finally {
      setApplying(false);
      onBakeBusy?.(false);
    }
  }

  return <fieldset className="eval-tui-section wvi-surgery" disabled={busy || applying}
    onChange={() => { setError(""); setReceipt(""); }}>
    <legend className="eval-tui-legend">ViewTuning · <span>{vi ? "Chỉnh sửa trọng số" : "Weight Surgery Workbench"}</span></legend>
    <div className="wvi-options">
      <strong className="wvi-step">{t("viewTuning.goal")}</strong>
      <code>{checkpoint.checkpoint_dir}</code>
    </div>
    <div className="wvi-goals">
      {(["behavior", "quant", "sae"] as const).map(id =>
        <button key={id} type="button" aria-pressed={goal === id} onClick={() => choose(id)}>
          {t(`viewTuning.${id}`)}
        </button>)}
    </div>
    <strong className="wvi-step">{t("viewTuning.tune")}</strong>
    <div className="wvi-goals ft-surface-box">
      {!sae && !scale && <label className="studio-field">{vi ? "Mã véc-tơ" : "Vector ID"}
        <input list="viewtuning-vectors" value={vector} onChange={e => setVector(e.target.value)} />
        <datalist id="viewtuning-vectors">
          {vectors.map(v => <option key={v.vector_id} value={v.vector_id}>{v.trait} · {v.base_model}</option>)}
        </datalist>
      </label>}
      <label className="studio-field">
        <span>{scale ? "Layer scale" : "Alpha"} · {alpha.toFixed(2)}</span>
        <input type="range" aria-label={scale ? "Layer scale" : "Alpha"} min="0.20" max="2.00" step="0.05"
          value={alpha} onChange={e => setAlpha(Number(e.target.value))} />
      </label>
      <label className="studio-field">{vi ? "Tên đầu ra" : "Output Name"}
        <input value={output} placeholder={vi ? "Tự động" : "Automatic"} onChange={e => setOutput(e.target.value)} />
      </label>
    </div>
    <div className="wvi-options" aria-live="polite">
      <label className="wvi-pill"><input type="checkbox" disabled={scale} checked={norm}
        onChange={e => { setGoal(null); setNorm(e.target.checked); }} />
        {vi ? "Giữ chuẩn từng hàng" : "Preserve Row Norm"}</label>
      <span className="wvi-pill">{vi ? "Dự kiến lượng tử hóa" : "Quant-Safe Plan"} · {rules.length}
        {vi ? " mô-đun" : " modules"} · {alpha > 1 ? (vi ? "Cường độ cao" : "High strength") : alpha.toFixed(2)}</span>
    </div>
    {goal === "quant" && <span>{vi ? "Xem quy tắc Q8_0 và MLX 6 bit bên dưới. Chạy chỉnh sửa không tự lượng tử hóa." :
      "Preview Q8_0 and MLX 6-bit rules below. Applying surgery does not quantize the model."}</span>}
    <details ref={expert}>
      <summary>{t("viewTuning.advanced")}</summary>
      <div className="ft-layout ft-surface-box">
        <label><input type="checkbox" disabled={sae || guarded || norm} checked={scale}
          onChange={e => { setGoal(null); setScale(e.target.checked); }} />
          {vi ? "Nhân trọng số lớp" : "Scale layer weights"} (layer_scale)</label>
        <div className="wvi-options">
          <label>{vi ? "Lớp" : "Layer"} <select value={layer} onChange={e => setLayer(Number(e.target.value))}>
            {checkpoint.layer_indices.map(n => <option key={n}>{n}</option>)}
          </select></label>
          {modules.map(m => <label key={m}>
            <input type="checkbox" checked={targets.includes(m)} disabled={guarded && !/(^|\.)o_proj$/.test(m)}
              onChange={e => setSelected(e.target.checked ? [...selected, m] : selected.filter(x => x !== m))} />
            {m}</label>)}
        </div>
        <div className="wvi-options">
          <label className="studio-field">{vi ? "Đầu truy xuất được bảo vệ" : "Protected Retrieval Heads"} (CSV · o_proj)
            <input disabled={sae || scale} placeholder="0, 3" value={heads} onChange={e => setHeads(e.target.value)} />
          </label>
          {guarded && <label className="studio-field">{vi ? "Tổng số đầu" : "Total heads"}
            <input type="number" min="1" value={count} onChange={e => setCount(e.target.value)} />
          </label>}
        </div>
        <label><input type="checkbox" disabled={guarded || scale} checked={sae} onChange={e => { setGoal(null); setSae(e.target.checked); }} />
          {vi ? "Không gian con đa véc-tơ SAE" : "SAE Multi-Vector Subspace Mode"}</label>
        {sae ? <label className="studio-field">{vi ? "Ít nhất hai véc-tơ cùng chiều" : "Two or more equal-length vectors"} (JSON)
          <textarea value={raw} onChange={e => setRaw(e.target.value)} placeholder="[[1,0],[0,1]]" />
        </label> : null}
        {invalidHeads ? <span role="alert">{vi ? "Chỉ số từ 0, cần để lại ít nhất một đầu để sửa." :
          "Use zero-based indices and leave at least one head editable."}</span> :
          !targets.length || layer == null ? <span>{vi ? "Chọn lớp và mô-đun phù hợp." : "Select a layer and a compatible module."}</span> :
          valid ?
            <textarea readOnly aria-label="StudioService.weights_stream_bake JSON" value={JSON.stringify(payload, null, 2)} rows={6} /> :
            sae && raw && <span role="alert">{vi ? "Véc-tơ không hợp lệ" : "Invalid vectors"}</span>}
        <label className="studio-field">{vi ? "Xem trước hợp nhất phổ LoRA" : "LoRA Spectral Merge preview"}
          <select>{["Iso-C (ICML 2025)", "TSV-M (CVPR 2025)", "TIES", "DARE"].map(m => <option key={m}>{m}</option>)}</select>
        </label>
        <strong>{vi ? "Giữ độ chính xác khi lượng tử hóa" : "Quant Preservation"} · GGUF --tensor-type-file · MLX mixed_4_6</strong>
        <span>{vi ? "Tên dự kiến theo cấu trúc model.layers. Kiểm tra lại sau khi chỉnh sửa." :
          "Assumes model.layers names. Verify against the surgery receipt."}</span>
        {layer != null && rules.length > 0 && <pre>{rules.join("\n")}</pre>}
      </div>
    </details>
    <strong className="wvi-step">{t("viewTuning.guard")}</strong>
    <span>{vi ? "Lớp" : "Layer"} {layer} · {targets.join(", ")} · {payload.mode}</span>
    {!valid && <span>{vi ? "Chọn lớp, mô-đun và nhập mã véc-tơ hoặc chọn layer_scale." :
        "Select a layer and modules, then enter a vector ID or choose layer_scale."}</span>}
    <div className="d5-actions">
      <button className="primary-action" type="button" disabled={!valid || applying || busy}
        onClick={() => void apply()}>{t("viewTuning.apply")}</button>
    </div>
    {applying && <span role="status">{vi ? "Đang áp dụng…" : "Applying…"}</span>}
    {receipt && <span role="status">{vi ? "Đã lưu" : "Saved"} · {receipt}</span>}
    {error && <span role="alert">{error}</span>}
  </fieldset>;
}

type WeightInspectorProps = {
  vectors?: StudioVector[];
  onBakeBusy?: (busy: boolean) => void;
  runs: StudioRun[];
  selectedAdapterRunId: string;
  droppedWeightPath?: string | null;
  onOverviewChanged: () => Promise<void> | void;
  onAdapterEdited?: (newRunId: string) => void;
  busy?: boolean;
};

export const WeightInspectorSection = memo(function WeightInspectorSection({
  vectors = [],
  onBakeBusy,
  runs,
  selectedAdapterRunId,
  droppedWeightPath = null,
  onOverviewChanged,
  onAdapterEdited,
  busy = false,
}: WeightInspectorProps) {
  const { t } = useI18n();
  const selectableRuns = useMemo(
    () => runs.filter((run) => Boolean(run.artifacts.adapter_zip_path)),
    [runs],
  );

  const [inspectRunId, setInspectRunId] = useState(selectedAdapterRunId);
  const lastPropRunIdRef = useRef(selectedAdapterRunId);
  const [customPath, setCustomPath] = useState("");
  useEffect(() => {
    if (droppedWeightPath) {
      setCustomPath(droppedWeightPath);
    }
  }, [droppedWeightPath]);
  const [inspection, setInspection] = useState<StudioWeightsInspectResult | null>(null);
  const [inspectionVersion, setInspectionVersion] = useState(0);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [lastEditDelta, setLastEditDelta] = useState<{
    beforeNorm: number;
    afterNorm: number;
    modifiedTensors: number;
    zeroedTensors: number;
  } | null>(null);
  const [selectedCell, setSelectedCell] = useState<{ layerKey: string; submodule: string } | null>(null);

  const [selectedLayers, setSelectedLayers] = useState<string[]>([]);
  const [layerScales, setLayerScales] = useState<Record<string, number>>({});
  const [activeLayerScale, setActiveLayerScale] = useState(1.0);
  const [globalScale, setGlobalScale] = useState("1.0");
  const [zeroModules, setZeroModules] = useState<string[]>([]);
  const [outputName, setOutputName] = useState("");
  const [showFullMatrix, setShowFullMatrix] = useState(false);
  const [activePreset, setActivePreset] = useState<BehaviorPresetId | null>(null);
  const sourceKey = JSON.stringify([inspectRunId || selectableRuns[0]?.run_id || "", customPath]);
  const sourceKeyRef = useRef(sourceKey);
  sourceKeyRef.current = sourceKey;
  const [inspectedSourceKey, setInspectedSourceKey] = useState<string | null>(null);
  useEffect(() => {
    if (inspectedSourceKey === sourceKey) return;
    setInspection(null);
    setInspectedSourceKey(null);
    setSelectedCell(null);
    setOutputName("");
    setLastEditDelta(null);
    setStatusMsg(null);
    setErrorMsg(null);
    handleResetEdits();
  }, [sourceKey]);

  useEffect(() => {
    const propChanged = selectedAdapterRunId !== lastPropRunIdRef.current;
    lastPropRunIdRef.current = selectedAdapterRunId;
    if (
      propChanged &&
      selectedAdapterRunId &&
      selectableRuns.some((r) => r.run_id === selectedAdapterRunId)
    ) {
      setInspectRunId(selectedAdapterRunId);
    } else if (!inspectRunId || !selectableRuns.some((r) => r.run_id === inspectRunId)) {
      const fallback =
        selectedAdapterRunId && selectableRuns.some((r) => r.run_id === selectedAdapterRunId)
          ? selectedAdapterRunId
          : (selectableRuns[0]?.run_id ?? "");
      setInspectRunId(fallback);
    }
  }, [selectedAdapterRunId, selectableRuns, inspectRunId]);

  const fileInspection = useMemo<WeightInspectionResult | null>(
    () => (inspection && !isCheckpointDirectoryInspection(inspection) ? inspection : null),
    [inspection],
  );
  const checkpointInspection =
    inspection && isCheckpointDirectoryInspection(inspection) ? inspection : null;
  const regionAnalysis = useMemo(() => fileInspection ? analyzeWeightRegions(fileInspection) : null, [fileInspection]);

  const allLayerKeys = useMemo(
    () => (fileInspection ? fileInspection.layers.map((l) => l.layer_key) : []),
    [fileInspection],
  );

  const maxEffectiveNorm = useMemo(() => {
    if (!fileInspection) return 1;
    let peak = 1e-9;
    for (const layer of fileInspection.layers) {
      for (const sub of fileInspection.submodules) {
        const stats = layer.submodules[sub];
        if (stats && stats.effective_norm > peak) peak = stats.effective_norm;
      }
    }
    return peak;
  }, [fileInspection]);

  const cellTensors = useMemo<WeightTensorSummary[]>(() => {
    if (!fileInspection || !selectedCell) return [];
    return fileInspection.tensors.filter(
      (tensor) =>
        tensor.layer_key === selectedCell.layerKey && tensor.submodule === selectedCell.submodule,
    );
  }, [fileInspection, selectedCell]);

  function findFirstPopulatedCell(res: WeightInspectionResult): { layerKey: string; submodule: string } | null {
    for (const layer of res.layers) {
      for (const sub of res.submodules) {
        if (layer.submodules[sub]) return { layerKey: layer.layer_key, submodule: sub };
      }
    }
    return null;
  }

  async function handleInspect() {
    const trimmedPath = customPath.trim();
    const targetRunId = inspectRunId || selectableRuns[0]?.run_id || "";
    if ((!trimmedPath && !targetRunId) || loading || saving || busy) return;
    setLoading(true);
    setErrorMsg(null);
    setStatusMsg(null);
    setLastEditDelta(null);
    try {
      const res = await desktopIpc.studioWeightsInspect(
        trimmedPath ? { path: trimmedPath } : { runId: targetRunId },
      );
      if (sourceKeyRef.current !== sourceKey) return;
      setInspectionVersion(version => version + 1);
      setInspection(res);
      setInspectedSourceKey(sourceKey);
      setSelectedCell(isCheckpointDirectoryInspection(res) ? null : findFirstPopulatedCell(res));
      setSelectedLayers([]);
      setLayerScales({});
      setActiveLayerScale(1.0);
      setGlobalScale("1.0");
      setZeroModules([]);
      setOutputName(`${res.run_id ?? "adapter"}-edited`);
    } catch (err) {
      setErrorMsg(formatInspectorError(err, t));
    } finally {
      setLoading(false);
    }
  }

  function handleSelectedLayersChange(next: string[]) {
    setSelectedLayers(next);
    if (!next.length) return;
    const scales = next.map((k) => layerScales[k] ?? 1.0);
    setActiveLayerScale(scales[0]);
  }

  function handleResetEdits() {
    setLayerScales({});
    setActiveLayerScale(1.0);
    setGlobalScale("1.0");
    setZeroModules([]);
    setSelectedLayers([]);
    setActivePreset(null);
  }

  function applyBehaviorPreset(preset: BehaviorPresetId) {
    if (!fileInspection) return;
    const keys = fileInspection.layers.map((l) => l.layer_key);
    const res = buildBehaviorPresetScales(keys, preset);
    setLayerScales(res.scales);
    setSelectedLayers(res.focusLayers);
    setActiveLayerScale(res.activeScale);
    setGlobalScale("1.0");
    setActivePreset(preset);
    const labelKey =
      preset === "boost_style"
        ? "weights.presetBoostStyle"
        : preset === "reduce_overfit"
          ? "weights.presetReduceOverfit"
          : "weights.presetPreserveGrammar";
    setStatusMsg(t("weights.presetApplied", { name: t(labelKey) }));
  }

  function applyScaleToSelectedLayers(nextScale: number, targetLayers = selectedLayers) {
    setActivePreset(null);
    setActiveLayerScale(nextScale);
    if (!targetLayers.length) return;
    setLayerScales((prev) => {
      const next = { ...prev };
      for (const layerKey of targetLayers) {
        if (Math.abs(nextScale - 1.0) < 1e-6) {
          delete next[layerKey];
        } else {
          next[layerKey] = Number(nextScale.toFixed(2));
        }
      }
      return next;
    });
  }

  function toggleZeroModule(sub: string) {
    setZeroModules((prev) => (prev.includes(sub) ? prev.filter((item) => item !== sub) : [...prev, sub]));
  }

  async function handleSaveEdit() {
    if (inspectedSourceKey !== sourceKey || !fileInspection || !outputName.trim() || loading || saving || busy) return;
    const trimmedGlobal = globalScale.trim();
    const parsedGlobal = Number(trimmedGlobal);
    if (!trimmedGlobal || !Number.isFinite(parsedGlobal) || parsedGlobal < -3 || parsedGlobal > 3) {
      setErrorMsg(t("weights.invalidGlobalScale"));
      return;
    }
    const targetPayload = fileInspection.run_id
      ? { runId: fileInspection.run_id }
      : fileInspection.source_path
        ? { path: fileInspection.source_path }
        : null;
    if (!targetPayload) return;
    const beforeNorm = computeTotalEffectiveNorm(fileInspection);
    setSaving(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      const res = await desktopIpc.studioWeightsEdit({
        ...targetPayload,
        outputName: outputName.trim(),
        globalScale: trimmedGlobal,
        ...(Object.keys(layerScales).length > 0 ? { layerScales: JSON.stringify(layerScales) } : {}),
        ...(zeroModules.length > 0 ? { zeroModules: JSON.stringify(zeroModules) } : {}),
      });
      await onOverviewChanged();
      if (sourceKeyRef.current !== sourceKey) return;
      const afterNorm = computeTotalEffectiveNorm(res.inspection);
      setInspectionVersion(version => version + 1);
      setInspection(res.inspection);
      setSelectedCell(findFirstPopulatedCell(res.inspection));
      setLayerScales({});
      setActiveLayerScale(1.0);
      setGlobalScale("1.0");
      setZeroModules([]);
      setSelectedLayers([]);
      setOutputName(`${res.run.run_id}-edited`);
      setLastEditDelta({
        beforeNorm,
        afterNorm,
        modifiedTensors: res.edit_summary.modified_tensors,
        zeroedTensors: res.edit_summary.zeroed_tensors,
      });
      setStatusMsg(
        t("weights.editSaved", {
          count: res.edit_summary.modified_tensors,
          path: res.edit_summary.output_path,
        }),
      );
      pushToast({ kind: "success", title: t("toast.weightsSaved"), detail: res.edit_summary.output_path });
      appendOutput({
        level: "success",
        source: "weights",
        message: `${res.edit_summary.modified_tensors} tensors -> ${res.edit_summary.output_path}`,
      });
      if (res.run.artifacts.adapter_zip_path) {
        setCustomPath("");
        setInspectRunId(res.run.run_id);
        setInspectedSourceKey(JSON.stringify([res.run.run_id, ""]));
        onAdapterEdited?.(res.run.run_id);
      } else {
        setCustomPath(res.edit_summary.output_path);
        setInspectedSourceKey(JSON.stringify([inspectRunId, res.edit_summary.output_path]));
      }
    } catch (err) {
      setErrorMsg(formatInspectorError(err, t));
    } finally {
      setSaving(false);
    }
  }

  const canInspect = Boolean(customPath.trim() || inspectRunId || selectableRuns[0]?.run_id);
  const loraR = fileInspection?.adapter_config?.r;
  const loraAlpha = fileInspection?.adapter_config?.lora_alpha;
  const activeScaleEntries = Object.entries(layerScales);
  const selectedRangeSummary = formatLayerRanges(selectedLayers, allLayerKeys);

  return (
    <section className="eval-tui-section" aria-labelledby="weights-inspector-title">
      <div className="d5-toolbar">
        <div className="d5-inline-head">
          <h2 className="eval-tui-legend" id="weights-inspector-title">{t("weights.title")}</h2>
          <InfoPopover label={t("studio.infoPopoverLabel")} text={t("weights.subtitle")} />
        </div>
        <button
          type="button"
          className="primary-action"
          disabled={busy || loading || saving || !canInspect}
          onClick={() => void handleInspect()}
        >
          {loading ? t("weights.inspecting") : t("weights.inspectAction")}
        </button>
      </div>

      {errorMsg && <div className="action-error" role="alert">{errorMsg}</div>}
      {statusMsg && <div className="wvi-success" role="status">{statusMsg}</div>}
      {lastEditDelta && (
        <div className="wvi-delta-banner">
          {t("weights.beforeAfterDelta", {
            before: lastEditDelta.beforeNorm.toFixed(4),
            after: lastEditDelta.afterNorm.toFixed(4),
            modified: lastEditDelta.modifiedTensors,
            zeroed: lastEditDelta.zeroedTensors,
          })}
        </div>
      )}

      <div className="studio-form-grid">
        <label className="studio-field">
          <span>{t("weights.sourceRunLabel")}</span>
          <select
            value={inspectRunId}
            onChange={(e) => setInspectRunId(e.currentTarget.value)}
            disabled={busy || loading || saving}
          >
            {selectableRuns.length === 0 ? (
              <option value="">{t("weights.noAdaptersOption")}</option>
            ) : (
              selectableRuns.map((run) => (
                <option key={run.run_id} value={run.run_id}>
                  {run.run_id} · {run.base_model}
                </option>
              ))
            )}
          </select>
        </label>
        <label className="studio-field">
          <span>{t("weights.customPathLabel")}</span>
          <input
            type="text"
            value={customPath}
            placeholder={t("weights.customPathPlaceholder")}
            onChange={(e) => setCustomPath(e.currentTarget.value)}
            disabled={busy || loading || saving}
          />
        </label>
      </div>

      {inspection && inspectedSourceKey === sourceKey && (
        <SuperWeightGuard key={`guard-${inspectionVersion}`} inspection={inspection} />
      )}
      {checkpointInspection && inspectedSourceKey === sourceKey && (
        <SurgeryWorkbench key={inspectionVersion} checkpoint={checkpointInspection} vectors={vectors}
          busy={busy || loading || saving} onApplied={onOverviewChanged}
          onBakeBusy={value => { setSaving(value); onBakeBusy?.(value); }} />
      )}
      {checkpointInspection && (
        <div className="studio-stack" data-testid="checkpoint-directory-summary">
          <div className="wvi-kpi-row">
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiArchitecture")}</span>
              <strong>{checkpointInspection.base_model ?? "HF Checkpoint"}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiShards")}</span>
              <strong>{checkpointInspection.shard_count}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiTensors")}</span>
              <strong>{checkpointInspection.total_tensors}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiParams")}</span>
              <strong>{formatCompactCount(checkpointInspection.total_params)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiSize")}</span>
              <strong>{formatBytes(checkpointInspection.total_bytes)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiPeakRam")}</span>
              <strong>{formatBytes(checkpointInspection.estimated_peak_ram_bytes)}</strong>
            </div>
          </div>

          <div className="wvi-notice">{t("weights.checkpointDirNotice")}</div>

          <p className="d5-subcopy">
            {t("weights.checkpointMetaSummary", {
              layers:
                checkpointInspection.layer_indices.length > 0
                  ? `${checkpointInspection.layer_count} (L${checkpointInspection.layer_indices[0]}–L${checkpointInspection.layer_indices[checkpointInspection.layer_indices.length - 1]})`
                  : String(checkpointInspection.layer_count),
              dtypes:
                Object.entries(checkpointInspection.dtype_counts)
                  .map(([dt, count]) => `${dt}:${count}`)
                  .join(", ") || "-",
              hidden:
                checkpointInspection.hidden_sizes.length > 0
                  ? checkpointInspection.hidden_sizes.join(", ")
                  : "-",
            })}
          </p>

          {checkpointInspection.targetable_submodules.length > 0 && (
            <div className="wvi-submodules-block">
              <span className="wvi-visual-label">{t("weights.checkpointSubmodulesLabel")}</span>
              <div className="eval-neuron-chips">
                {checkpointInspection.targetable_submodules.map((sub) => (
                  <span key={`ckpt-sub-${sub}`} className="d5-badge">
                    {sub}
                  </span>
                ))}
              </div>
            </div>
          )}

          {checkpointInspection.shards.length > 0 && (
            <div className="wvi-submodules-block">
              <span className="wvi-visual-label">{t("weights.checkpointShardsLabel")}</span>
              <div className="wvi-stats-line">
                {checkpointInspection.shards.map((shard) => (
                  <span key={`ckpt-shard-${shard.name}`} className="d5-badge">
                    {`${shard.name} · ${formatBytes(shard.bytes)} · ${shard.tensor_count}t`}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {fileInspection && (
        <div className="studio-stack">
          <div className="wvi-kpi-row">
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiArchitecture")}</span>
              <strong>{fileInspection.architecture_summary}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiTensors")}</span>
              <strong>{fileInspection.total_tensors}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiParams")}</span>
              <strong>{formatCompactCount(fileInspection.total_params)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("weights.kpiSize")}</span>
              <strong>{formatBytes(fileInspection.file_bytes)}</strong>
            </div>
            {(loraR !== undefined || loraAlpha !== undefined) && (
              <div className="wvi-kpi-card">
                <span>{t("weights.kpiLora")}</span>
                <strong>{`r=${String(loraR ?? "?")} · α=${String(loraAlpha ?? "?")}`}</strong>
              </div>
            )}
          </div>

          {fileInspection.layers.length > 0 && regionAnalysis && (() => {
            const analysis = regionAnalysis;
            const moduleLabel =
              analysis.dominantModule === "attention"
                ? t("weights.moduleAttention")
                : analysis.dominantModule === "mlp"
                  ? t("weights.moduleMlp")
                  : t("weights.moduleBalanced");
            const modulePct =
              analysis.dominantModule === "attention"
                ? analysis.attnPct
                : analysis.dominantModule === "mlp"
                  ? analysis.mlpPct
                  : Math.max(analysis.attnPct, analysis.mlpPct);
            const diagnosisText =
              analysis.dominantZone === "style"
                ? t("weights.diagnosisStyle", {
                    styleRange: analysis.styleRange,
                    stylePct: analysis.stylePct,
                    moduleLabel,
                    modulePct,
                  })
                : analysis.dominantZone === "syntax"
                  ? t("weights.diagnosisSyntax", {
                      syntaxRange: analysis.syntaxRange,
                      syntaxPct: analysis.syntaxPct,
                      moduleLabel,
                      modulePct,
                    })
                  : analysis.dominantZone === "reasoning"
                    ? t("weights.diagnosisReasoning", {
                        reasoningRange: analysis.reasoningRange,
                        reasoningPct: analysis.reasoningPct,
                        moduleLabel,
                        modulePct,
                      })
                    : t("weights.diagnosisBalanced", {
                        syntaxPct: analysis.syntaxPct,
                        reasoningPct: analysis.reasoningPct,
                        stylePct: analysis.stylePct,
                        moduleLabel,
                        modulePct,
                      });
            return (
              <div className="wvi-summary-card" data-testid="wvi-nl-summary">
                <div className="d5-toolbar">
                  <h3>{t("weights.nlSummaryTitle")}</h3>
                  <span className="d5-badge">
                    {t("weights.moduleRatio", { attn: analysis.attnPct, mlp: analysis.mlpPct })}
                  </span>
                </div>
                <p className="wvi-nl-diagnosis">{diagnosisText}</p>
                <div className="wvi-zone-pills">
                  <span className="d5-badge">
                    {`${t("weights.zoneSyntax", { range: analysis.syntaxRange })} · ${analysis.syntaxPct}%`}
                  </span>
                  <span className="d5-badge">
                    {`${t("weights.zoneReasoning", { range: analysis.reasoningRange })} · ${analysis.reasoningPct}%`}
                  </span>
                  <span className="d5-badge">
                    {`${t("weights.zoneStyle", { range: analysis.styleRange })} · ${analysis.stylePct}%`}
                  </span>
                </div>
                <div className="wvi-preset-row">
                  {(
                    [
                      { id: "boost_style" as const, key: "weights.presetBoostStyle" as const },
                      { id: "reduce_overfit" as const, key: "weights.presetReduceOverfit" as const },
                      { id: "preserve_grammar" as const, key: "weights.presetPreserveGrammar" as const },
                    ]
                  ).map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      className={activePreset === item.id ? "primary-action" : "secondary-action"}
                      disabled={busy || loading || saving}
                      onClick={() => applyBehaviorPreset(item.id)}
                    >
                      {t(item.key)}
                    </button>
                  ))}
                  <button
                    type="button"
                    className="bottom-panel-btn"
                    disabled={busy || loading || saving}
                    onClick={handleResetEdits}
                  >
                    {t("weights.presetReset")}
                  </button>
                </div>
              </div>
            );
          })()}

          {fileInspection.layers.length > 0 && fileInspection.submodules.length > 0 && (
            <div className="wvi-heatmap-block">
              <div className="d5-toolbar">
                <div className="d5-inline-head">
                  <h3>{t("weights.heatmapTitle")}</h3>
                  <InfoPopover label={t("studio.infoPopoverLabel")} text={t("weights.heatmapHint")} />
                </div>
                <button
                  type="button"
                  className="secondary-action"
                  data-testid="wvi-toggle-matrix"
                  aria-expanded={showFullMatrix}
                  onClick={() => setShowFullMatrix((prev) => !prev)}
                >
                  {showFullMatrix
                    ? t("weights.hideMatrix")
                    : t("weights.showMatrix", {
                        layers: fileInspection.layers.length,
                        subs: fileInspection.submodules.length,
                      })}
                </button>
              </div>
              {showFullMatrix && (
                <WeightMatrix
                  inspection={fileInspection}
                  maxEffectiveNorm={maxEffectiveNorm}
                  globalScale={globalScale}
                  layerScales={layerScales}
                  zeroModules={zeroModules}
                  selectedCell={selectedCell}
                  onSelect={setSelectedCell}
                />
              )}
            </div>
          )}

          {selectedCell && cellTensors.length > 0 && (
            <div className="wvi-drawer" aria-label={t("weights.drawerTitle")}>
              <div className="d5-toolbar">
                <h3>
                  {t("weights.drawerTitle")}: <code>{selectedCell.layerKey}</code> · <code>{selectedCell.submodule}</code>
                </h3>
                <span className="d5-badge">{`${cellTensors.length}`}</span>
              </div>
              <div className="wvi-tensor-grid">
                {cellTensors.map((tensor) => (
                  <article key={tensor.name} className="wvi-tensor-card">
                    <div className="wvi-tensor-head">
                      <code className="wvi-tensor-name">{tensor.name}</code>
                      <span className="d5-badge">{`${tensor.dtype} · [${tensor.shape.join("×")}]`}</span>
                    </div>
                    <div className="wvi-stats-line">
                      <span>{`side=${tensor.lora_side}`}</span>
                      <span>{`L2=${tensor.l2_norm.toFixed(4)}`}</span>
                      <span>{`RMS=${tensor.rms.toFixed(4)}`}</span>
                      <span>{`mean=${tensor.mean.toFixed(4)}`}</span>
                      <span>{`std=${tensor.std.toFixed(4)}`}</span>
                      <span>{`zero=${(tensor.zero_fraction * 100).toFixed(1)}%`}</span>
                    </div>
                    <div className="wvi-tensor-visuals">
                      {tensor.tile.length > 0 && (
                        <div>
                          <div className="wvi-visual-label">{t("weights.tileLabel")}</div>
                          <WeightTileSvg tile={tensor.tile} label={`${tensor.name} tile`} />
                        </div>
                      )}
                      {tensor.histogram.length > 0 && (
                        <div className="wvi-visual-grow">
                          <div className="wvi-visual-label">{t("weights.histogramLabel")}</div>
                          <HistogramSvg bins={tensor.histogram} label={`${tensor.name} histogram`} />
                        </div>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </div>
          )}

          <div className="wvi-editor">
            <div className="d5-toolbar">
              <h3>{t("weights.editorTitle")}</h3>
              {selectedRangeSummary && (
                <span className="d5-badge">
                  {t("weights.selectedRanges", { ranges: selectedRangeSummary })}
                </span>
              )}
            </div>

            <LayerPicker
              all={allLayerKeys}
              value={selectedLayers}
              onChange={handleSelectedLayersChange}
              layerScales={layerScales}
              disabled={busy || loading || saving}
            />

            <div className="studio-form-grid">
              <div className="studio-field">
                <span>
                  {t("weights.layerScaleSlider", { scale: activeLayerScale.toFixed(2) })}
                </span>
                <input
                  type="range"
                  min="-3.0"
                  max="3.0"
                  step="0.05"
                  value={activeLayerScale}
                  disabled={busy || loading || saving || selectedLayers.length === 0}
                  onChange={(e) => applyScaleToSelectedLayers(Number(e.currentTarget.value))}
                />
                <div className="wvi-preset-row">
                  {[
                    { label: t("weights.presetAblate"), val: 0 },
                    { label: "0.5×", val: 0.5 },
                    { label: "1.0×", val: 1.0 },
                    { label: "1.5×", val: 1.5 },
                  ].map((preset) => (
                    <button
                      key={preset.label}
                      type="button"
                      className="secondary-action"
                      disabled={busy || loading || saving || selectedLayers.length === 0}
                      onClick={() => applyScaleToSelectedLayers(preset.val)}
                    >
                      {preset.label}
                    </button>
                  ))}
                </div>
              </div>

              <label className="studio-field">
                <span>{t("weights.globalScaleSlider", { scale: globalScale })}</span>
                <input
                  type="range"
                  min="-3.0"
                  max="3.0"
                  step="0.05"
                  value={globalScale}
                  disabled={busy || loading || saving}
                  onChange={(e) => setGlobalScale(e.currentTarget.value)}
                />
              </label>

              <label className="studio-field">
                <span>{t("weights.outputNameLabel")}</span>
                <input
                  type="text"
                  value={outputName}
                  placeholder={t("weights.outputNamePlaceholder")}
                  disabled={busy || loading || saving}
                  onChange={(e) => setOutputName(e.currentTarget.value)}
                />
              </label>
            </div>

            {activeScaleEntries.length > 0 && (
              <div className="wvi-overrides-row">
                <span className="wvi-visual-label">{t("weights.activeOverrides")}</span>
                <div className="eval-neuron-chips">
                  {activeScaleEntries.map(([key, sc]) => (
                    <button
                      key={key}
                      type="button"
                      className="d5-badge wvi-chip-btn"
                      disabled={busy || loading || saving}
                      onClick={() =>
                        setLayerScales((prev) => {
                          const next = { ...prev };
                          delete next[key];
                          return next;
                        })
                      }
                    >
                      {`${key}: ${sc.toFixed(2)}× ×`}
                    </button>
                  ))}
                  <button
                    type="button"
                    className="secondary-action"
                    disabled={busy || loading || saving}
                    onClick={() => setLayerScales({})}
                  >
                    {t("weights.clearOverrides")}
                  </button>
                </div>
              </div>
            )}

            {fileInspection.submodules.length > 0 && (
              <div className="wvi-submodules-block">
                <span className="wvi-visual-label">{t("weights.zeroModulesLabel")}</span>
                <div className="wvi-submodule-checks">
                  {fileInspection.submodules.map((sub) => (
                    <label key={sub} className="studio-checkbox">
                      <input
                        type="checkbox"
                        checked={zeroModules.includes(sub)}
                        disabled={busy || loading || saving}
                        onChange={() => toggleZeroModule(sub)}
                      />
                      <span>{sub}</span>
                    </label>
                  ))}
                </div>
              </div>
            )}

            <div className="d5-actions">
              {(activeScaleEntries.length > 0 || zeroModules.length > 0 || Math.abs(Number(globalScale) - 1) > 1e-6) && (
                <button
                  type="button"
                  className="secondary-action"
                  disabled={busy || loading || saving}
                  onClick={handleResetEdits}
                >
                  {t("weights.resetEdits")}
                </button>
              )}
              <button
                type="button"
                className="primary-action"
                disabled={busy || loading || saving || inspectedSourceKey !== sourceKey || !outputName.trim()}
                onClick={() => void handleSaveEdit()}
              >
                {saving ? t("weights.saving") : t("weights.saveEditAction")}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
});

type VectorInspectorProps = {
  selectedVectorId: string;
  onOverviewChanged: () => Promise<void> | void;
  onVectorCreated: (vectorId: string) => void;
  busy?: boolean;
};

export const VectorInspectorSection = memo(function VectorInspectorSection({
  selectedVectorId,
  onOverviewChanged,
  onVectorCreated,
  busy = false,
}: VectorInspectorProps) {
  const { t } = useI18n();
  const [inspection, setInspection] = useState<VectorInspectionResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [lastEditDelta, setLastEditDelta] = useState<{
    beforeNorm: number;
    afterNorm: number;
    topLabel: string;
  } | null>(null);
  const lastSavedVectorIdRef = useRef<string | null>(null);
  const selectedVectorIdRef = useRef(selectedVectorId);
  selectedVectorIdRef.current = selectedVectorId;
  const tRef = useRef(t);
  tRef.current = t;

  const [mutedNeurons, setMutedNeurons] = useState<number[]>([]);
  const [newTraitName, setNewTraitName] = useState("");
  const [scale, setScale] = useState("1.0");
  const [clampAbs, setClampAbs] = useState("");
  const [keepTopK, setKeepTopK] = useState("");
  const [normalize, setNormalize] = useState(false);

  useEffect(() => {
    if (!selectedVectorId) {
      setInspection(null);
      setErrorMsg(null);
      setStatusMsg(null);
      setLastEditDelta(null);
      return;
    }
    if (lastSavedVectorIdRef.current === selectedVectorId && inspection?.vector_id === selectedVectorId) {
      lastSavedVectorIdRef.current = null;
      return;
    }
    lastSavedVectorIdRef.current = null;
    let cancelled = false;
    setInspection(null);
    setMutedNeurons([]);
    setNewTraitName("");
    setScale("1.0");
    setClampAbs("");
    setKeepTopK("");
    setNormalize(false);
    setLoading(true);
    setErrorMsg(null);
    setStatusMsg(null);
    setLastEditDelta(null);
    void desktopIpc
      .studioVectorInspect(selectedVectorId)
      .then((res) => {
        if (cancelled) return;
        if (!res || res.vector_id !== selectedVectorId || !Array.isArray(res.top_neurons)) {
          setInspection(null);
          return;
        }
        setInspection(res);
        setMutedNeurons([]);
        setNewTraitName(`${res.trait}_edited`);
        setScale("1.0");
        setClampAbs("");
        setKeepTopK("");
        setNormalize(false);
      })
      .catch((err) => {
        if (!cancelled) setErrorMsg(formatInspectorError(err, tRef.current));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedVectorId]);

  function toggleMuteNeuron(neuronIndex: number) {
    setMutedNeurons((prev) =>
      prev.includes(neuronIndex)
        ? prev.filter((item) => item !== neuronIndex)
        : [...prev, neuronIndex],
    );
  }

  async function handleSaveVector() {
    if (!inspection || inspection.vector_id !== selectedVectorId || !inspection.has_dense_vector || saving || loading || busy) return;
    const parsedScale = Number(scale);
    if (!Number.isFinite(parsedScale) || Math.abs(parsedScale) < 1e-9) {
      setErrorMsg(t("vector.invalidScaleZero"));
      return;
    }
    const trimmedTopK = keepTopK.trim();
    if (trimmedTopK) {
      const k = Number(trimmedTopK);
      if (!Number.isInteger(k) || k < 1) {
        setErrorMsg(t("vector.invalidKeepTopK"));
        return;
      }
    }
    const trimmedClamp = clampAbs.trim();
    if (trimmedClamp) {
      const c = Number(trimmedClamp);
      if (!Number.isFinite(c) || c <= 0) {
        setErrorMsg(t("vector.invalidClampAbs"));
        return;
      }
    }
    const beforeNorm = inspection.l2_norm;
    setSaving(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      const res = await desktopIpc.studioVectorEdit({
        vectorId: selectedVectorId,
        ...(newTraitName.trim() ? { newTraitName: newTraitName.trim() } : {}),
        scale,
        ...(trimmedClamp ? { clampAbs: trimmedClamp } : {}),
        ...(mutedNeurons.length > 0 ? { zeroNeuronIndices: JSON.stringify(mutedNeurons) } : {}),
        ...(trimmedTopK ? { keepTopK: trimmedTopK } : {}),
        normalize,
      });
      if (selectedVectorIdRef.current !== selectedVectorId) return;
      const top = res.inspection.top_neurons?.[0];
      const topLabel = top
        ? `#${top.neuron_index} (${top.weight >= 0 ? "+" : ""}${top.weight.toFixed(4)})`
        : "—";
      lastSavedVectorIdRef.current = res.vector.vector_id;
      setInspection(res.inspection);
      setMutedNeurons([]);
      setScale("1.0");
      setClampAbs("");
      setKeepTopK("");
      setNormalize(false);
      setNewTraitName(`${res.vector.trait}_edited`);
      setLastEditDelta({
        beforeNorm,
        afterNorm: res.inspection.l2_norm,
        topLabel,
      });
      setStatusMsg(t("vector.editSaved", { id: res.vector.vector_id, trait: res.vector.trait }));
      pushToast({ kind: "success", title: t("toast.vectorSaved"), detail: `${res.vector.trait} (${res.vector.vector_id})` });
      appendOutput({
        level: "success",
        source: "vector",
        message: `${res.vector.trait} (${res.vector.vector_id})`,
      });
      await onOverviewChanged();
      if (selectedVectorIdRef.current !== selectedVectorId) return;
      onVectorCreated(res.vector.vector_id);
    } catch (err) {
      setErrorMsg(formatInspectorError(err, t));
    } finally {
      setSaving(false);
    }
  }

  const maxNeuronAbs = useMemo(() => {
    if (!inspection?.top_neurons.length) return 1;
    return Math.max(1e-9, ...inspection.top_neurons.map((n) => Math.abs(n.weight)));
  }, [inspection]);

  return (
    <section className="eval-tui-section" aria-labelledby="vector-inspector-title">
      <div className="d5-toolbar">
        <div>
          <h2 className="eval-tui-legend" id="vector-inspector-title">{t("vector.title")}</h2>
          <p className="d5-subcopy">{t("vector.subtitle")}</p>
        </div>
        {inspection && (
          <span className="d5-badge">{`${inspection.status} · dim=${inspection.vector_dim}`}</span>
        )}
      </div>

      {errorMsg && <div className="action-error" role="alert">{errorMsg}</div>}
      {statusMsg && <div className="wvi-success" role="status">{statusMsg}</div>}
      {lastEditDelta && (
        <div className="wvi-delta-banner">
          {t("vector.beforeAfterDelta", {
            before: lastEditDelta.beforeNorm.toFixed(4),
            after: lastEditDelta.afterNorm.toFixed(4),
            top: lastEditDelta.topLabel,
          })}
        </div>
      )}

      {!selectedVectorId && <p className="d5-subcopy">{t("vector.selectHint")}</p>}
      {selectedVectorId && loading && <p className="d5-subcopy">{t("vector.loading")}</p>}

      {inspection && inspection.vector_id === selectedVectorId && (
        <div className="studio-stack">
          <div className="wvi-kpi-row">
            <div className="wvi-kpi-card">
              <span>{t("vector.kpiDim")}</span>
              <strong>{inspection.vector_dim}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("vector.kpiNorm")}</span>
              <strong>{inspection.l2_norm.toFixed(4)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("vector.kpiMean")}</span>
              <strong>{inspection.mean.toFixed(4)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("vector.kpiStd")}</span>
              <strong>{inspection.std.toFixed(4)}</strong>
            </div>
            <div className="wvi-kpi-card">
              <span>{t("vector.kpiRange")}</span>
              <strong>{`${inspection.min_val.toFixed(3)} .. ${inspection.max_val.toFixed(3)}`}</strong>
            </div>
            {typeof inspection.raw_diff_norm === "number" && (
              <div className="wvi-kpi-card">
                <span>{t("vector.kpiRawDiffNorm")}</span>
                <strong>{inspection.raw_diff_norm.toFixed(4)}</strong>
              </div>
            )}
            {typeof inspection.mean_hidden_norm === "number" && (
              <div className="wvi-kpi-card">
                <span>{t("vector.kpiHiddenNorm")}</span>
                <strong>{inspection.mean_hidden_norm.toFixed(4)}</strong>
              </div>
            )}
          </div>

          {!inspection.has_dense_vector && (
            <div className="wvi-notice">{t("vector.pendingDenseNotice")}</div>
          )}

          {(inspection.magnitude_profile.length > 0 || inspection.histogram.length > 0) && (
            <div className="wvi-charts-grid">
              {inspection.magnitude_profile.length > 0 && (
                <div>
                  <div className="wvi-visual-label">{t("vector.waveformLabel")}</div>
                  <MagnitudeWaveformSvg
                    profile={inspection.magnitude_profile}
                    label={t("vector.waveformLabel")}
                  />
                </div>
              )}
              {inspection.histogram.length > 0 && (
                <div>
                  <div className="wvi-visual-label">{t("vector.histogramLabel")}</div>
                  <HistogramSvg bins={inspection.histogram} label={t("vector.histogramLabel")} />
                </div>
              )}
            </div>
          )}

          {inspection.top_neurons.length > 0 && (
            <div>
              <div className="d5-toolbar">
                <h3>{t("vector.topNeuronsTitle")}</h3>
                <span className="d5-subcopy">{t("vector.topNeuronsHint")}</span>
              </div>
              <div className="wvi-neuron-list">
                {inspection.top_neurons.map((neuron) => {
                  const isMuted = mutedNeurons.includes(neuron.neuron_index);
                  const pct = Math.max(4, Math.round((Math.abs(neuron.weight) / maxNeuronAbs) * 100));
                  const signClass = neuron.weight >= 0 ? "pos" : "neg";
                  return (
                    <button
                      key={neuron.neuron_index}
                      type="button"
                      aria-pressed={isMuted}
                      disabled={busy || saving}
                      className={`wvi-neuron-row${isMuted ? " muted" : ""}`}
                      onClick={() => toggleMuteNeuron(neuron.neuron_index)}
                    >
                      <span className="wvi-neuron-idx">{`#${neuron.neuron_index}`}</span>
                      <span className="wvi-neuron-track">
                        <span
                          className={`wvi-neuron-bar ${signClass}`}
                          style={{ width: `${pct}%` }}
                        />
                      </span>
                      <span className="wvi-neuron-val">
                        {neuron.weight >= 0 ? `+${neuron.weight.toFixed(4)}` : neuron.weight.toFixed(4)}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <div className="studio-form-grid">
            <label className="studio-field">
              <span>{t("vector.newTraitLabel")}</span>
              <input
                type="text"
                value={newTraitName}
                onChange={(e) => setNewTraitName(e.currentTarget.value)}
                disabled={busy || saving || !inspection.has_dense_vector}
              />
            </label>
            <label className="studio-field">
              <span>{t("vector.scaleSlider", { scale })}</span>
              <input
                type="range"
                min="-3.0"
                max="3.0"
                step="0.05"
                value={scale}
                onChange={(e) => setScale(e.currentTarget.value)}
                disabled={busy || saving || !inspection.has_dense_vector}
              />
            </label>
            <label className="studio-field">
              <span>{t("vector.keepTopKLabel")}</span>
              <input
                type="number"
                min="1"
                value={keepTopK}
                placeholder={t("vector.optionalPlaceholder")}
                onChange={(e) => setKeepTopK(e.currentTarget.value)}
                disabled={busy || saving || !inspection.has_dense_vector}
              />
            </label>
            <label className="studio-field">
              <span>{t("vector.clampAbsLabel")}</span>
              <input
                type="number"
                step="0.05"
                min="0.01"
                value={clampAbs}
                placeholder={t("vector.clampAbsPlaceholder")}
                onChange={(e) => setClampAbs(e.currentTarget.value)}
                disabled={busy || saving || !inspection.has_dense_vector}
              />
            </label>
          </div>

          <div className="d5-toolbar">
            <label className="studio-checkbox">
              <input
                type="checkbox"
                checked={normalize}
                onChange={(e) => setNormalize(e.currentTarget.checked)}
                disabled={busy || saving || !inspection.has_dense_vector}
              />
              <span>{t("vector.normalizeLabel")}</span>
            </label>
            {mutedNeurons.length > 0 && (
              <div className="eval-neuron-chips">
                <span className="d5-badge">
                  {t("vector.mutedCount", { count: mutedNeurons.length })}
                </span>
                <button
                  type="button"
                  className="secondary-action"
                  disabled={busy || saving}
                  onClick={() => setMutedNeurons([])}
                >
                  {t("vector.clearMuted")}
                </button>
              </div>
            )}
          </div>

          <div className="d5-actions">
            <button
              type="button"
              className="primary-action"
              disabled={busy || saving || !inspection.has_dense_vector}
              onClick={() => void handleSaveVector()}
            >
              {saving ? t("vector.saving") : t("vector.saveEditAction")}
            </button>
          </div>
        </div>
      )}
    </section>
  );
});
