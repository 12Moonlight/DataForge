import { useState } from "react";
import type { SimulationResult, SimulationSpec, SimulationValue, SimulationWidget, SymbolBinding } from "./desktopIpc";
import { useI18n } from "./i18n";

export function SymbolTable({ bindings }: { bindings?: SymbolBinding[] }) {
  if (!Array.isArray(bindings) || !bindings.length) return null;
  return <table>
    <thead><tr><th>Symbol</th><th>→ Code</th><th>function_ast_hash</th></tr></thead>
    <tbody>{bindings.map((b, i) => b && <tr key={i}>
      <th scope="row">{String(b.symbol)}</th>
      <td>{b.file_path ? String(b.file_path) + " · " : ""}{String(b.function_name)}</td>
      <td><code>{String(b.function_ast_hash || "—")}</code></td>
    </tr>)}</tbody>
  </table>;
}

function DataTable({ data }: { data: unknown }) {
  if (!Array.isArray(data)) return null;
  const rows = data.filter(row => row && typeof row === "object");
  const keys = [...new Set(rows.flatMap(row => Object.keys(row)))];
  return <table><thead><tr>{keys.map(k => <th key={k}>{k}</th>)}</tr></thead>
    <tbody>{rows.map((row, i) => <tr key={i}>{keys.map(k =>
      <td key={k}>{Object.hasOwn(row, k) ? String(row[k]) : ""}</td>)}</tr>)}</tbody>
  </table>;
}

function Chart({ data, line, label }: { data: unknown; line: boolean; label: string }) {
  if (!Array.isArray(data)) return null;
  const values = data.slice(0, 500).filter(Number.isFinite);
  if (!values.length) return null;
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  const y = (v: number) => 94 - (v - low) * 88 / (high - low || 1);
  const step = 300 / values.length;
  const x = (i: number) => step * (i + 0.5);
  return <svg viewBox="0 0 300 100" role="img" aria-label={label} className="research-chart">
    <path d={`M0 ${y(0)}h300`} stroke="currentColor" opacity=".4" />
    {line && <polyline points={values.map((v,i) => `${x(i)},${y(v)}`).join(" ")} fill="none" stroke="currentColor" strokeWidth="2" />}
    {values.map((v,i) => <g key={i} fill="currentColor"><title>{v}</title>
      {line ? <circle cx={x(i)} cy={y(v)} r="2" /> :
        <rect x={x(i)-step*.35} y={Math.min(y(v), y(0))} width={step*.7} height={Math.abs(y(v)-y(0))} />}
    </g>)}
  </svg>;
}

