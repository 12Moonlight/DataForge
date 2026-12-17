import { useCallback, useEffect, useRef, useState } from "react";
import { desktopIpc, type LocalRuntimeStatus } from "./desktopIpc";
import { useI18n } from "./i18n";

const copy = {
  en: {
    unavailable: "Optional engine not installed or not enabled in this build.",
    stopped: "Stopped",
    loading: "Starting…",
    ready: "Ready",
    failed: "Engine check failed",
    retry: "Status unavailable. Retrying…",
    start: "Start engine check",
    stop: "Stop engine",
    note: "Uses only the approved diagnostic model. Stops automatically after 5 minutes.",
  },
  vi: {
    unavailable: "Chưa cài bộ chạy tùy chọn hoặc phiên bản này chưa bật tính năng.",
    stopped: "Đã dừng",
    loading: "Đang khởi động…",
    ready: "Sẵn sàng",
    failed: "Không kiểm tra được bộ chạy",
    retry: "Chưa đọc được trạng thái. Đang thử lại…",
    start: "Kiểm tra bộ chạy",
    stop: "Dừng bộ chạy",
    note: "Chỉ dùng model kiểm thử đã duyệt. Tự dừng sau 5 phút.",
  },
};

export function LocalEngineCheck() {
  const { language } = useI18n();
  const labels = copy[language];
  const [engine, setEngine] = useState<LocalRuntimeStatus>();
  const [retrying, setRetrying] = useState(false);
  const [stopping, setStopping] = useState(false);
  const sequence = useRef(0);
  const pending = useRef<"status" | "start" | "stop" | null>(null);
  const control = useCallback(async (action: "status" | "start" | "stop") => {
    // De-duplicate activations before React commits the disabled button.
    // A distinct Stop can still supersede an in-flight Start.
    if (pending.current === action || (action === "status" && pending.current !== null)) return;
    const id = ++sequence.current;
    pending.current = action;
    if (action === "start") setEngine({ phase: "loading" });
    if (action === "stop") setStopping(true);
    try {
      const next = await desktopIpc.localRuntimeControl(action);
      if (id !== sequence.current) return;
      if (!next?.phase) throw new Error("No runtime status");
      setEngine(next);
      setRetrying(false);
    } catch {
      if (id !== sequence.current) return;
      // A failed IPC request does not mean the child stopped. Retain Stop and
      // keep polling until the native host confirms a terminal state.
      // First poll after reopening can fail while the native runtime is still active.
      setRetrying(true);
    } finally {
      if (id === sequence.current) {
        pending.current = null;
        if (action === "stop") setStopping(false);
      }
    }
  }, []);

  useEffect(() => {
    void control("status");
    return () => { sequence.current++; pending.current = null; };
  }, [control]);
  const active = engine?.phase === "ready" || engine?.phase === "loading";
  useEffect(() => {
    if (!active && !retrying) return;
    const timer = window.setInterval(() => void control("status"), 1000);
    return () => window.clearInterval(timer);
  }, [active, control, retrying]);

  if (!engine) return retrying ? <span role="status">{labels.retry}</span> : null;
  return (
    <div className="hf-card-row">
      <div className="hf-card-copy">
        <div role="status">llama-server {engine.build} · {labels[engine.phase]}</div>
        {retrying && active && <span role="status">{labels.retry}</span>}
        {engine.reason && <code>{engine.reason}</code>}
        {engine.phase !== "unavailable" && <div className="d5-subcopy">{labels.note}</div>}
      </div>
      {engine.phase !== "unavailable" && (
        <button type="button" className="secondary-action" disabled={stopping} aria-busy={stopping || undefined}
          onClick={() => void control(active ? "stop" : "start")}>
          {active ? labels.stop : labels.start}
        </button>
      )}
    </div>
  );
}
