import { useEffect, useRef, useState } from "react";
import { desktopIpc, type LocalModel, type LocalModelList, type ModelScanResult } from "./desktopIpc";
import { formatBytesCompact, formatHfError, hfPreview } from "./HfModelBrowser";
import { useI18n } from "./i18n";

export type RunnableModel = LocalModel & { snapshot_id: string };
export function runnable(model: LocalModel): model is RunnableModel {
  return model.format === ".gguf" && model.runnable_gguf && !!model.snapshot_id;
}

function ModelInfo({ model, ramMb }: { model: LocalModel; ramMb?: number }) {
  const { t } = useI18n();
  return <div className="ai-info">
    <div className="d5-actions">
      <strong>{hfPreview(model.name)}</strong>
      <span className="d5-badge">{t(`ai.${model.source}`)}</span>
      <span>{formatBytesCompact(model.size_bytes)}</span>
      {model.quantization && <span className="d5-badge">{model.quantization}</span>}
      {!!ramMb && ramMb > 0 && model.size_bytes > 0 &&
        <span className="d5-subcopy">{t(model.size_bytes > ramMb * 1024 ** 2 ? "ai.over" : "ai.fit")}</span>}
    </div>
    <code className="d5-subcopy">{hfPreview(model.path)}</code>
  </div>;
}

export function useModelLibrary(refreshKey?: string) {
  const { t } = useI18n();
  const [library, setLibrary] = useState<LocalModelList>();
  const [scan, setScan] = useState<ModelScanResult>();
  const [selected, setSelected] = useState(() => new URLSearchParams(window.location.hash.split("?")[1]).get("snapshot"));
  const registeredPath = useRef<string | undefined>(undefined);
  const [path, setPath] = useState("");
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let active = true;
    setBusy(true);
    setError("");
    void (async () => {
      try {
        const next = await desktopIpc.listLocalModels();
        if (!Array.isArray(next?.models) || !Array.isArray(next.registered_paths)) throw new Error(t("ai.error"));
        if (active) {
          setLibrary(next);
          const added = next.models.find(m => m.path === registeredPath.current);
          registeredPath.current = undefined;
          if (added && runnable(added)) setSelected(added.snapshot_id);
        }
      } catch (err) {
        if (active) {
          setLibrary(undefined);
          setError(formatHfError(err, t("ai.error")));
        }
      } finally {
        if (active) setBusy(false);
      }
    })();
    return () => { active = false; };
  }, [revision, refreshKey, t]);

  async function perform(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try { await action(); }
    catch (err) { setError(formatHfError(err, t("ai.error"))); }
    finally { setBusy(false); }
  }

  function register(target: string, remove = false) {
    void perform(async () => {
      const result = remove ? await desktopIpc.unregisterExternalModelPath(target)
        : await desktopIpc.registerExternalModelPath(target);
      if (result.registered !== !remove) throw new Error(t("ai.error"));
      registeredPath.current = remove ? undefined : result.path;
      setPath("");
      setAdding(false);
      setLibrary(undefined);
      setRevision(n => n + 1);
    });
  }

  const models = library?.models ?? [];
  const runScan = () => perform(async () => setScan(await desktopIpc.scanExternalModels()));
  return { models, library, selected, setSelected, scan, runScan, busy, error, register,
    adding, setAdding, path, setPath, refresh: () => setRevision(n => n + 1) };
}

type Props = { ramMb?: number; refreshKey?: string };
export function LocalModelLibrary({ ramMb, refreshKey }: Props) {
  const inventory = useModelLibrary(refreshKey);
  return <LibraryControls inventory={inventory} ramMb={ramMb} />;
}

export function LibraryControls({ inventory, ramMb, onBrowse }: Props & {
  inventory: ReturnType<typeof useModelLibrary>; onBrowse?: () => void;
}) {
  const { t } = useI18n();
  const { models, library, scan, runScan, busy, error, register, adding, setAdding, path, setPath, refresh } = inventory;
  const discovered = scan?.models.filter(m => m.format === ".gguf" && !models.some(row => row.path === m.path));
  return <section className="hf-stack ai-library" aria-label={t("ai.library")} aria-busy={busy}>
    <h3>{t("ai.library")}</h3>
    <div className="d5-actions">
      <button type="button" className="secondary-action" disabled={busy}
        onClick={runScan}>
        {t(onBrowse ? "ai.scan" : "ai.machine")}
      </button>
      <button type="button" className="secondary-action" disabled={busy} aria-expanded={adding}
        onClick={() => setAdding(!adding)}>{t(onBrowse ? "ai.add" : "ai.folder")}</button>
      {onBrowse && <button type="button" className="secondary-action" onClick={onBrowse}>{t("ai.browse")}</button>}
      <button type="button" className="secondary-action" disabled={busy} onClick={refresh}>{t("ai.refresh")}</button>
    </div>
    {adding && <form className="d5-actions ai-path" onSubmit={e => { e.preventDefault(); if (!busy && path.trim()) register(path.trim()); }}>
      <input autoFocus aria-label={t("ai.path")} placeholder={t("ai.path")} value={path} onChange={e => setPath(e.target.value)} />
      <button className="primary-action" disabled={busy || !path.trim()}>{t("ai.register")}</button>
    </form>}
    {busy && <span role="status">{t("ai.busy")}</span>}
    {error && <p className="action-error" aria-live="polite">{error}</p>}
    {(scan?.truncated || library?.truncated) && <p>{t("ai.truncated")}</p>}
    {discovered?.length === 0 && <p>{t("ai.none")}</p>}
    {discovered?.map(model => <div className="ai-row" key={model.path}>
      <ModelInfo model={model} ramMb={ramMb} />
      <button type="button" className="primary-action" disabled={busy} onClick={() => register(model.path)}>{t("ai.register")}</button>
    </div>)}
    {!onBrowse && models.map(model => <div className="ai-row" key={model.path}>
      <ModelInfo model={model} ramMb={ramMb} />
      {runnable(model) && <a href={`#/local-ai?snapshot=${encodeURIComponent(model.snapshot_id)}`}>{t("ai.open")}</a>}
    </div>)}
    {!!library?.registered_paths.length && <>
      <strong>{t("ai.registered")}</strong>
      {library.registered_paths.map(target => <div className="ai-row" key={target}>
        <code>{hfPreview(target)}</code>
        <button type="button" className="secondary-action" disabled={busy} onClick={() => register(target, true)}>{t("ai.remove")}</button>
      </div>)}
    </>}
  </section>;
}
