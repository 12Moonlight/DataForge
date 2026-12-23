import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { desktopIpc, type LocalServeStatusSnapshot } from "./desktopIpc";
import { formatHfError } from "./HfModelBrowser";
import { useI18n } from "./i18n";
import { Icon } from "./shell/ShellShared";
import { formatBytesCompact } from "./HfModelBrowser";
import { LocalChatShell, validMessage, type CanvasChat } from "./LocalChatShell";
import { LibraryControls, useModelLibrary, runnable, type RunnableModel } from "./LocalModelLibrary";
import { LocalServeGateway, type NativeServeGateway } from "./LocalServeGateway";
import { createLocalServingSession, type LocalServingSession } from "./localServingAdapter";

function attach(status: LocalServeStatusSnapshot, requested?: RunnableModel) {
  // External files may only gain a content identity after native verification.
  const snapshotId = requested?.snapshot_id ?? status.snapshotId;
  const model = requested?.model_id ?? (requested?.sha256 ? "df-" + requested.sha256 : status.model);
  if (!snapshotId || !model || !/^df-(?!0{64}$)[a-f0-9]{64}$/.test(model) || !/^[a-f0-9]{64}$/.test(snapshotId)) {
    throw new Error("Invalid local model identity.");
  }
  return createLocalServingSession({ model, snapshotId }, status);
}

function Server({ session, onChange, toolbar, modelName }: {
  toolbar: HTMLDivElement | null; modelName: string;
  session: LocalServingSession; onChange: (action: "start" | "stop" | "quit") => void;
}) {
  const { language } = useI18n();
  const { owner, selection } = session;
  const gateway = useMemo<NativeServeGateway>(() => {
    const documentEpoch = {};
    function track<T extends { confirmation: Promise<unknown> }>(job: T | null, action: Parameters<typeof onChange>[0]) {
      void job?.confirmation.then(() => {
        if (owner.isSourceCurrent()) onChange(action);
      }, () => {});
      return job;
    }
    return {
      documentEpoch,
      isCurrentDocument: owner.isSourceCurrent,
      watchDocumentLoss: owner.watchSourceLoss,
      async acquireAdmittedOwner(picked, signal) {
        if (signal.aborted || !owner.isSourceCurrent() || picked.snapshotId !== owner.snapshotId ||
            picked.model !== owner.model) return null;
        return { documentEpoch, detachProjection: () => {}, owner: {
          ...owner,
          startServing: () => track(owner.startServing(), "start"),
          stopServing: listener => track(owner.stopServing(listener), "stop"),
          quitDesktop: listener => track(owner.quitDesktop(listener), "quit"),
        } };
      },
    };
  }, [owner, onChange]);
  return <LocalServeGateway language={language} selection={selection} gateway={gateway} toolbar={toolbar} modelName={modelName} />;
}

function shortName(model: RunnableModel) {
  const base = model.name.split(/[\\/]/).pop()!.replace(/\.gguf$/i, "");
  const quant = model.quantization;
  if (!quant) return base;
  const name = base.toLowerCase().endsWith(quant.toLowerCase())
    ? base.slice(0, -quant.length).replace(/[-_. ]+$/, "") : base;
  return [name, quant].filter(Boolean).join(" · ");
}

