import { useState } from "react";
import {
  desktopIpc,
  type StudioColabStatus,
  type StudioKaggleAcceleratorSpec,
  type StudioKaggleProbeResult,
  type StudioKaggleStatusSummary,
} from "../desktopIpc";
import { ConfirmActionButton } from "../ConfirmActionButton";

type KaggleConfigProps = {
  kaggle?: StudioKaggleStatusSummary;
  busy?: boolean;
  onUpdated: (status: StudioColabStatus) => void;
  onError: (msg: string) => void;
};

export function KaggleConfig({ kaggle, busy, onUpdated, onError }: KaggleConfigProps) {
  const [username, setUsername] = useState(kaggle?.username ?? "");
  const [defaultSpec, setDefaultSpec] = useState<StudioKaggleAcceleratorSpec>(kaggle?.default_spec ?? "gpu_t4_x2");
  const [datasetSlug, setDatasetSlug] = useState(kaggle?.dataset_slug ?? "dataforge-studio-stage");
  const [kernelSlug, setKernelSlug] = useState(kaggle?.kernel_slug ?? "dataforge-studio-runner");
  const [enableInternet, setEnableInternet] = useState(kaggle?.enable_internet ?? true);
  const [wallClockMinutes, setWallClockMinutes] = useState(
    Math.round((kaggle?.max_wall_clock_seconds ?? 40500) / 60),
  );
  const [secretInput, setSecretInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<StudioKaggleProbeResult | null>(null);
  const [hasCreds, setHasCreds] = useState(Boolean(kaggle?.has_credentials));

  async function handleSave() {
    setSaving(true);
    try {
      if (secretInput.trim()) {
        await desktopIpc.secretsSet("kaggle_credentials", secretInput.trim());
        setSecretInput("");
        setHasCreds(true);
      }
      const status = await desktopIpc.studioKaggleConfigure({
        username: username.trim(),
        defaultSpec,
        datasetSlug: datasetSlug.trim(),
        kernelSlug: kernelSlug.trim(),
        enableInternet,
        maxWallClockSeconds: Math.max(600, Math.min(42300, Math.round(wallClockMinutes * 60))),
      });
      onUpdated(status);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function handleProbe() {
    setProbing(true);
    try {
      const res = await desktopIpc.studioKaggleProbe();
      setProbeResult(res);
      setHasCreds(res.has_credentials);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setProbing(false);
    }
  }

  async function handleDeleteSecret() {
    setSaving(true);
    try {
      await desktopIpc.secretsDelete("kaggle_credentials");
      setHasCreds(false);
      setProbeResult(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  const disabled = Boolean(busy || saving || probing);

  return (
    <section className="colab-setup-surface" data-testid="kaggle-setup-surface" aria-label="Kaggle Cloud GPU configuration">
      <div className="colab-setup-header">
        <strong>Kaggle Cloud GPU (Batch · Private)</strong>
        <span className={`badge${hasCreds && username.trim() ? " is-ok" : ""}`}>
          {hasCreds && username.trim() ? "Keyring Ready" : "Setup Required"}
        </span>
      </div>
      <p className="field-hint">
        Official Kaggle REST API only. Private datasets &amp; kernels are enforced fail-closed.
        Credentials stay in your OS Keyring — never written to config JSON or pushed scripts.
      </p>
      <div className="form-grid-2">
        <label className="field-label">
          <span>Kaggle username</span>
          <input
            type="text"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="your-kaggle-username"
            disabled={disabled}
            data-testid="kaggle-username-input"
          />
        </label>
        <label className="field-label">
          <span>Default GPU</span>
          <select
            value={defaultSpec}
            onChange={(e) => setDefaultSpec(e.target.value as StudioKaggleAcceleratorSpec)}
            disabled={disabled}
            data-testid="kaggle-spec-select"
          >
            <option value="gpu_t4_x2">GPU T4 ×2 (14.5 GB usable / GPU · single-GPU pin)</option>
            <option value="gpu_p100">GPU P100 (16 GB · Transformers + PEFT)</option>
          </select>
        </label>
        <label className="field-label">
          <span>Private dataset slug</span>
          <input
            type="text"
            value={datasetSlug}
            onChange={(e) => setDatasetSlug(e.target.value)}
            disabled={disabled}
          />
        </label>
        <label className="field-label">
          <span>Private kernel slug</span>
          <input
            type="text"
            value={kernelSlug}
            onChange={(e) => setKernelSlug(e.target.value)}
            disabled={disabled}
          />
        </label>
        <label className="field-label">
          <span>Soft checkpoint flush limit (min)</span>
          <input
            type="number"
            min={10}
            max={705}
            value={wallClockMinutes}
            onChange={(e) => setWallClockMinutes(Number(e.target.value) || 675)}
            disabled={disabled}
          />
          <small className="field-hint">Default 675 min (11h 15m) flushes checkpoint &amp; exits 0 before Kaggle&apos;s 12h hard kill.</small>
        </label>
        <label className="field-label checkbox-row">
          <input
            type="checkbox"
            checked={enableInternet}
            onChange={(e) => setEnableInternet(e.target.checked)}
            disabled={disabled}
          />
          <span>Enable kernel internet (needed to download HF base models)</span>
        </label>
      </div>
      <label className="field-label">
        <span>Kaggle API credential (OS Keyring: <code>kaggle_credentials</code>)</span>
        <input
          type="password"
          value={secretInput}
          onChange={(e) => setSecretInput(e.target.value)}
          placeholder={hasCreds ? "Stored in OS Keyring (paste new token/kaggle.json to replace)" : "Paste KGAT_... token or kaggle.json content"}
          disabled={disabled}
          autoComplete="off"
          data-testid="kaggle-secret-input"
        />
      </label>
      <div className="d5-actions">
        <button type="button" className="primary-action" onClick={handleSave} disabled={disabled} data-testid="kaggle-save-btn">
          {saving ? "Saving…" : "Save Kaggle config"}
        </button>
        <button type="button" className="secondary-action" onClick={handleProbe} disabled={disabled} data-testid="kaggle-probe-btn">
          {probing ? "Verifying…" : "Verify Kaggle connection"}
        </button>
        {hasCreds && (
          <ConfirmActionButton
            identity="kaggle-clear-credential"
            label="Clear credential"
            description="Remove kaggle_credentials from your OS Keyring?"
            onConfirm={() => void handleDeleteSecret()}
            disabled={disabled}
          />
        )}
      </div>
      {probeResult && (
        <p className="field-hint" data-testid="kaggle-probe-status">
          {probeResult.ready
            ? `Connected as ${probeResult.username} (${probeResult.auth_type || "keyring"}). Batch mode: loss curves import on completion or checkpoint flush.`
            : probeResult.warning || "Kaggle credentials incomplete."}
        </p>
      )}
    </section>
  );
}
