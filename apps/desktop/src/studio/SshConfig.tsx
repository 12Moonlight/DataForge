import {
  desktopIpc,
  type StudioOverview,
  type StudioSshHostKeyPolicy,
  type StudioSshProbeResult,
} from "../desktopIpc";
import { InfoPopover } from "../ContextHelp";
import { ConfirmActionButton } from "../ConfirmActionButton";
import { useI18n } from "../i18n";

interface SshConfigProps {
  overview: StudioOverview | null;
  sshHostId: string;
  setSshHostId: (value: string) => void;
  busy: boolean;
  sshHostname: string;
  setSshHostname: (value: string) => void;
  sshPort: string;
  setSshPort: (value: string) => void;
  sshUsername: string;
  setSshUsername: (value: string) => void;
  sshWorkDir: string;
  setSshWorkDir: (value: string) => void;
  sshPython: string;
  setSshPython: (value: string) => void;
  sshHostKeyPolicy: StudioSshHostKeyPolicy;
  setSshHostKeyPolicy: (value: StudioSshHostKeyPolicy) => void;
  sshKnownHosts: string;
  setSshKnownHosts: (value: string) => void;
  runBusy: (fn: () => Promise<void>, refreshPairs?: boolean) => Promise<void>;
  setSavedSshConfigKey: (value: string) => void;
  sshConfigKey: string;
  colabInitRef: React.RefObject<boolean>;
  setNotice: (value: string | null) => void;
  probingSsh: boolean;
  savedSshConfigKey: string;
  probeSshHardware: () => void;
  sshPrivateKey: string;
  setSshPrivateKey: (value: string) => void;
  setSshKeyWarning: (value: string | null) => void;
  sshKeyWarning: string | null;
  sshProbe: StudioSshProbeResult | null;
}