export function LocalAiPage({ onBrowse }: { onBrowse?: () => void }) {
  const { t, language } = useI18n();
  const inventory = useModelLibrary();
  const [toolbar, setToolbar] = useState<HTMLDivElement | null>(null);
  const [serving, setServing] = useState(false);
  const [draft, setDraft] = useState("");
  const queued = useRef<LocalServingSession | null>(null);
  const switching = useRef<RunnableModel | null>(null);
  const [open, setOpen] = useState<"models" | "context" | null>(null);
  const [sideTab, setSideTab] = useState<"chats" | "settings">("chats");
  const dialog = useRef<HTMLDialogElement>(null);
  const picker = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const onServerChange = useCallback((action: "start" | "stop" | "quit") => {
    setServing(action === "start");
    if (action === "quit") setSession(null);
  }, []);
  const [session, setSession] = useState<LocalServingSession | null>(null);
  const [runtimeAvailable, setRuntimeAvailable] = useState<boolean | null>(null);
  const [statusCheck, setStatusCheck] = useState(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState("");
  const [ramMb, setRamMb] = useState<number>();

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const status = await desktopIpc.localServeStatus();
        if (!active) return;
        setRuntimeAvailable(status?.runtimeAvailable ?? null);
        if (status?.loaded) {
          setSession(attach(status));
          setServing(status.httpServing);
        }
      } catch (err) {
        if (active) setError(formatHfError(err, t("ai.error")));
      } finally {
        if (active) setPending(false);
      }
    })();
    return () => { active = false; };
  }, [statusCheck]);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const probe = await desktopIpc.studioLocalProbe();
        if (active && probe?.system_ram_gb) setRamMb(probe.system_ram_gb * 1024);
      } catch { /* Hardware estimates are optional. */ }
    })();
    return () => { active = false; };
  }, []);
  useEffect(() => () => session?.dispose(), [session]);

  useLayoutEffect(() => {
    const input = field.current;
    if (!input) return;
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
  }, [draft]);

  useEffect(() => {
    if (!open) return;
    function outside(e: PointerEvent) {
      if (!picker.current?.contains(e.target as Node)) setOpen(null);
    }
    function escape(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setOpen(null);
        picker.current?.querySelector<HTMLButtonElement>('button[aria-expanded="true"]')?.focus();
      }
    }
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  const choices = inventory.models.filter(runnable);
  const picked = session ? choices.find(m => m.snapshot_id === session.selection.snapshotId)
    : choices.find(m => m.snapshot_id === inventory.selected) ?? choices[0];
  const label = picked ? shortName(picked) : t(session ? "ai.loaded" : "ai.choose");
  const browse = () => {
    setOpen(null);
    dialog.current?.close();
    if (onBrowse) onBrowse();
    else window.location.hash = "/studio?tab=models";
  };
  function settings() {
    setOpen(null);
    dialog.current?.showModal();
  }

  async function load(model: RunnableModel, sendAfter = false) {
    setPending(true);
    setError("");
    inventory.setSelected(model.snapshot_id);
    try {
      const status = await desktopIpc.localServeLoad(model.snapshot_id);
      const next = attach(status, model);
      queued.current = sendAfter ? next : null;
      setServing(!!status.httpServing);
      setSession(next);
    } catch (err) {
      setError(formatHfError(err, t("ai.error")));
    } finally {
      setPending(false);
    }
  }

  function unloaded() {
    const next = switching.current;
    switching.current = null;
    setSession(null);
    setServing(false);
    if (next) void load(next);
  }

  function canvas(chat: CanvasChat) {
    const blocked = pending || (session ? !chat.idle : inventory.busy);
    const reason = runtimeAvailable === false ? t("ai.runtimeHint")
      : pending ? t("ai.loading") : !session && !picked ? t("ai.choose")
      : blocked ? chat.status : draft && !validMessage(draft) ? t("ai.tooLong") : "";
    const stopping = ["waiting", "streaming", "confirming", "stopping"].includes(chat.phase);
    const status = pending ? t("ai.loading") : !session ? t("ai.unloaded") : chat.idle ? t("ai.ready") : chat.status;
    const send = () => {
      if (reason || !validMessage(draft)) return;
      if (session) {
        chat.send(draft);
        setDraft("");
      } else if (picked) void load(picked, true);
    };
    const select = (model: RunnableModel) => {
      setOpen(null);
      if (!session) void load(model);
      else if (session.selection.snapshotId !== model.snapshot_id && chat.unload) {
        switching.current = model;
        chat.unload();
      }
    };
    const unload = <button type="button" disabled={!chat.unload} onClick={() => {
      setOpen(null);
      chat.unload?.();
    }}>{t("ai.unload")}</button>;

    return <div className="ai-page ai-tui-layout">
      <aside className="ai-tui-rail" aria-label={t("nav.localAi")}>
        <div className="ai-tui-side-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={sideTab === "chats"}
            className={`df-subtab${sideTab === "chats" ? " active" : ""}`}
            onClick={() => setSideTab("chats")}>
            {language === "vi" ? "Phiên chat" : "Chats"}
          </button>
          <button type="button" role="tab" aria-selected={sideTab === "settings"}
            className={`df-subtab${sideTab === "settings" ? " active" : ""}`}
            onClick={() => setSideTab("settings")}>
            {language === "vi" ? "Cài đặt" : "Settings"}
          </button>
        </div>
        {sideTab === "chats" ? (
          <div className="ai-tui-side-body">
            <span role="status" className="ai-tui-status">
              <i className="ai-dot" data-live={!!session && chat.idle} />{status}
            </span>
            {serving && <small>{t("ai.api")}</small>}
            <div className="ai-modes d5-actions">
              <button type="button" className="secondary-action" onClick={() => field.current?.focus()}>
                {language === "vi" ? "Trò chuyện tại đây" : "Chat here"}
              </button>
              {!session && <button type="button" className="secondary-action" disabled={pending} onClick={settings}>
                {language === "vi" ? "Phục vụ API cục bộ" : "Serve locally"}
              </button>}
              {serving && <button type="button" className="secondary-action" onClick={settings}>
                {language === "vi" ? "Kết nối API" : "Connect client"}
              </button>}
              <div ref={setToolbar} className="d5-actions" />
            </div>
            <select aria-label={t("ai.choose")} value={picked?.path ?? ""}
              disabled={blocked || inventory.busy || runtimeAvailable === false}
              onChange={event => {
                const model = choices.find(item => item.path === event.currentTarget.value);
                if (model) select(model);
              }}>
              <option value="" disabled>{t("ai.choose")}</option>
              {choices.map(model => <option key={model.path} value={model.path}>{shortName(model)} · {formatBytesCompact(model.size_bytes)}</option>)}
            </select>
              <button type="button" className="secondary-action" disabled={blocked} aria-label={t("ai.new")}
                title={t("ai.new")} onClick={() => { chat.clear(); setDraft(""); field.current?.focus(); }}>
                + {t("ai.new")}
              </button>
            <ul className="ai-tui-sessions">
              <li><button type="button" aria-current="true" onClick={() => field.current?.focus()}>
                {language === "vi" ? "Phiên hiện tại" : "Current chat"} · {chat.turns.length}
              </button></li>
            </ul>
          </div>
        ) : (
          <div className="ai-tui-side-body">
            <div className="df-tui-box">
              <div className="df-tui-legend">[ SERVE GATEWAY ]</div>
              <dl className="split-kv-list">
                <div><dt>{language === "vi" ? "Trạng thái" : "Status"}</dt><dd data-tone={serving ? "ok" : "warn"}>{serving ? "RUNNING" : "STOPPED"}</dd></div>
                <div><dt>Model</dt><dd>{label}</dd></div>
              </dl>
              <div ref={setToolbar} className="d5-actions" />
              {!session && picked && <button disabled={blocked || runtimeAvailable === false}
                onClick={() => void load(picked)}>{t("ai.load")}</button>}
              <button type="button" className="primary-action" style={{ marginTop: 10, width: "100%" }}
                onClick={settings}>
                {language === "vi" ? "Cài đặt đầy đủ" : "Open full settings"}
              </button>
            </div>
          </div>
        )}
      </aside>
      <div className="ai-tui-main">
        <header className="ai-bar">
          <strong>{t("nav.localAi")} · {label}</strong>
          <button type="button" onClick={browse}>{t("studio.cellModels")}</button>
          <div className="ai-tools">
            <button aria-label={t("ai.settings")} title={t("ai.settings")} onClick={settings}><Icon name="settings" size={18} /></button>
          </div>
        </header>
        {runtimeAvailable === false && <div className="ai-notice" role="status">
          <span title={t("ai.runtimeOther")}>{t("ai.runtimeMissing")} {t("ai.runtimeMac")} <code>brew install llama.cpp</code></span>
          <button disabled={pending} onClick={() => {
            setError("");
            setPending(true);
            setStatusCheck(value => value + 1);
          }}>{t("ai.recheck")}</button>
        </div>}
        {error && <div className="ai-notice" role="alert">{error}</div>}
        <Transcript chat={chat} />
        <div className="ai-composer">
        <button className="ai-add" aria-label={t("ai.manage")} title={t("ai.manage")} onClick={settings}><Icon name="plus" size={21} /></button>
        <textarea rows={1} ref={field} aria-label={t("ai.prompt")} placeholder={t("ai.ask")} maxLength={65536}
          value={draft} readOnly={pending} onChange={e => setDraft(e.target.value)}
          onKeyDown={e => {
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229) return;
            e.preventDefault();
            if (!e.repeat) send();
          }} />
        <div className="ai-picker" ref={picker}>
          <button className="ai-pill" aria-expanded={open === "models"} aria-label={t("ai.choose")} title={picked?.name ?? label}
            onClick={() => setOpen(open === "models" ? null : "models")}>
            <i className="ai-dot" data-live={!!session} /><span>{label}</span><Icon name="chevron" size={14} />
          </button>
          <ContextBadge chat={chat} draft={draft} expanded={open === "context"}
            toggle={() => setOpen(open === "context" ? null : "context")} />
          {open === "models" && <div className="ai-options" role="group" aria-label={t("ai.library")}>
            {choices.map(model => <button key={model.path} aria-pressed={model.snapshot_id === picked?.snapshot_id}
              disabled={blocked || inventory.busy || runtimeAvailable === false} onClick={() => select(model)}>
              <strong>{shortName(model)}</strong>
              <small>{model.name}</small>
              <span><small>{t(`ai.${model.source}`)}</small> {formatBytesCompact(model.size_bytes)} · {t(!ramMb || !model.size_bytes
                ? "ai.unknownRam" : model.size_bytes > ramMb * 1024 ** 2 ? "ai.over" : "ai.fit")}</span>
            </button>)}
            {!choices.length && <>
              <p>{inventory.busy ? t("ai.busy") : inventory.error || t("ai.empty")}</p>
              <button disabled={inventory.busy} onClick={() => { settings(); void inventory.runScan(); }}>{t("ai.scan")}</button>
              <button onClick={browse}>{t("ai.hub")}</button>
            </>}
            {session && unload}
          </div>}
        </div>
        <button className="ai-send" aria-label={t(stopping ? "ai.stop" : "ai.send")}
          title={stopping ? t("ai.stop") : reason || t("ai.send")}
          disabled={stopping ? !chat.cancel : !!reason || !validMessage(draft)}
          onClick={stopping ? chat.cancel : send}>
          <svg width="20" height="20" viewBox="0 0 20 20" aria-hidden="true">
            {stopping ? <rect x="5" y="5" width="10" height="10" rx="2" fill="currentColor" />
              : <path d="M10 16V4m-5.5 5.5L10 4l5.5 5.5" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />}
          </svg>
        </button>
      </div>
      <dialog ref={dialog} className="ai-settings" aria-label={t("ai.settings")}>
        <header className="ai-bar">
          <strong>{t("ai.settings")}</strong>
          <button aria-label={t("ai.close")} onClick={() => dialog.current?.close()}><Icon name="close" /></button>
        </header>
        <LibraryControls inventory={inventory} ramMb={ramMb} onBrowse={browse} />
        <section>
          <h3>{t("ai.server")}</h3>
          {session ? <>
            <Server toolbar={toolbar} modelName={picked ? label : session.selection.model} session={session} onChange={onServerChange} />
            <h3>{t("ai.runtime")}</h3>
            {chat.telemetry}
            <div className="d5-actions">{unload}</div>
          </> : <>
            <p>{t("ai.serverHint")}</p>
            {picked && <button className="secondary-action" disabled={blocked || runtimeAvailable === false}
              onClick={() => void load(picked)}>{t("ai.load")} · {label}</button>}
            {error && <p className="action-error">{error}</p>}
          </>}
        </section>
      </dialog>
      </div>
    </div>;
  }

  // Dispatch only once, after the exact session created for this Send is admitted.
  return <LocalChatShell language={language} selection={session?.selection ?? { model: "", snapshotId: "" }}
    session={session?.chatLease ?? null} onUnloaded={unloaded}
    renderCanvas={chat => <>
      <AutoSend ready={chat.phase === "ready"} dispatch={() => {
        if (!session || queued.current !== session) return;
        queued.current = null;
        chat.send(draft);
        setDraft("");
      }} />
      {canvas(chat)}
    </>} />;
}

