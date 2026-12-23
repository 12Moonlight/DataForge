import { AgentCliTerminal, WorkspacePtyTerminal, type PtyWriter } from "./AgentCliTerminal";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, MouseEvent as ReactMouseEvent } from "react";
import { desktopIpc, type CliCommandRunResult, type JobDetail, type ReviewSummary, type StudioRun } from "./desktopIpc";
import { isActiveStudioStatus } from "./runStatus";
import { useI18n } from "./i18n";
import { hasSensitiveCliText } from "./cliRedaction";
import {
  appendCliFeed,
  clearCliFeed,
  clearOutput,
  dismissToast,
  getCliFeed,
  getOutputEntries,
  getToasts,
  pushToast,
  subscribeCliFeed,
  subscribeOutput,
  subscribeRefreshScopes,
  subscribeToasts,
  type CliTerminalEntry,
  type OutputEntry,
  type ToastItem,
} from "./workbenchBus";

export type BottomPanelTab = "output" | "jobs" | "qa" | "terminal" | "agent";

const QUICK_CLI_CHIPS = [
  "st",
  "go studio --split eval",
  "ds ls",
  "studio colab",
  "schema",
  "help",
] as const;

const CLI_COMPLETIONS = [
  "st",
  "status",
  "ws open ",
  "go home",
  "go sources",
  "go jobs",
  "go datasets",
  "go review",
  "go search",
  "go export",
  "go studio",
  "go eval",
  "go diagnostics",
  "go settings",
  "ui state",
  "ui split ",
  "ui follow on",
  "ui follow off",
  "gpu on",
  "gpu off",
  "gpu toggle",
  "ds ls",
  "ds search ",
  "rev ls",
  "job ls",
  "studio overview",
  "studio colab",
  "studio local",
  "studio specs",
  "studio cell ",
  "studio disconnect",
  "studio nb --model ",
  "studio runs",
  "diag doctor",
  "schema",
  "help",
] as const;

export type CommandPaletteItem = {
  id: string;
  label: string;
  group: string;
  keywords?: string;
  shortcut?: string;
  disabled?: boolean;
  run: () => void | Promise<void>;
};