export function SshConfig({
  overview, sshHostId, setSshHostId, busy, sshHostname, setSshHostname, sshPort, setSshPort, sshUsername,
  setSshUsername, sshWorkDir, setSshWorkDir, sshPython, setSshPython, sshHostKeyPolicy,
  setSshHostKeyPolicy, sshKnownHosts, setSshKnownHosts, runBusy, setSavedSshConfigKey, sshConfigKey,
  colabInitRef, setNotice, probingSsh, savedSshConfigKey, probeSshHardware, sshPrivateKey,
  setSshPrivateKey, setSshKeyWarning, sshKeyWarning, sshProbe,
}: SshConfigProps) {
  const { t } = useI18n();
  return (
    <div className="studio-stack" data-testid="ssh-remote-panel">
      <div className="d5-toolbar">
        <div className="d5-inline-head">
          <strong>{t("studio.sshTitle")}</strong>
          <InfoPopover label={t("studio.infoPopoverLabel")} text={t("studio.sshSubtitle")} />
        </div>
        <span className={`d5-capability-state ${overview?.colab.ssh?.has_key ? "ready" : "pending"}`}>
          {overview?.colab.ssh?.has_key ? t("studio.sshKeyPresent") : t("studio.sshKeyMissing")}
        </span>
      </div>
      <div className="studio-form-grid">
        <label className="studio-field">
          <span>{t("studio.sshHostId")}</span>
          <input
            type="text"
            value={sshHostId}
            onChange={(e) => setSshHostId(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshHostname")}</span>
          <input
            type="text"
            value={sshHostname}
            placeholder="gpu.example.net"
            onChange={(e) => setSshHostname(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshPort")}</span>
          <input
            type="number"
            min={1}
            max={65535}
            value={sshPort}
            onChange={(e) => setSshPort(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshUsername")}</span>
          <input
            type="text"
            value={sshUsername}
            onChange={(e) => setSshUsername(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshWorkDir")}</span>
          <input
            type="text"
            value={sshWorkDir}
            onChange={(e) => setSshWorkDir(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshPython")}</span>
          <input
            type="text"
            value={sshPython}
            onChange={(e) => setSshPython(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
        <label className="studio-field">
          <span>{t("studio.sshHostKeyPolicy")}</span>
          <select
            value={sshHostKeyPolicy}
            onChange={(e) => setSshHostKeyPolicy(e.currentTarget.value as StudioSshHostKeyPolicy)}
            disabled={busy}
          >
            <option value="strict">strict (Verified known_hosts)</option>
            <option value="accept_new">accept_new (TOFU)</option>
          </select>
        </label>
        <label className="studio-field">
          <span>{t("studio.sshKnownHosts")}</span>
          <input
            type="text"
            value={sshKnownHosts}
            placeholder="/Users/me/.ssh/known_hosts"
            onChange={(e) => setSshKnownHosts(e.currentTarget.value)}
            disabled={busy}
          />
        </label>
      </div>
      <div className="d5-actions">
        <button
          type="button"
          className="primary-action"
          disabled={busy || !sshHostname.trim()}
          onClick={() => void runBusy(async () => {
            const parsedPort = Number.parseInt(sshPort, 10);
            await desktopIpc.studioSshConfigure({
              hostId: sshHostId.trim() || "default",
              hostname: sshHostname.trim(),
              port: Number.isFinite(parsedPort) ? parsedPort : 22,
              username: sshUsername.trim() || "root",
              remoteWorkDir: sshWorkDir.trim() || "~/dataforge_studio",
              remotePython: sshPython.trim() || "python3",
              hostKeyPolicy: sshHostKeyPolicy,
              knownHostsPath: sshKnownHosts.trim(),
              setAsDefaultMode: true,
            });
            setSavedSshConfigKey(sshConfigKey);
            colabInitRef.current = false;
            setNotice(t("studio.sshSaved"));
          })}
        >
          {t("studio.sshSaveConfig")}
        </button>
        <button
          type="button"
          className="secondary-action"
          disabled={busy || probingSsh || !sshHostname.trim() || sshConfigKey !== savedSshConfigKey}
          title={sshConfigKey !== savedSshConfigKey ? t("studio.sshSaveConfig") : undefined}
          onClick={probeSshHardware}
        >
          {probingSsh ? t("studio.sshProbing") : t("studio.sshProbeBtn")}
        </button>
      </div>
      <label className="studio-field studio-span-full">
        <span>{t("studio.sshKeyLabel")}</span>
        <textarea
          data-testid="ssh-private-key-input"
          rows={3}
          value={sshPrivateKey}
          placeholder={t("studio.sshKeyPlaceholder")}
          autoComplete="off"
          spellCheck={false}
          autoCapitalize="off"
          onChange={(e) => setSshPrivateKey(e.currentTarget.value)}
          disabled={busy}
        />
      </label>
      <div className="d5-actions">
        <button
          type="button"
          className="secondary-action"
          disabled={busy || !sshPrivateKey.trim()}
          onClick={() => void runBusy(async () => {
            const keyMaterial = sshPrivateKey;
            setSshPrivateKey("");
            const slot = `ssh_key:${sshHostId.trim() || "default"}`;
            const saved = await desktopIpc.secretsSet(slot, keyMaterial);
            setSshKeyWarning(saved.warning ?? null);
            setNotice(t("studio.sshKeySaved"));
          })}
        >
          {t("studio.sshKeySave")}
        </button>
        {overview?.colab.ssh?.has_key && (
          <ConfirmActionButton
            identity={sshHostId.trim() || "default"}
            label={t("studio.sshKeyDelete")}
            description={t("studio.confirmKeyDelete", { target: sshHostId.trim() || "default" })}
            className="secondary-action"
            disabled={busy}
            onConfirm={() => void runBusy(async () => {
              const slot = `ssh_key:${sshHostId.trim() || "default"}`;
              await desktopIpc.secretsDelete(slot);
              setSshKeyWarning(null);
              setNotice(t("studio.sshKeyDeleted"));
            })}
          />
        )}
      </div>
      {sshKeyWarning && <div className="action-error" role="status">{sshKeyWarning}</div>}
      {sshProbe && (
        <div className="studio-stack" data-testid="ssh-probe-panel" aria-live="polite">
          <div className="d5-toolbar">
            <strong>{sshProbe.reachable ? t("studio.sshReachable") : (sshProbe.probe_error ?? sshProbe.target)}</strong>
            <span className="d5-badge">
              {`${sshProbe.target}${sshProbe.gpu_name ? ` · ${sshProbe.gpu_name}` : ""}${
                sshProbe.gpu_vram_gb > 0 ? ` (${sshProbe.gpu_vram_gb} GB)` : ""
              }${sshProbe.disk_free_gb > 0 ? ` · ${sshProbe.disk_free_gb} GB` : ""}`}
            </span>
          </div>
          {sshProbe.probe_error && <div className="action-error">{sshProbe.probe_error}</div>}
        </div>
      )}
    </div>
  );
}