export function ExperimentRenderer({ spec, onSimulate }: {
  spec: SimulationSpec;
  onSimulate?: (params: Record<string, SimulationValue>) => Promise<SimulationResult>;
}) {
  const vi = useI18n().language === "vi";
  const [params, setParams] = useState<Record<string, SimulationValue>>({});
  const [result, setResult] = useState<SimulationResult>();
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  const [prediction, setPrediction] = useState(false);
  if (!Array.isArray(spec.widgets) || !["paper_method", "simplified_illustration", "user_variant"].includes(spec.origin)) return null;
  const widgets: SimulationWidget[] = (result?.simulation_spec?.widgets ?? spec.widgets).flatMap(w => {
    if (typeof w === "string") return [{ type: w }];
    if (!w || typeof w !== "object") return [];
    const type = "type" in w ? w.type : w.kind ?? w.widget;
    return type ? [{ ...w, type }] : [];
  });
  const mapping = { ...spec.symbol_code_map, ...result?.symbol_code_map };
  const bindings = spec.symbol_bindings ?? Object.entries(mapping).map(([symbol, entry]) => ({
    symbol, file_path: "", function_name: "", ...(typeof entry === "string" ? { function_name: entry } : entry),
  }));
  if (spec.prediction_prompt && !widgets.some(w => w.type === "prediction_card")) {
    widgets.push({ type: "prediction_card", label: spec.prediction_prompt });
  }
  let tableIndex = 0;
  let chartIndex = 0;
  const origin = result?.origin === "user_variant" ? "user_variant" : spec.origin;
  async function run() {
    if (!onSimulate) return;
    setPending(true);
    setFailed(false);
    const inputs: Record<string, SimulationValue> = Object.create(null);
    for (const [i, w] of widgets.entries()) {
      if (!["number", "slider", "select", "toggle"].includes(w.type)) continue;
      const key = String(w.param ?? w.key ?? w.id ?? i);
      const initial = w.value ?? w.default ?? (w.type === "toggle" ? false : w.type === "select" ? w.options?.[0] : w.min ?? 0);
      if (initial !== undefined) inputs[key] = initial;
    }
    try { setResult(await onSimulate({ ...inputs, ...params })); }
    catch { setFailed(true); }
    finally { setPending(false); }
  }
  return <section className="paper2exec-card research-simulation">
    <div className="paper2exec-card-head"><h3>{vi ? "Mô phỏng" : "Simulation"}</h3>
      <span className="paper2exec-status-pill">{origin}</span></div>
    <fieldset disabled={pending}>
      {widgets.map((w, index) => {
        if (!w || typeof w.type !== "string") return null;
        const key = String(w.param ?? w.key ?? w.id ?? index);
        const label = String(w.label ?? w.param ?? w.key ?? w.id ?? w.type);
        const value = Object.hasOwn(params, key) ? params[key] : w.value ?? w.default;
        const change = (v: SimulationValue) => {
          setParams(prev => ({ ...prev, [key]: v }));
          setResult(undefined);
        };
        const data = result?.outputs?.[key] ?? w.rows ?? w.data;
        switch (w.type) {
          case "slider": case "number":
            return <label key={index}>{label}
              <input type={w.type === "slider" ? "range" : "number"} min={w.min} max={w.max} step={w.step}
                value={Number(value ?? w.min ?? 0)} onChange={e => {
                  if (Number.isFinite(e.target.valueAsNumber)) change(e.target.valueAsNumber);
                }} />
              {w.type === "slider" && <output>{String(value ?? w.min ?? 0)}</output>}
            </label>;
          case "select":
            return <label key={index}>{label}<select value={String(value ?? w.options?.[0] ?? "")}
              onChange={e => change(e.target.value)}>
              {Array.isArray(w.options) && w.options.map((o,i) => <option key={i}>{String(o)}</option>)}
            </select></label>;
          case "toggle":
            return <label key={index}><input type="checkbox" checked={value === true}
              onChange={e => change(e.target.checked)} />{label}</label>;
          case "prediction_card":
            return <div key={index}><label><input type="checkbox" checked={prediction}
              onChange={e => {
                setPrediction(e.target.checked);
                if (!e.target.checked) setParams(({ prediction: _unused, ...rest }) => rest);
              }} />{vi ? "Dự đoán" : "Prediction"}</label>
              {prediction && <label><span>{spec.prediction_prompt ?? label} {String(w.value ?? "")}</span>
                <input value={String(params.prediction ?? "")} onChange={e => {
                  setParams(prev => ({ ...prev, prediction: e.target.value }));
                  setResult(undefined);
                }} />
                {result?.prediction?.matches != null && (result.prediction.matches ? "✓" : "✗")}
              </label>}</div>;
          case "table": return <div key={index}>{label}<DataTable data={result?.tables?.[tableIndex++] ?? data} /></div>;
          case "bar_chart": case "line_chart":
            return <figure key={index}><figcaption>{label}</figcaption>
              <Chart label={label} data={result?.chart_series?.[chartIndex++]?.values ?? data} line={w.type === "line_chart"} /></figure>;
          case "symbol_table": return <SymbolTable key={index} bindings={bindings} />;
          default: return null;
        }
      })}
      {!widgets.some(w => w?.type === "symbol_table") && <SymbolTable bindings={bindings} />}
      {onSimulate && <button type="button" onClick={() => void run()}>{vi ? "Chạy mô phỏng" : "Simulate"}</button>}
    </fieldset>
    {failed && <p role="alert">{vi ? "Không chạy được mô phỏng" : "Simulation failed"}</p>}
  </section>;
}