export function CommandPalette({
  open,
  onClose,
  commands,
}: {
  open: boolean;
  onClose: () => void;
  commands: CommandPaletteItem[];
}) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const modalRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const listId = useId();
  const optionId = (id: string) => `${listId}-${encodeURIComponent(id)}`;

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = commands.filter((cmd) => !cmd.disabled);
    if (!q) return list;
    return list.filter((cmd) => {
      const hay = `${cmd.group} ${cmd.label} ${cmd.keywords ?? ""}`.toLowerCase();
      return hay.includes(q);
    });
  }, [commands, query]);

  useEffect(() => {
    if (!open) return;
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setQuery("");
    setActiveIndex(0);
    const frame = window.requestAnimationFrame(() => inputRef.current?.focus());
    return () => {
      window.cancelAnimationFrame(frame);
      if (previousFocus?.isConnected) previousFocus.focus();
    };
  }, [open]);

  useEffect(() => {
    setActiveIndex((prev) => {
      if (filtered.length === 0) return 0;
      return Math.min(prev, filtered.length - 1);
    });
  }, [filtered.length]);

  useEffect(() => {
    if (!open) return;
    listRef.current?.querySelector(".palette-item.active")?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeIndex]);

  if (!open) return null;

  function executeCommand(item: CommandPaletteItem | undefined) {
    if (!item || item.disabled) return;
    onClose();
    void Promise.resolve(item.run());
  }

  function handleKeyDown(event: ReactKeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (filtered.length > 0) {
        setActiveIndex((prev) => (prev + 1) % filtered.length);
      }
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (filtered.length > 0) {
        setActiveIndex((prev) => (prev - 1 + filtered.length) % filtered.length);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      executeCommand(filtered[activeIndex]);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    }
  }

  return (
    <div
      className="palette-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div ref={modalRef} className="palette-modal" role="dialog" aria-modal="true" aria-label={t("palette.title")}
        onKeyDown={(event) => {
          if (event.key === "Escape") { event.preventDefault(); onClose(); }
          if (event.key !== "Tab") return;
          const controls = modalRef.current?.querySelectorAll<HTMLElement>("input, button:not(:disabled), [tabindex='0']");
          if (!controls?.length) return;
          const first = controls[0];
          const last = controls[controls.length - 1];
          if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        }}>
        <div className="palette-search-row">
          <input
            ref={inputRef}
            type="text"
            className="palette-input"
            role="combobox"
            aria-expanded={open}
            aria-autocomplete="list"
            aria-controls={listId}
            aria-activedescendant={filtered[activeIndex] ? optionId(filtered[activeIndex].id) : undefined}
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActiveIndex(0);
            }}
            onKeyDown={handleKeyDown}
            placeholder={t("palette.placeholder")}
            aria-label={t("palette.title")}
          />
        </div>
        <div ref={listRef} id={listId} className="palette-list" role="listbox" aria-label={t("palette.title")}>
          {filtered.length === 0 ? (
            <div className="palette-empty">{t("palette.empty")}</div>
          ) : (
            filtered.map((item, idx) => (
              <button
                key={item.id}
                id={optionId(item.id)}
                type="button"
                role="option"
                aria-selected={idx === activeIndex}
                className={`palette-item${idx === activeIndex ? " active" : ""}`}
                onMouseEnter={() => setActiveIndex(idx)}
                onClick={() => executeCommand(item)}
              >
                <span className="palette-item-group">{item.group}</span>
                <span className="palette-item-label">{item.label}</span>
                {item.shortcut && <kbd className="palette-kbd">{item.shortcut}</kbd>}
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}

export function BottomPanel({
  open,
  activeTab,
  projectId = null,
  onSelectTab,
  onClose,
  onResizeStart,
  onResetHeight,
  onAdjustHeight,
  jobs,
  workspaceReady,
  onNavigate,
  onChangeJob,
  agentAutoFollow = true,
  onToggleAutoFollow,
  onRunCliCommand,
}: {
  open: boolean;
  activeTab: BottomPanelTab;
  projectId?: string | null;
  onSelectTab: (tab: BottomPanelTab) => void;
  onClose: () => void;
  onResizeStart: (event: ReactMouseEvent<HTMLDivElement>) => void;
  onResetHeight: () => void;
  onAdjustHeight: (delta: number) => void;
  jobs: JobDetail[];
  workspaceReady: boolean;
  onNavigate: (route: "jobs" | "review" | "studio", query?: string) => void;
  onChangeJob: (jobId: string, op: "cancel" | "resume" | "retry") => void;
  agentAutoFollow?: boolean;
  onToggleAutoFollow?: () => void;
  onRunCliCommand?: (command: string, mode: "single" | "batch") => Promise<CliCommandRunResult>;
}) {
  const { t } = useI18n();
  const [entries, setEntries] = useState<OutputEntry[]>(getOutputEntries);
  const [cliEntries, setCliEntries] = useState<CliTerminalEntry[]>(getCliFeed);
  const [cliInput, setCliInput] = useState("");
  const [cliMode, setCliMode] = useState<"single" | "batch">("single");
  const [cliRunning, setCliRunning] = useState(false);
  const [cliHistory, setCliHistory] = useState<string[]>([]);
  const [historyCursor, setHistoryCursor] = useState(-1);
  const [outputChannel, setOutputChannel] = useState<string>("all");
  const [outputLevel, setOutputLevel] = useState<string>("all");
  const [outputQuery, setOutputQuery] = useState<string>("");
  const [studioRuns, setStudioRuns] = useState<StudioRun[]>([]);
  const [qaItems, setQaItems] = useState<ReviewSummary[]>([]);
  const [loadingSubtab, setLoadingSubtab] = useState(false);
  const cliFeedRef = useRef<HTMLDivElement | null>(null);
  const cliFeedEndRef = useRef<HTMLDivElement | null>(null);
  const cliInputRef = useRef<HTMLInputElement | null>(null);

  const outputChannels = useMemo(
    () => Array.from(new Set(entries.map((e) => e.source))).sort(),
    [entries],
  );
  const filteredEntries = useMemo(() => {
    const q = outputQuery.trim().toLowerCase();
    return entries.filter((entry) => {
      if (outputChannel !== "all" && entry.source !== outputChannel) return false;
      if (outputLevel !== "all" && entry.level !== outputLevel) return false;
      if (q && !`${entry.source} ${entry.message} ${entry.level}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [entries, outputChannel, outputLevel, outputQuery]);

  useEffect(() => {
    if (!open) return;
    const unsubscribeOutput = subscribeOutput(setEntries);
    const unsubscribeCliFeed = subscribeCliFeed(setCliEntries);
    setEntries(getOutputEntries());
    setCliEntries(getCliFeed());
    return () => { unsubscribeOutput(); unsubscribeCliFeed(); };
  }, [open]);

  useEffect(() => {
    if (open && activeTab === "terminal") {
      const feedEl = cliFeedRef.current;
      if (feedEl) {
        feedEl.scrollTop = feedEl.scrollHeight;
      }
    }
  }, [open, activeTab, cliEntries.length]);

  useEffect(() => {
    if (open && activeTab === "terminal") cliInputRef.current?.focus();
  }, [open, activeTab]);

  const executeCliCommand = useCallback(
    async (overrideCommand?: string, overrideMode?: "single" | "batch") => {
      const modeToRun = overrideMode ?? cliMode;
      const commandText = (overrideCommand ?? cliInput).trim();
      if (!commandText || cliRunning) return;
      setCliRunning(true);
      setHistoryCursor(-1);
      const sensitive = hasSensitiveCliText(commandText);
      if (!sensitive) {
        setCliHistory((prev) =>
          prev[0] === commandText ? prev : [commandText, ...prev].slice(0, 50),
        );
      }
      if (!overrideCommand && (modeToRun === "single" || sensitive)) {
        setCliInput("");
      }
      try {
        const runner =
          onRunCliCommand ??
          ((cmd: string, modeArg: "single" | "batch") =>
            desktopIpc.cliRunCommand(cmd, modeArg, agentAutoFollow));
        const res = await runner(commandText, modeToRun);
        appendCliFeed({
          source: "user",
          actor: "terminal",
          command: commandText,
          method: res.method,
          mode: modeToRun,
          ok: res.ok,
          durationMs: res.durationMs,
          output: res.output,
        });
      } catch (error) {
        appendCliFeed({
          source: "user",
          actor: "terminal",
          command: commandText,
          method: "cli",
          mode: modeToRun,
          ok: false,
          output: error instanceof Error ? error.message : String(error),
        });
      } finally {
        setCliRunning(false);
      }
    },
    [agentAutoFollow, cliInput, cliMode, cliRunning, onRunCliCommand],
  );

  const subtabSequence = useRef(0);
  const subtabFlight = useRef<Promise<void> | null>(null);
  const refreshActiveSubtab = useCallback(async function refreshActiveSubtab(): Promise<void> {
    const requestId = ++subtabSequence.current;
    if (!open || !workspaceReady || (activeTab !== "jobs" && activeTab !== "qa")) return;
    if (subtabFlight.current) {
      await subtabFlight.current;
      // Keep one trailing refresh so events during a request cannot be lost.
      if (requestId === subtabSequence.current) await refreshActiveSubtab();
      return;
    }
    const promise = (async () => {
      if (activeTab === "jobs") {
        setLoadingSubtab(true);
        try {
          const res = await desktopIpc.studioRunsList();
          if (requestId === subtabSequence.current) setStudioRuns(Array.isArray(res.runs) ? res.runs : []);
        } catch {
          if (requestId === subtabSequence.current) setStudioRuns([]);
        } finally {
          if (requestId === subtabSequence.current) setLoadingSubtab(false);
        }
      } else if (activeTab === "qa") {
        setLoadingSubtab(true);
        try {
          const res = await desktopIpc.listReviews("OPEN", "10", "");
          if (requestId === subtabSequence.current) setQaItems(Array.isArray(res.items) ? res.items : []);
        } catch {
          if (requestId === subtabSequence.current) setQaItems([]);
        } finally {
          if (requestId === subtabSequence.current) setLoadingSubtab(false);
        }
      }
    })();
    subtabFlight.current = promise;
    try { await promise; }
    finally { if (subtabFlight.current === promise) subtabFlight.current = null; }
  }, [open, activeTab, workspaceReady]);

  useEffect(() => {
    setLoadingSubtab(false);
    void refreshActiveSubtab();
    return () => { subtabSequence.current += 1; subtabFlight.current = null; };
  }, [refreshActiveSubtab]);

  useEffect(() => {
    if (!open || !workspaceReady || (activeTab !== "jobs" && activeTab !== "qa")) return;
    return subscribeRefreshScopes(activeTab === "qa" ? ["review", "workspace"] : ["jobs", "studio", "workspace"], () => { void refreshActiveSubtab(); });
  }, [open, workspaceReady, activeTab, refreshActiveSubtab]);

  useEffect(() => {
    if (!open || !workspaceReady || activeTab !== "jobs" || !("__TAURI_INTERNALS__" in window)) return;
    let active = true;
    let unlisten: (() => void) | undefined;
    void import("@tauri-apps/api/event").then(({ listen }) => listen("dataforge:studio-runs-changed", () => {
      if (active) void refreshActiveSubtab();
    })).then((dispose) => { if (active) unlisten = dispose; else dispose(); }).catch(() => undefined);
    return () => { active = false; unlisten?.(); };
  }, [open, workspaceReady, activeTab, refreshActiveSubtab]);

  const hasActiveRuns = studioRuns.some((run) => isActiveStudioStatus(run.status));
  useEffect(() => {
    if (!open || !workspaceReady || activeTab !== "jobs" || !hasActiveRuns) return;
    let active = true;
    let timer: number;
    const poll = async () => {
      await refreshActiveSubtab();
      if (active) timer = window.setTimeout(poll, 2500);
    };
    timer = window.setTimeout(poll, 2500);
    return () => { active = false; window.clearTimeout(timer); };
  }, [open, workspaceReady, activeTab, hasActiveRuns, refreshActiveSubtab]);

  const [clearAgent, setClearAgent] = useState(0);
  const [agentMounted, setAgentMounted] = useState(false);
  const agentVisible = open && activeTab === "agent";
  useEffect(() => {
    if (agentVisible) setAgentMounted(true);
  }, [agentVisible]);
  const shellReady = workspaceReady && "__TAURI_INTERNALS__" in window;
  const [preferShell, setPreferShell] = useState(true);
  const [shellWriter, setShellWriter] = useState<PtyWriter | null>(null);
  const [clearShell, setClearShell] = useState(0);
  const shellMode = shellReady && preferShell;
  const terminalVisible = open && activeTab === "terminal";
  const [terminalMounted, setTerminalMounted] = useState(false);
  useEffect(() => {
    if (terminalVisible && shellMode) setTerminalMounted(true);
  }, [terminalVisible, shellMode]);
  if (!open && !agentMounted && !terminalMounted) return null;

  const activeJobCount = jobs.filter((job) => job.state === "RUNNING" || job.state === "QUEUED").length;

  return (
    <section style={open ? undefined : { display: "none" }} className="bottom-panel" aria-label={t("panel.toggle")}>
      <div
        className="bottom-panel-sash"
        role="separator"
        aria-orientation="horizontal"
        aria-label={t("panel.resize")}
        tabIndex={0}
        onMouseDown={onResizeStart}
        onDoubleClick={onResetHeight}
        onKeyDown={(event) => {
          if (event.key === "ArrowUp") {
            event.preventDefault();
            onAdjustHeight(16);
          } else if (event.key === "ArrowDown") {
            event.preventDefault();
            onAdjustHeight(-16);
          }
        }}
      />
      <div className="bottom-panel-header">
        <div className="bottom-panel-tabs" role="tablist" aria-label={t("panel.toggle")}>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "output"}
            className={`bottom-panel-tab${activeTab === "output" ? " active" : ""}`}
            onClick={() => onSelectTab("output")}
          >
            {t("panel.tabOutput")}
            {entries.length > 0 && <span className="bottom-panel-count">{entries.length}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "jobs"}
            className={`bottom-panel-tab${activeTab === "jobs" ? " active" : ""}`}
            onClick={() => onSelectTab("jobs")}
          >
            {t("panel.tabJobs")}
            {activeJobCount > 0 && <span className="bottom-panel-count">{activeJobCount}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "qa"}
            className={`bottom-panel-tab${activeTab === "qa" ? " active" : ""}`}
            onClick={() => onSelectTab("qa")}
          >
            {t("panel.tabQa")}
            {qaItems.length > 0 && <span className="bottom-panel-count">{qaItems.length}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "terminal"}
            className={`bottom-panel-tab${activeTab === "terminal" ? " active" : ""}`}
            onClick={() => onSelectTab("terminal")}
          >
            {t("panel.terminal")}
            {cliEntries.length > 0 && <span className="bottom-panel-count">{cliEntries.length}</span>}
          </button>
          <button type="button" role="tab" aria-selected={activeTab === "agent"}
            className={`bottom-panel-tab${activeTab === "agent" ? " active" : ""}`}
            onClick={() => onSelectTab("agent")}>
            {t("panel.agentCli")}
          </button>
        </div>
        <div className="bottom-panel-actions">
          {activeTab === "output" ? (
            <button type="button" className="bottom-panel-btn" onClick={() => clearOutput()}>
              {t("panel.clear")}
            </button>
          ) : activeTab === "agent" ? (
            <button type="button" className="bottom-panel-btn" onClick={() => setClearAgent(n => n + 1)}>
              {t("terminal.clear")}
            </button>
          ) : activeTab === "terminal" ? (
            <button type="button" className="bottom-panel-btn" onClick={() => shellMode ? setClearShell(n => n + 1) : clearCliFeed()}>
              {t("terminal.clear")}
            </button>
          ) : (
            <button
              type="button"
              className="bottom-panel-btn"
              disabled={!workspaceReady || loadingSubtab}
              onClick={() => void refreshActiveSubtab()}
            >
              {t("panel.refresh")}
            </button>
          )}
          <button
            type="button"
            className="bottom-panel-btn"
            aria-label={t("panel.close")}
            onClick={onClose}
          >
            ×
          </button>
        </div>
      </div>

      <div className="bottom-panel-body" role="tabpanel">
        {activeTab === "output" && (
          entries.length === 0 ? (
            <div className="bottom-panel-empty">{t("panel.outputEmpty")}</div>
          ) : (
            <div className="output-panel-wrap">
              <div className="output-filter-bar">
                <select
                  aria-label={t("panel.filterChannelAll")}
                  value={outputChannel}
                  onChange={(e) => setOutputChannel(e.currentTarget.value)}
                >
                  <option value="all">{t("panel.filterChannelAll")}</option>
                  {outputChannels.map((ch) => (
                    <option key={ch} value={ch}>[{ch}]</option>
                  ))}
                </select>
                <select
                  aria-label={t("panel.filterLevelAll")}
                  value={outputLevel}
                  onChange={(e) => setOutputLevel(e.currentTarget.value)}
                >
                  <option value="all">{t("panel.filterLevelAll")}</option>
                  <option value="info">info</option>
                  <option value="success">success</option>
                  <option value="warn">warn</option>
                  <option value="error">error</option>
                </select>
                <input
                  type="search"
                  className="output-filter-input"
                  value={outputQuery}
                  placeholder={t("panel.searchOutput")}
                  aria-label={t("panel.searchOutput")}
                  onChange={(e) => setOutputQuery(e.currentTarget.value)}
                />
                <button
                  type="button"
                  className="bottom-panel-btn"
                  onClick={async () => {
                    const text = filteredEntries
                      .map((e) => `[${e.timestamp}] [${e.source}] ${e.message}`)
                      .join("\n");
                    try {
                      if (!navigator.clipboard?.writeText) return;
                      await navigator.clipboard.writeText(text);
                      pushToast({ kind: "info", title: t("panel.outputCopied") });
                    } catch { /* Clipboard access can be denied by the webview. */ }
                  }}
                >
                  {t("panel.copyOutput")}
                </button>
              </div>
              <div className="output-log-list">
                {filteredEntries.map((entry) => (
                  <div key={entry.id} className={`output-log-row output-level-${entry.level}`}>
                    <span className="output-log-time">[{entry.timestamp}]</span>
                    <span className="output-log-source">[{entry.source}]</span>
                    <span className="output-log-msg">{entry.message}</span>
                  </div>
                ))}
              </div>
            </div>
          )
        )}

        {activeTab === "jobs" && (
          !workspaceReady ? (
            <div className="bottom-panel-empty">{t("panel.needWorkspace")}</div>
          ) : (
            <div className="bottom-panel-list-wrap">
              {jobs.length === 0 && studioRuns.length === 0 ? (
                <div className="bottom-panel-empty">{t("panel.jobsEmpty")}</div>
              ) : (
                <>
                  {jobs.slice(0, 6).map((job) => (
                    <div key={job.jobId} className="bottom-panel-row">
                      <span className="bottom-panel-row-main">
                        <strong>{job.jobId}</strong>
                        <span>{job.state} · {job.counts.SUCCEEDED ?? 0}/{job.expectedTaskCount}</span>
                      </span>
                      <span className="bottom-panel-row-actions">
                        {job.canCancel && (
                          <button type="button" className="bottom-panel-btn" onClick={() => onChangeJob(job.jobId, "cancel")}>
                            {t("jobs.cancel")}
                          </button>
                        )}
                        {job.canRetry && (
                          <button type="button" className="bottom-panel-btn" onClick={() => onChangeJob(job.jobId, "retry")}>
                            {t("jobs.retry")}
                          </button>
                        )}
                      </span>
                    </div>
                  ))}
                  {studioRuns.length > 0 && (
                    <>
                      <div className="bottom-panel-subheading">{t("panel.studioRuns")}</div>
                      {studioRuns.slice(0, 4).map((run) => {
                        const isActive = isActiveStudioStatus(run.status);
                        return (
                          <div key={run.run_id} className="bottom-panel-row">
                            <span className="bottom-panel-row-main">
                              <strong>{run.kind}</strong>
                              <span>{run.status} · {run.run_id}</span>
                            </span>
                            <span className="bottom-panel-row-actions">
                              {isActive && (
                                <button
                                  type="button"
                                  className="bottom-panel-btn"
                                  onClick={() => {
                                    void desktopIpc.studioRunCancel(run.run_id).then(() => refreshActiveSubtab()).catch(() => undefined);
                                  }}
                                >
                                  {t("studio.cancelRun")}
                                </button>
                              )}
                              <button type="button" className="bottom-panel-btn" onClick={() => onNavigate("studio")}>
                                Studio
                              </button>
                            </span>
                          </div>
                        );
                      })}
                    </>
                  )}
                </>
              )}
            </div>
          )
        )}

        {activeTab === "qa" && (
          !workspaceReady ? (
            <div className="bottom-panel-empty">{t("panel.needWorkspace")}</div>
          ) : qaItems.length === 0 ? (
            <div className="bottom-panel-empty">
              <span>{t("panel.qaEmpty")}</span>
              <button type="button" className="bottom-panel-btn" onClick={() => onNavigate("review")}>
                {t("panel.qaOpenReview")}
              </button>
            </div>
          ) : (
            <div className="bottom-panel-list-wrap">
              {qaItems.map((item) => (
                <div key={item.reviewId} className="bottom-panel-row">
                  <span className="bottom-panel-row-main">
                    <strong>{item.qaStatus}</strong>
                    <span>{item.sourcePreview ?? item.reviewId}</span>
                  </span>
                  <button
                    type="button"
                    className="bottom-panel-btn"
                    onClick={() => onNavigate("review", `item=${encodeURIComponent(item.reviewId)}`)}
                  >
                    {t("panel.qaOpenReview")}
                  </button>
                </div>
              ))}
            </div>
          )
        )}

        {(agentMounted || agentVisible) && (
          <AgentCliTerminal visible={agentVisible} workspaceReady={workspaceReady}
            projectId={projectId} clearVersion={clearAgent} />
        )}
        {(terminalVisible || terminalMounted) && (
          <div className="cli-terminal" style={terminalVisible ? undefined : { display: "none" }}>
            <div className="cli-terminal-toolbar">
              <div className="cli-terminal-mode-group" role="group" aria-label={t("panel.terminal")}>
                {[true, false].map(shell => <button type="button" key={String(shell)}
                  className={`cli-mode-btn${shellMode === shell ? " is-active" : ""}`}
                  aria-pressed={shellMode === shell} disabled={shell && !shellReady}
                  onClick={() => setPreferShell(shell)}>
                  {t(shell ? "agentCli.terminalMode" : "agentCli.dforgeUi")}
                </button>)}
              </div>
              {!shellMode && <>
              <div className="cli-terminal-mode-group" role="group" aria-label="CLI Mode">
                <button
                  type="button"
                  className={`cli-mode-btn${cliMode === "single" ? " is-active" : ""}`}
                  aria-pressed={cliMode === "single"}
                  onClick={() => setCliMode("single")}
                >
                  {t("terminal.singleMode")}
                </button>
                <button
                  type="button"
                  className={`cli-mode-btn${cliMode === "batch" ? " is-active" : ""}`}
                  aria-pressed={cliMode === "batch"}
                  onClick={() => setCliMode("batch")}
                >
                  {t("terminal.batchMode")}
                </button>
              </div>
              {onToggleAutoFollow && (
                <button
                  type="button"
                  className={`cli-sync-pill${agentAutoFollow ? " is-on" : ""}`}
                  aria-pressed={agentAutoFollow}
                  onClick={onToggleAutoFollow}
                >
                  {agentAutoFollow ? t("terminal.syncOn") : t("terminal.syncOff")}
                </button>
              )}
              </>}
              <div className="cli-terminal-chips">
                {(shellMode ? ["st", "ds ls", "studio colab", "help"] : QUICK_CLI_CHIPS).map((chip) => (
                  <button
                    key={chip}
                    type="button"
                    className="cli-chip-btn"
                    disabled={shellMode ? !shellWriter : cliRunning}
                    onClick={() => shellMode ? shellWriter?.send(`dforge ${chip}\r`) : void executeCliCommand(chip, "single")}
                  >
                    {chip}
                  </button>
                ))}
              </div>
            </div>

            {shellReady && (terminalMounted || shellMode) && <WorkspacePtyTerminal engine="shell"
              visible={terminalVisible && shellMode} projectId={projectId} clearVersion={clearShell} onWriter={setShellWriter} />}
            {!shellMode && <>
            <div ref={cliFeedRef} className="cli-terminal-feed" role="log" aria-label={t("panel.terminal")}>
              {cliEntries.length === 0 ? (
                <div className="cli-terminal-empty">
                  <p>{t("terminal.empty")}</p>
                  <p className="cli-terminal-hint">{t("terminal.helpHint")}</p>
                </div>
              ) : (
                cliEntries.map((entry) => (
                  <div
                    key={entry.id}
                    className={`cli-terminal-entry is-${entry.source} ${entry.ok ? "is-ok" : "is-err"}`}
                  >
                    <div className="cli-entry-head">
                      <span className="cli-entry-time">{entry.timestamp}</span>
                      <span className="cli-entry-actor">{entry.actor}</span>
                      <code className="cli-entry-cmd">{entry.command}</code>
                      {entry.method && <span className="cli-entry-method">{entry.method}</span>}
                      {entry.durationMs !== undefined && (
                        <span className="cli-entry-dur">{entry.durationMs}ms</span>
                      )}
                      <span className={`cli-entry-status ${entry.ok ? "ok" : "err"}`}>
                        {entry.ok ? "OK" : "ERR"}
                      </span>
                    </div>
                    {entry.output && <pre className="cli-entry-output">{entry.output}</pre>}
                  </div>
                ))
              )}
              <div ref={cliFeedEndRef} />
            </div>

            <div className="cli-terminal-prompt-bar">
              <span className="cli-prompt-prefix" aria-hidden="true">dforge ❯</span>
              {cliMode === "single" ? (
                <input
                  ref={cliInputRef}
                  type="text"
                  className="cli-terminal-input"
                  aria-label={t("panel.terminal")}
                  placeholder={t("terminal.placeholder")}
                  value={cliInput}
                  disabled={cliRunning}
                  onChange={(e) => {
                    setCliInput(e.currentTarget.value);
                    setHistoryCursor(-1);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      void executeCliCommand();
                    } else if (e.key === "ArrowUp") {
                      if (cliHistory.length === 0) return;
                      e.preventDefault();
                      const nextIdx = Math.min(cliHistory.length - 1, historyCursor + 1);
                      setHistoryCursor(nextIdx);
                      setCliInput(cliHistory[nextIdx] ?? "");
                    } else if (e.key === "ArrowDown") {
                      if (historyCursor <= 0) {
                        setHistoryCursor(-1);
                        setCliInput("");
                        return;
                      }
                      e.preventDefault();
                      const nextIdx = historyCursor - 1;
                      setHistoryCursor(nextIdx);
                      setCliInput(cliHistory[nextIdx] ?? "");
                    } else if (e.key === "Tab") {
                      const typed = cliInput.trimStart();
                      if (!typed) return;
                      const match = CLI_COMPLETIONS.find(
                        (candidate) =>
                          candidate.startsWith(typed.toLowerCase()) &&
                          candidate !== typed.toLowerCase(),
                      );
                      if (match) {
                        e.preventDefault();
                        setCliInput(match);
                      }
                    }
                  }}
                />
              ) : (
                <textarea
                  className="cli-terminal-batch"
                  aria-label={t("terminal.batchMode")}
                  placeholder={t("terminal.batchPlaceholder")}
                  rows={3}
                  value={cliInput}
                  disabled={cliRunning}
                  onChange={(e) => setCliInput(e.currentTarget.value)}
                  onKeyDown={(e) => {
                    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                      e.preventDefault();
                      void executeCliCommand();
                    }
                  }}
                />
              )}
              <button
                type="button"
                className="primary-action cli-run-btn"
                disabled={cliRunning || !cliInput.trim()}
                onClick={() => void executeCliCommand()}
              >
                {cliRunning ? t("terminal.running") : t("terminal.run")}
              </button>
            </div>
            </>}
          </div>
        )}
      </div>
    </section>
  );
}

export function ToastViewport() {
  const { t } = useI18n();
  const [items, setItems] = useState<ToastItem[]>(getToasts);

  useEffect(() => subscribeToasts(setItems), []);

  if (items.length === 0) return null;

  return (
    <div className="toast-viewport" aria-label={t("toast.notifications")}>
      {items.map((item) => {
        const isAlert = item.kind === "error" || item.kind === "warning";
        return (
          <div
            key={item.id}
            className={`toast-card toast-${item.kind}`}
            role={isAlert ? "alert" : "status"}
          >
            <div className="toast-copy">
              <strong className="toast-title">{item.title}</strong>
              {item.detail && <span className="toast-detail">{item.detail}</span>}
            </div>
            <button
              type="button"
              className="toast-close"
              aria-label={t("toast.dismiss")}
              onClick={() => dismissToast(item.id)}
            >
              ×
            </button>
          </div>
        );
      })}
    </div>
  );
}