function AutoSend({ ready, dispatch }: { ready: boolean; dispatch: () => void }) {
  useLayoutEffect(() => { if (ready) dispatch(); }, [ready, dispatch]);
  return null;
}

function Transcript({ chat }: { chat: CanvasChat }) {
  const { t } = useI18n();
  const log = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    if (log.current && follow.current) log.current.scrollTop = log.current.scrollHeight;
  }, [chat.answer, chat.phase, chat.turns.length]);
  return <div className="ai-log" ref={log} role="log" onScroll={e => {
    const el = e.currentTarget;
    follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  }}>
    {!chat.prompt && !chat.turns.length && <div className="ai-welcome">
      <Icon name="spark" size={34} /><h2>{t("ai.welcome")}</h2>
    </div>}
    {chat.turns.map((turn, index) => <article key={index}>
      <div className="ai-user">{turn.prompt}</div><div className="ai-reply">{turn.answer}</div>
    </article>)}
    {chat.prompt && <article>
      <div className="ai-user">{chat.prompt}</div>
      {chat.answer && <div className="ai-reply">{chat.answer}</div>}
      {chat.phase !== "done" && <small>{chat.status}</small>}
      <div className="ai-actions">{chat.actions}</div>
    </article>}
  </div>;
}

function ContextBadge({ chat, draft, expanded, toggle }: {
  chat: CanvasChat; draft: string; expanded: boolean; toggle: () => void;
}) {
  const { t, language } = useI18n();
  const chars = chat.turns.reduce((sum, turn) => sum + turn.prompt.length + turn.answer.length,
    chat.prompt.length + chat.answer.length + draft.length);
  const used = Math.ceil(chars / 4);
  const limit = chat.contextTokens;
  const percent = limit !== null && Number.isSafeInteger(limit) && limit > 0
    ? Math.min(100, Math.round((used / limit) * 100)) : null;
  const label = percent === null ? "—" : percent + "%";
  const format = (n: number) => n.toLocaleString(language === "vi" ? "vi-VN" : "en-US");
  const heading = t("ai.context") + " " + label;
  const details = percent === null || limit === null ? [t("ai.noLimit")] : [
    `~${format(used)} / ${format(limit)} ${t("ai.tokens")}`,
    `${t("ai.remaining")}: ${format(Math.max(0, limit - used))}`,
    t("ai.estimate"),
  ];
  return <>
    <button className="ai-context" aria-label={heading} aria-expanded={expanded} onClick={toggle}
      title={[heading, ...details].join("\n")}
      data-tone={percent === null ? "muted" : percent >= 90 ? "danger" : percent >= 75 ? "warning" : "normal"}>
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <circle cx="8" cy="8" r="6" opacity=".25" />
        <circle cx="8" cy="8" r="6" pathLength="100" strokeDasharray={`${percent ?? 0} 100`} transform="rotate(-90 8 8)" />
      </svg>
      {label}
    </button>
    {expanded && <div className="ai-options ai-context-info" role="group" aria-label={t("ai.context")}>
      <strong>{heading}</strong>
      {details.map(line => <span key={line}>{line}</span>)}
    </div>}
  </>;
}
