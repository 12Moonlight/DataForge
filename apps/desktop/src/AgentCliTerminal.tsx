import { useEffect, useRef, useState } from "react";
import { desktopIpc, subscribeAgentVoiceEvents, type AgentVoiceEvent, subscribeAgentPtyEvents, subscribeResearchAgentEvents, type AgentModelOption, type PtyLaunchOptions, type Paper2ExecAgentEngine, type Paper2ExecAgentChatTurn } from "./desktopIpc";
import { useI18n } from "./i18n";

import type { Terminal, ITheme } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";

function terminalTheme(): ITheme {
  const style = getComputedStyle(document.documentElement);
  const css = (name: string) => style.getPropertyValue("--" + name).trim();
  const background = css("surface-recessed") || css("canvas") || "#10141c";
  const foreground = css("text-primary") || "#dce5f3";
  const accent = css("accent") || "#88baff";
  return {
    background, foreground, cursor: accent, selectionBackground: css("accent-soft") || "#34517c",
    black: css("text-secondary"), white: foreground, red: css("danger-strong"),
    green: css("success-strong"), yellow: css("warning-strong"), blue: accent,
    magenta: css("accent-strong") || accent, cyan: css("success-strong") || accent,
  };
}

export type PtyWriter = { send: (data: string) => void };

export function WorkspacePtyTerminal({ engine, projectId, visible, clearVersion, onWriter, model, effort, mode }: PtyLaunchOptions & {
  engine: string; projectId: string | null; visible: boolean; clearVersion: number;
  onWriter: (writer: PtyWriter | null) => void;
}) {
  const project = useRef(projectId);
  project.current = projectId;
  const host = useRef<HTMLDivElement>(null);
  const terminal = useRef<Terminal | null>(null);
  const [TerminalClass, setTerminalClass] = useState<typeof Terminal>();
  useEffect(() => {
    if (!visible || TerminalClass) return;
    void import("@xterm/xterm").then(module => setTerminalClass(() => module.Terminal))
      .catch(error => { if (host.current) host.current.textContent = String(error); });
  }, [visible, TerminalClass]);
  useEffect(() => {
    if (!TerminalClass || !host.current) return;
    const node = host.current;
    const id = crypto.randomUUID();
    const term = new TerminalClass({
      cursorBlink: true, scrollback: 5000, fontSize: 13,
      fontFamily: 'ui-monospace, "SF Mono", Menlo, Consolas, monospace',
      theme: terminalTheme(),
    });
    terminal.current = term;
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(node);
    const measure = () => { if (node.clientWidth && node.clientHeight) fit.fit(); };
    measure();
    let fitFrame = 0;
    let resizeTimer = 0;
    const observer = new ResizeObserver(() => {
      if (!fitFrame) fitFrame = requestAnimationFrame(() => { fitFrame = 0; measure(); });
    });
    observer.observe(node);
    let disposed = false;
    void (async () => {
      try {
        const { WebglAddon } = await import("@xterm/addon-webgl");
        if (disposed) return;
        const webgl = new WebglAddon();
        webgl.onContextLoss(() => webgl.dispose());
        term.loadAddon(webgl);
      } catch { /* Keep the default renderer on unsupported GPUs. */ }
    })();
    const refreshTheme = () => { term.options.theme = terminalTheme(); };
    const themes = new MutationObserver(refreshTheme);
    themes.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    const system = window.matchMedia?.("(prefers-color-scheme: dark)");
    system?.addEventListener?.("change", refreshTheme);
    const chunks: Uint8Array[] = [];
    let frame = 0;
    function flush() {
      frame = 0;
      if (!chunks.length) return;
      if (chunks.length === 1) return term.write(chunks.pop()!);
      const bytes = new Uint8Array(chunks.reduce((total, chunk) => total + chunk.length, 0));
      let offset = 0;
      for (const chunk of chunks) {
        bytes.set(chunk, offset);
        offset += chunk.length;
      }
      chunks.length = 0;
      term.write(bytes);
    }
    let live = false;
    let exited = false;
    let unsubscribe: (() => void) | undefined;
    const report = (error: unknown) => {
      if (!disposed) term.writeln("\r\n" + String((error as Error)?.message ?? error));
    };
    const kill = () => void desktopIpc.researchAgentPtyKill(id).catch(report);
    let input = Promise.resolve();
    function send(data: string) {
      if (!live) return;
      input = input.then(() => live ? desktopIpc.researchAgentPtyWrite(id, data) : undefined).catch(report);
    }
    term.onData(send);
    term.onResize(({ cols, rows }) => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        if (live) void desktopIpc.researchAgentPtyResize(id, cols, rows).catch(report);
      }, 50);
    });
    async function start() {
      const stop = await subscribeAgentPtyEvents(event => {
        if (disposed || event.session_id !== id) return;
        if (event.kind === "data") {
          chunks.push(Uint8Array.from(atob(event.data_b64), char => char.charCodeAt(0)));
          if (!frame) frame = requestAnimationFrame(flush);
        } else {
          cancelAnimationFrame(frame);
          flush();
          exited = true;
          live = false;
          onWriter(null);
          term.writeln("\r\n[Exit " + (event.exit_code ?? "?") + "]");
        }
      });
      if (disposed) return stop();
      unsubscribe = stop;
      const { cols, rows } = term;
      const options = model || effort || mode ? { model, effort, mode } : undefined;
      await desktopIpc.researchAgentPtyStart(id, engine, cols, rows, project.current, options);
      if (exited) return;
      if (disposed) return kill();
      live = true;
      onWriter({ send });
      if (cols !== term.cols || rows !== term.rows)
        void desktopIpc.researchAgentPtyResize(id, term.cols, term.rows).catch(report);
      term.focus();
    }
    void start().catch(report);
    return () => {
      disposed = true;
      unsubscribe?.();
      observer.disconnect();
      themes.disconnect();
      system?.removeEventListener?.("change", refreshTheme);
      cancelAnimationFrame(frame);
      cancelAnimationFrame(fitFrame);
      window.clearTimeout(resizeTimer);
      if (live) kill();
      live = false;
      onWriter(null);
      terminal.current = null;
      term.dispose();
    };
  }, [TerminalClass, engine, model, effort, mode, onWriter]);
  useEffect(() => { terminal.current?.clear(); }, [clearVersion]);
  useEffect(() => { if (visible) terminal.current?.focus(); }, [visible]);
  return <div className="agent-pty" style={{ display: visible ? undefined : "none", background: "var(--surface-recessed, var(--canvas))" }} ref={host} />;
}

type Engine = Paper2ExecAgentEngine & { local?: { ownerEpoch: number; snapshotId: string } };
type Step = { phase: string; text: string };
type Line = { runId: string; steps?: Step[]; installing?: boolean; url?: string; stream?: string; kind: "user" | "assistant" | "notice" | "error" | "activity"; text: string; scope: string };
type Run = { installing?: string; id: string; projectId: string | null; scope: string; reply: string; cancel: () => Promise<unknown> };
type Props = { visible: boolean; workspaceReady: boolean; projectId: string | null; clearVersion: number };

export function AgentCliTerminal({ visible, workspaceReady, projectId, clearVersion }: Props) {
  const { t, language } = useI18n();
  const [engines, setEngines] = useState<Engine[]>([]);
  const [selected, setSelected] = useState("");
  const [restart, setRestart] = useState(0);
  const [writer, setWriter] = useState<PtyWriter | null>(null);
  const [models, setModels] = useState<AgentModelOption[]>([]);
  const [launch, setLaunch] = useState<PtyLaunchOptions>({});
  const project = useRef(projectId);
  project.current = projectId;
  const [lines, setLines] = useState<Line[]>([]);
  const [input, setInput] = useState("");
  const [offset, setOffset] = useState(0);
  const [running, setRunning] = useState(false);
  const [showInstall, setShowInstall] = useState(false);
  const [discoveryVersion, refreshEngines] = useState(0);
  const current = useRef<Run | null>(null);
  const feed = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const ready = workspaceReady && "__TAURI_INTERNALS__" in window;
  const engine = engines.find(item => item.id === selected);
  const missing = engines.filter(item => !item.available && item.install_supported !== false &&
    ["agy", "codex", "claude", "gemini"].includes(item.id));
  const scope = JSON.stringify([projectId, selected, engine?.local?.snapshotId]);

  useEffect(() => {
    if (!visible || !ready || running) return;
    let active = true;
    async function discover() {
      const options: Engine[] = [];
      try {
        const response = await desktopIpc.researchAgentEngines();
        options.push(...response.engines.filter(item => item.kind === "cli"));
      } catch { /* Local AI can still be available. */ }
      try {
        const { loaded, snapshotId, model, ownerEpoch } = await desktopIpc.localServeStatus();
        if (loaded && snapshotId) options.push({
          id: "local_ai", available: true, kind: "local_ai", label: `Local AI · ${model || snapshotId}`, local: { ownerEpoch, snapshotId },
        });
      } catch { /* CLI engines work independently. */ }
      options.push({ id: "shell", label: t("agentCli.shell"), kind: "cli", available: true });
      if (!active) return;
      setEngines(options);
      setSelected(previous => {
        return options.find(item => item.id === previous)?.id ??
          options.find(item => item.available)?.id ?? options[0]?.id ?? "";
      });
    }
    void discover();
    return () => { active = false; };
  }, [visible, ready, running, discoveryVersion, t]);

  useEffect(() => {
    setLines([]);
    setOffset(0);
    if (current.current) current.current.reply = "";
  }, [clearVersion]);
  useEffect(() => { setOffset(0); }, [scope]);
  useEffect(() => { if (visible && !running) field.current?.focus(); }, [visible, running, selected]);
  useEffect(() => { if (feed.current) feed.current.scrollTop = feed.current.scrollHeight; }, [lines, visible]);

  function append(run: Run, kind: Line["kind"], text: string) {
    setLines(prev => [...prev.slice(-499), { runId: run.id, scope: run.scope, kind, text }]);
  }

  function activity(run: Run, phase: string, text: string) {
    setLines(prev => {
      const index = prev.findIndex(line => line.runId === run.id && line.kind === "activity");
      const steps = prev[index]?.steps ?? [];
      const last = steps[steps.length - 1];
      const command = text.split("\n", 1)[0].replace(/ \(exit -?\d+\)$/, "");
      const completed = phase === "command" && command.startsWith("$ ") &&
        last?.phase === phase && last.text === command && text !== command;
      const line: Line = {
        runId: run.id, scope: run.scope, kind: "activity", text: "", installing: !!run.installing,
        steps: [...(completed ? steps.slice(0, -1) : steps), { phase, text }],
      };
      if (index >= 0) return prev.map((item, i) => i === index ? line : item);
      const reply = prev.findIndex(item => item.runId === run.id && item.kind === "assistant");
      if (reply < 0) return [...prev.slice(-499), line];
      return [...prev.slice(0, reply), line, ...prev.slice(reply)].slice(-500);
    });
  }

  function delta(run: Run, text: string) {
    run.reply += text;
    const line: Line = { runId: run.id, kind: "assistant", scope: run.scope, stream: run.id, text: run.reply };
    setLines(prev => {
      const index = prev.findIndex(item => item.stream === run.id);
      return index < 0 ? [...prev.slice(-499), line] : prev.map((item, i) => i === index ? line : item);
    });
  }

  async function install(item: Engine) {
    if (!ready || current.current) return;
    const id = crypto.randomUUID();
    const run: Run = { id, projectId, scope: "install", installing: item.id, reply: "", cancel: () => desktopIpc.researchAgentCancel(id) };
    current.current = run;
    setRunning(true);
    setShowInstall(false);
    append(run, "notice", t("agentCli.install") + " " + item.label);
    try {
      const result = await desktopIpc.researchAgentInstall(id, item.id);
      if (current.current !== run || result.started) return;
      setLines(prev => [...prev.slice(-499), {
        runId: id, scope: run.scope, kind: "notice", text: result.message ?? "", url: result.open_url ?? undefined,
      }]);
      current.current = null;
      setRunning(false);
    } catch (error) {
      finish(run, error instanceof Error ? error.message : String(error));
    }
  }

  function finish(run: Run, error?: string, cancelled = false) {
    if (current.current !== run) return;
    if (cancelled) append(run, "notice", t("agentCli.cancelled"));
    else if (error) append(run, "error", error);
    else if (run.installing || !run.reply) append(run, "notice", t("agentCli.done"));
    current.current = null;
    setRunning(false);
  }

  useEffect(() => {
    if (!ready) return;
    return subscribeResearchAgentEvents(event => {
      const run = current.current;
      if (!run || run.id !== event.run_id) return;
      if (event.kind === "log" && event.text) {
        activity(run, event.phase || "stdout", event.text);
      } else if (event.kind === "delta" && event.text) {
        delta(run, event.text);
      } else if (event.kind === "message" && event.text) {
        run.reply += (run.reply ? "\n\n" : "") + event.text;
        append(run, "assistant", event.text);
      } else if (event.kind === "done" || event.kind === "cancelled") {
        if (run.installing && event.kind === "done" && event.ok) {
          setLaunch({});
          setSelected(run.installing);
          refreshEngines(version => version + 1);
        }
        if (event.final_text && event.final_text !== run.reply) {
          append(run, "assistant", event.final_text);
          run.reply = event.final_text;
        }
        finish(run, event.error || (event.ok === false ? `Exit ${event.exit_code ?? "?"}` : undefined),
          event.kind === "cancelled");
      }
    });
  }, [ready, t]);

  async function send(text: string) {
    const prompt = text.trim();
    if (!ready || !engine?.available || !prompt || current.current) return;
    const id = crypto.randomUUID();
    const run: Run = { id, projectId, scope, reply: "", cancel: () => desktopIpc.researchAgentCancel(id) };
    current.current = run;
    setRunning(true);
    setInput("");
    setOffset(0);
    append(run, "user", prompt);
    const history: Paper2ExecAgentChatTurn[] = lines.flatMap<Paper2ExecAgentChatTurn>(line =>
      line.scope === scope && (line.kind === "user" || line.kind === "assistant")
        ? [{ role: line.kind, content: line.text }] : []).slice(-6);
    try {
      if (!engine.local) return;
      const { ownerEpoch, snapshotId } = engine.local;
      const attemptId = Date.now();
      run.cancel = () => desktopIpc.localServeChatCancel(ownerEpoch, attemptId);
      const context = projectId ? `Paper2Exec: ${projectId}. Never approve bundles. Leave them at awaiting_human_approval.\n` : "";
      const recent = history.map(turn => `${turn.role}: ${turn.content.slice(0, 1200)}\n`).join("");
      let receipt = -1;
      const outcome = await desktopIpc.localServeChatSend({
        ownerEpoch, snapshotId, attemptId, prompt: context + recent + (recent ? "user: " : "") + prompt,
      }, event => {
        if (current.current !== run || event.epoch !== ownerEpoch || event.attempt !== attemptId ||
            event.type !== "snapshot" || event.view.kind !== "delta") return;
        const { last_delta, receipt: next } = event.view;
        if (next === null || next <= receipt || !last_delta) return;
        receipt = next;
        delta(run, last_delta);
      });
      finish(run, !outcome.completed && !outcome.cancelled ? t("agentCli.interrupted") : undefined, outcome.cancelled);
    } catch (error) {
      finish(run, error instanceof Error ? error.message : String(error));
    }
  }

  const [voiceOpen, setVoiceOpen] = useState(false);
  const [voiceLocale, setVoiceLocale] = useState(language === "vi" ? "vi-VN" : "en-US");
  const [voiceRecording, setVoiceRecording] = useState(false);
  const [voiceText, setVoiceText] = useState("");
  const [voiceError, setVoiceError] = useState("");
  const endVoice = useRef<((cancel: boolean) => void) | null>(null);

  useEffect(() => () => endVoice.current?.(true), []);
  useEffect(() => {
    if (!visible) endVoice.current?.(false);
  }, [visible]);

  async function recordVoice(locale: string, prefix: string) {
    endVoice.current?.(true);
    setVoiceRecording(true);
    setVoiceError("");
    let unsubscribe: (() => void) | undefined;
    let stop: ((cancel: boolean) => void) | undefined;
    function finish(cancel: boolean) {
      if (endVoice.current !== finish) return;
      endVoice.current = null;
      unsubscribe?.();
      setVoiceRecording(false);
      stop?.(cancel);
    }
    endVoice.current = finish;
    function receive({ kind, text }: AgentVoiceEvent) {
      if (endVoice.current !== finish || kind === "listening") return;
      if ((kind === "partial" || kind === "final") && text) {
        setVoiceText([prefix.trim(), text].filter(Boolean).join(" "));
      }
      if (kind === "partial") return;
      if (kind === "error") setVoiceError(text || t("agentCli.voiceError"));
      stop = undefined;
      finish(false);
    }
    if ("__TAURI_INTERNALS__" in window) {
      try {
        unsubscribe = await subscribeAgentVoiceEvents(receive);
        if (endVoice.current !== finish) return unsubscribe();
        stop = cancel => {
          const action = cancel ? desktopIpc.researchAgentVoiceCancel() : desktopIpc.researchAgentVoiceStop();
          void action.catch(() => setVoiceError(t("agentCli.voiceError")));
        };
        await desktopIpc.researchAgentVoiceStart(locale);
        return;
      } catch (err) {
        if (endVoice.current !== finish) return;
        unsubscribe?.();
        unsubscribe = undefined;
        stop = undefined;
        const error = err as { code?: string; summary?: string };
        if (error?.code !== "voice_unsupported") return receive({ kind: "error", text: error?.summary });
      }
    }
    type Speech = new () => {
      lang: string;
      interimResults: boolean;
      onresult: (event: { results: SpeechRecognitionResultList }) => void;
      onerror: () => void;
      onend: () => void;
      start(): void;
      stop(): void;
      abort(): void;
    };
    const browser = window as Window & { SpeechRecognition?: Speech; webkitSpeechRecognition?: Speech };
    const Recognition = browser.SpeechRecognition ?? browser.webkitSpeechRecognition;
    if (!Recognition) return receive({ kind: "error", text: t("agentCli.voiceUnsupported") });
    try {
      const speech = new Recognition();
      speech.lang = locale;
      speech.interimResults = true;
      speech.onresult = event => receive({
        kind: "partial", text: Array.from(event.results, result => result[0].transcript).join(" "),
      });
      speech.onerror = () => receive({ kind: "error" });
      speech.onend = () => receive({ kind: "stopped" });
      stop = cancel => cancel ? speech.abort() : speech.stop();
      speech.start();
    } catch {
      receive({ kind: "error" });
    }
  }

  function closeVoice(cancel: boolean) {
    endVoice.current?.(cancel);
    setVoiceOpen(false);
    setVoiceText("");
  }

  const local = selected === "local_ai";
  const canSendVoice = !!voiceText.trim() && (local ? ready && engine?.available && !running : !!writer);
  function sendVoice() {
    if (!canSendVoice) return;
    closeVoice(false);
    if (local) void send(voiceText.trim());
    else writer?.send(voiceText.trim() + "\r");
  }
  const cli = ready && engine?.available && !local && selected !== "shell";
  useEffect(() => {
    setModels([]);
    if (!cli) return;
    let active = true;
    void desktopIpc.researchAgentModels(selected).then(items => {
      if (active) setModels(items);
    }).catch(() => { /* /model still works without discovery. */ });
    return () => { active = false; };
  }, [selected, cli]);

  function launchSelect(key: keyof PtyLaunchOptions, values: string[]) {
    const label = t(key === "effort" ? "agentCli.effort" : key === "mode" ? "agentCli.mode" : "agentCli.model");
    return <select aria-label={label} disabled={running} value={launch[key] ?? ""} style={{ maxWidth: "16ch" }}
      onChange={event => setLaunch({ ...launch, [key]: event.target.value || undefined })}>
      <option value="">{label} · {t("agentCli.default")}</option>
      {values.map((value, index) => <option key={value} value={value}>
        {key === "model" && models[index].label !== value ? models[index].label + " · " + value : value}
      </option>)}
    </select>;
  }
  const actions = selected === "gemini" ? ["/model", "/stats", "/clear"] :
    selected === "claude" ? ["/model", "/compact", "/clear"] :
    ["/model", selected === "codex" ? "/permissions" : "/compact"];
  function quickPrompt(label: string) {
    const prompt = label + ". Paper2Exec: " + project.current +
      ". Use DATAFORGE_CLI and DATAFORGE_WORKSPACE to inspect the project first. Leave bundles awaiting_human_approval.";
    if (local) void send(prompt);
    else if (selected === "shell") writer?.send("echo '" + prompt.replaceAll("'", "") + "'\r");
    else writer?.send(prompt + "\r");
  }
  const contextId = current.current ? current.current.projectId : projectId;
  return <div className="cli-terminal agent-cli" style={visible ? undefined : { display: "none" }}>
    <div className="cli-terminal-toolbar">
      <select aria-label={t("agentCli.engine")} value={selected} disabled={running || !ready || !engine}
        onChange={event => { setLaunch({}); setSelected(event.target.value); }}>
        {engines.map(item => <option key={item.id} value={item.id}>{item.label}{!item.available && " (" + t("agentCli.missing") + ")"}</option>)}
      </select>
      {cli && <>
        {models.length > 0 && launchSelect("model", models.map(item => item.id))}
        {(selected === "agy" || selected === "codex") && <>
          {launchSelect("effort", selected === "agy" ? ["low", "medium", "high", "xhigh", "max"] : ["low", "medium", "high"])}
          {launchSelect("mode", selected === "agy" ? ["auto", "accept-edits", "plan"] : ["workspace-write", "read-only"])}
        </>}
        {actions.map(action => <button type="button" className="cli-chip-btn" key={action} disabled={!writer}
          onClick={() => writer?.send(action + "\r")}>{action === "/model" ? t("agentCli.openModelPicker") : action}</button>)}
      </>}
      {!local && engine?.available && <button type="button" className="cli-chip-btn" disabled={!writer}
        onClick={() => writer?.send("\x03")}>{t("agentCli.ctrlC")}</button>}
      {!local && <button type="button" className="cli-chip-btn" disabled={!ready || !engine?.available || running}
        onClick={() => setRestart(value => value + 1)}>{t("agentCli.restart")}</button>}
      {engine && missing.includes(engine) && <button type="button" className="primary-action agent-install"
        disabled={running} title={engine.install_hint} onClick={() => void install(engine)}>
        {t("agentCli.install")} {engine.label}
      </button>}
      {!local && running && <button type="button" onClick={() => void current.current?.cancel()}>{t("ai.stop")}</button>}
      {missing.length > 0 && <button type="button" className="cli-chip-btn" aria-expanded={showInstall}
        disabled={running} onClick={() => setShowInstall(value => !value)}>{t("agentCli.installAll")}</button>}
      <button type="button" className={voiceRecording ? "agent-voice-btn is-recording" : "agent-voice-btn"} aria-pressed={voiceOpen} onClick={() => {
        if (voiceOpen) return closeVoice(true);
        setVoiceOpen(true);
        setVoiceText("");
        void recordVoice(voiceLocale, "");
      }}>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
          <rect x="9" y="2" width="6" height="13" rx="3" />
          <path d="M5 11a7 7 0 0 0 14 0M12 18v4M9 22h6" />
        </svg> {t("agentCli.voice")}
      </button>
      <span className="agent-context">{contextId ? `Paper2Exec: ${contextId}` : t("ai.workspace")}</span>
      {contextId && [t("agentCli.sendContext"), t("agentCli.analyze"), t("agentCli.compile"), t("agentCli.fix")].map(label =>
        <button key={label} type="button" className="cli-chip-btn" disabled={!ready || !engine?.available || running || (!local && !writer)}
          onClick={() => quickPrompt(label)}>{label}</button>)}
    </div>
    {voiceOpen && <div className="agent-voice-bar">
      <span className="agent-voice-dot" data-recording={voiceRecording ? "true" : "false"} />
      <input autoFocus className="agent-voice-input" value={voiceText} aria-label={t("agentCli.voicePlaceholder")}
        placeholder={t(voiceRecording ? "agentCli.voiceListening" : "agentCli.voicePlaceholder")}
        onChange={event => { endVoice.current?.(false); setVoiceText(event.target.value); }}
        onKeyDown={event => {
          if (event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); sendVoice(); }
        }} />
      <button type="button" title={t("agentCli.voiceLanguage")} onClick={() => {
        const locale = voiceLocale === "vi-VN" ? "en-US" : "vi-VN";
        setVoiceLocale(locale);
        if (voiceRecording) void recordVoice(locale, voiceText);
      }}>{voiceLocale === "vi-VN" ? "VI" : "EN"}</button>
      <button type="button" onClick={() => voiceRecording ? endVoice.current?.(false) : void recordVoice(voiceLocale, voiceText)}>
        {t(voiceRecording ? "agentCli.voiceStop" : "agentCli.voiceRecord")}
      </button>
      <button type="button" className="primary-action" disabled={!canSendVoice} onClick={sendVoice}>{t("agentCli.voiceSend")}</button>
      <button type="button" aria-label={t("agentCli.voiceCancel")} onClick={() => closeVoice(true)}>×</button>
      <span className={voiceError ? "agent-voice-error" : undefined} aria-live="polite">{voiceError}</span>
    </div>}
    {showInstall && missing.length > 0 && <div className="agent-install-strip">
      {missing.map(item => <button key={item.id} type="button" className="cli-chip-btn" disabled={running}
        onClick={() => void install(item)}>
        <strong>{t("agentCli.install")} {item.label}</strong> · {item.vendor ?? item.id}
        <code>{item.install_hint}</code>
      </button>)}
    </div>}
    {!local && ready && engine?.available && <WorkspacePtyTerminal {...launch} key={JSON.stringify([selected, launch.model, launch.effort, launch.mode, restart])}
      engine={selected} visible={visible} projectId={projectId} clearVersion={clearVersion} onWriter={setWriter} />}
    {(local || !ready || !engine?.available || lines.some(line => line.scope === "install")) &&
    <div className="cli-terminal-feed" ref={feed} role="log" aria-label={t("panel.agentCli")}>
      {(!ready || !engine) && <div className="cli-terminal-empty">{t("agentCli.empty")}</div>}
      {lines.filter(line => line.scope === "install" || (local && line.scope === scope)).map((line, index) => {
        if (line.steps) {
          const active = current.current?.id === line.runId;
          const count = line.steps.length;
          const latest = line.steps[count - 1];
          const step = ["command", "reasoning", "install"].includes(latest.phase)
            ? latest.text.split("\n", 1)[0].slice(0, 90) : latest.phase;
          return <details key={line.runId} className="agent-activity-group" open={line.installing && active}>
            <summary>{active
              ? t(count === 1 ? "agentCli.workingOne" : "agentCli.working", { count, step })
              : t(count === 1 ? "agentCli.activityOne" : "agentCli.activitySummary", { count })}</summary>
            {line.steps.map((item, i) => <div key={i}>
              {(item.phase !== "command" || !item.text.startsWith("$ ")) && "[" + item.phase + "] "}{item.text}
            </div>)}
          </details>;
        }
        return <div key={line.runId + index}
          className={`cli-terminal-entry ${line.kind === "error" ? "is-err" : line.kind === "assistant" ? "is-agent" : ""}`}>
          {line.kind === "user" ? "> " : ""}{line.text}
          {line.url && <a href={line.url} target="_blank" rel="noopener noreferrer"> {t("agentCli.download")} ↗</a>}
        </div>;
      })}
    </div>}
    {local && <div className="cli-terminal-prompt-bar">
      <span className="cli-prompt-prefix">agent &gt;</span>
      <input className="cli-terminal-input" ref={field} aria-label={t("panel.agentCli")} value={input}
        disabled={!ready || !engine?.available || running} onChange={event => { setInput(event.target.value); setOffset(0); }}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Enter") { event.preventDefault(); void send(input); }
          if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
          event.preventDefault();
          const prompts = lines.filter(line => line.scope === scope && line.kind === "user");
          const next = Math.max(0, Math.min(prompts.length, offset + (event.key === "ArrowUp" ? 1 : -1)));
          setOffset(next);
          setInput(prompts[prompts.length - next]?.text ?? "");
        }} />
      <button type="button" className="primary-action cli-run-btn" disabled={!running && (!ready || !engine?.available || !input.trim())}
        onClick={() => {
          const run = current.current;
          if (run) void run.cancel().catch(error => activity(run, "stderr", String(error)));
          else void send(input);
        }}>{t(running ? "ai.stop" : "ai.send")}</button>
    </div>}
  </div>;
}
