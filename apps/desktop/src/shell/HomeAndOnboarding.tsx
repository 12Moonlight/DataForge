import { Icon, routeKeys, workspaceStateLabel, type Route, type OnboardingStep, type RouteId } from "./ShellShared";
import { Suspense, lazy, memo } from "react";
import { type BackendStatus, type JobDetail, type RecentWorkspaceItem, type WorkspaceResult } from "../desktopIpc";
import { useI18n } from "../i18n";
import type { TranslationKey } from "../i18n";

const HomeDataSummary = lazy(() => import("../DatasetReviewPages").then((m) => ({ default: memo(m.HomeDataSummary) })));

function serviceStateLabel(state: BackendStatus["state"], t: (key: TranslationKey) => string): string {
  return t(({ starting: "status.starting", connected: "status.ready", unavailable: "status.needsAttention", disconnected: "status.notReady" } as const)[state]);
}

export function HomePage({
  go,
  backend,
  workspace,
  jobs,
  onChooseWorkspace,
  onInitializeWorkspace,
}: {
  go: (id: RouteId) => string;
  backend: BackendStatus;
  workspace: WorkspaceResult;
  jobs: JobDetail[];
  onChooseWorkspace: () => void;
  onInitializeWorkspace: () => void;
}) {
  const { t } = useI18n();
  const connectionMessage = backend.state === "starting"
    ? t("home.checkingService")
    : t("home.serviceUnavailable");
  return (
    <div className="home-content">
      <section className="welcome-panel" aria-labelledby="welcome-title">
        <div className="welcome-copy">
          <div className="welcome-kicker"><span className="welcome-kicker-dot" /> {t("home.localWorkspace")}</div>
          <h2 id="welcome-title">{t("home.heroTitle")}<br /><em>{t("home.heroEmphasis")}</em></h2>
          <div className="welcome-actions-row">
            <button className="primary-action" type="button" onClick={onChooseWorkspace} disabled={backend.state !== "connected"}>{t("home.openWorkspace")}</button>
            {workspace.state === "valid" && (
              <a className="secondary-action" href={jobs.length === 0 ? "#/data?tab=import" : go("studio")}>
                {jobs.length === 0 ? t("home.startStep1") : t("home.openStep3")}
              </a>
            )}
          </div>
          {workspace.state === "missing" && <button className="secondary-action" type="button" onClick={onInitializeWorkspace}>{t("home.createWorkspace")}</button>}
        </div>
      </section>

      <section className="section-block" aria-labelledby="start-heading">
        <div className="section-title-row">
          <div><div className="eyebrow">{t("home.workspace")}</div><h2 id="start-heading">{t("home.chooseWhereToBegin")}</h2></div>
          <span className="section-caption">{workspaceStateLabel(workspace.state, t)}{workspace.displayName ? ` · ${workspace.displayName}` : ""}</span>
        </div>
        <div className="workflow-grid">
          <WorkflowCard number="01" title={t("nav.import")} icon="source" href="#/data?tab=import" />
          <WorkflowCard number="02" title={t("nav.datasets")} icon="datasets" href="#/data?tab=datasets" />
          <WorkflowCard number="03" title={t("nav.studio")} icon="spark" href={go("studio")} />
          <WorkflowCard number="04" title={t("nav.eval")} icon="diagnostics" href={go("eval")} />
        </div>
      </section>

      {workspace.state === "valid" && (
        <section className="recent-jobs" aria-labelledby="recent-jobs-title">
          <div className="section-title-row"><div><div className="eyebrow">{t("home.processingActivity")}</div><h2 id="recent-jobs-title">{t("home.recentJobs")}</h2></div><a className="banner-link" href="#/data?tab=import">{t("home.openList")} <Icon name="chevron" size={14} /></a></div>
          {jobs.length === 0 ? <p className="muted-copy">{t("home.noJobs")}</p> : jobs.slice(0, 3).map((job) => <JobRow key={job.jobId} job={job} />)}
        </section>
      )}

      <Suspense fallback={null}>
        <HomeDataSummary ready={workspace.state === "valid" && backend.state === "connected"} />
      </Suspense>

      {backend.state !== "connected" && (
        <section className="connection-banner" aria-label={t("home.dataForgeStatus")}>
          <span className="banner-symbol"><Icon name="diagnostics" size={18} /></span>
          <div><strong>{serviceStateLabel(backend.state, t)}</strong><p>{connectionMessage}</p></div>
          <a href={go("diagnostics")} className="banner-link">{t("home.viewDetails")} <Icon name="chevron" size={14} /></a>
        </section>
      )}
    </div>
  );
}

export function WorkspaceRecoveryCard({
  workspace,
  recentWorkspaces,
  busy,
  backendReady,
  onChooseWorkspace,
  onInitializeWorkspace,
  onClearWorkspace,
  onSwitchRecent,
}: {
  workspace: WorkspaceResult;
  recentWorkspaces: RecentWorkspaceItem[];
  busy: boolean;
  backendReady: boolean;
  onChooseWorkspace: () => void;
  onInitializeWorkspace: () => void;
  onClearWorkspace: () => void;
  onSwitchRecent: (id: string) => void;
}) {
  const { t } = useI18n();
  const folderName = workspace.displayName ?? t("import.localWorkspace");
  const body = workspace.state === "version_mismatch"
    ? t("workspace.recoveryVersionBody", { name: folderName })
    : workspace.state === "missing"
      ? t("workspace.recoveryMissingBody", { name: folderName })
      : t("workspace.recoveryInvalidBody", { name: folderName });
  const switchableRecent = recentWorkspaces.filter((item) => !item.active);

  return (
    <section className="workspace-recovery-card" role="alert" data-testid="workspace-recovery-card">
      <div className="workspace-recovery-header">
        <strong>{t("workspace.recoveryTitle")}</strong>
      </div>
      <p className="workspace-recovery-body">{body}</p>
      <div className="workspace-recovery-actions">
        {workspace.state === "missing" && (
          <button className="primary-action" type="button" onClick={onInitializeWorkspace} disabled={busy || !backendReady}>
            {t("onboarding.createHere")}
          </button>
        )}
        <button
          className={workspace.state === "missing" ? "secondary-action" : "primary-action"}
          type="button"
          onClick={onChooseWorkspace}
          disabled={busy || !backendReady}
        >
          {t("workspace.recoveryChooseOther")}
        </button>
        <button className="secondary-action" type="button" onClick={onClearWorkspace} disabled={busy}>
          {t("workspace.recoveryForget")}
        </button>
      </div>
      {switchableRecent.length > 0 && (
        <div className="workspace-recovery-recent">
          <span>{t("workspace.recoveryRecentHeading")}</span>
          {switchableRecent.map((item) => (
            <button
              key={`rec-${item.id}`}
              type="button"
              className="workspace-recovery-chip"
              disabled={busy || !backendReady}
              onClick={() => onSwitchRecent(item.id)}
            >
              {item.displayName}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}

export function OnboardingPage({
  step,
  backend,
  workspace,
  workspaceIntent,
  recentWorkspaces,
  busy,
  onBegin,
  onChooseWorkspace,
  onInitializeWorkspace,
  onClearWorkspace,
  onSwitchRecent,
  onOpenDataForge,
}: {
  step: Exclude<OnboardingStep, null>;
  backend: BackendStatus;
  workspace: WorkspaceResult;
  workspaceIntent: "open" | "create" | null;
  recentWorkspaces: RecentWorkspaceItem[];
  busy: boolean;
  onBegin: () => void;
  onChooseWorkspace: (intent: "open" | "create") => void;
  onInitializeWorkspace: () => void;
  onClearWorkspace: () => void;
  onSwitchRecent: (id: string) => void;
  onOpenDataForge: () => void;
}) {
  const { t } = useI18n();
  const switchableRecent = recentWorkspaces.filter((item) => !item.active);
  return (
    <section className="onboarding-surface" aria-labelledby="onboarding-title">
      {step === "welcome" ? <>
        <div className="eyebrow">{t("onboarding.dataStaysLocal")}</div>
        <h2 id="onboarding-title">{t("onboarding.clearPlace")}</h2>
        <p>{t("onboarding.explainer")}</p>
        <button className="primary-action" type="button" onClick={onBegin}>{t("onboarding.getStarted")}</button>
      </> : step === "workspace" ? <>
        <div className="eyebrow">{t("onboarding.step1")}</div>
        <h2 id="onboarding-title">{t("onboarding.openOrCreate")}</h2>
        <p>{t("onboarding.existingWorkspace")}</p>
        <div className="onboarding-actions">
          <button className="primary-action" type="button" onClick={() => onChooseWorkspace("open")} disabled={busy || backend.state !== "connected"}>{t("onboarding.openExisting")}</button>
          <button className="secondary-action" type="button" onClick={() => onChooseWorkspace("create")} disabled={busy || backend.state !== "connected"}>{t("onboarding.chooseNewFolder")}</button>
        </div>
        {(workspace.state === "invalid" || workspace.state === "version_mismatch") && (
          <WorkspaceRecoveryCard
            workspace={workspace}
            recentWorkspaces={recentWorkspaces}
            busy={busy}
            backendReady={backend.state === "connected"}
            onChooseWorkspace={() => onChooseWorkspace("open")}
            onInitializeWorkspace={onInitializeWorkspace}
            onClearWorkspace={onClearWorkspace}
            onSwitchRecent={onSwitchRecent}
          />
        )}
        {workspace.state === "missing" && <div className="onboarding-note" role="status">
          <p>{t(workspaceIntent === "open" ? "onboarding.notWorkspaceOpen" : "onboarding.notWorkspaceCreate")} {t("onboarding.nothingChanged")}</p>
          <button className="primary-action" type="button" onClick={onInitializeWorkspace} disabled={busy}>{t("onboarding.createHere")}</button>
          <button className="secondary-action" type="button" onClick={() => onChooseWorkspace("open")} disabled={busy || backend.state !== "connected"}>{t("onboarding.chooseAnother")}</button>
        </div>}
        {workspace.state !== "invalid" && workspace.state !== "version_mismatch" && switchableRecent.length > 0 && (
          <div className="workspace-recovery-recent">
            <span>{t("workspace.recoveryRecentHeading")}</span>
            {switchableRecent.map((item) => (
              <button
                key={`onb-rec-${item.id}`}
                type="button"
                className="workspace-recovery-chip"
                disabled={busy || backend.state !== "connected"}
                onClick={() => onSwitchRecent(item.id)}
              >
                {item.displayName}
              </button>
            ))}
          </div>
        )}
        {backend.state !== "connected" && <p className="onboarding-note" role="status">{t("onboarding.serviceNotReady")}</p>}
      </> : <>
        <div className="eyebrow">{t("onboarding.step2")}</div>
        <h2 id="onboarding-title">{t("onboarding.yourWorkspaceReady")}</h2>
        <div className="readiness-card" role="status" aria-live="polite">
          <strong>{backend.state === "connected" ? t("onboarding.serviceConnected") : backend.state === "starting" ? t("onboarding.checkingService") : t("onboarding.serviceUnavailable")}</strong>
          <span>{workspace.displayName ?? t("onboarding.workspaceOnMac")}</span>
        </div>
        <p>{t("onboarding.optionalFeatures")}</p>
        <div className="onboarding-actions">
          <a className="secondary-action" href="#/diagnostics">{t("onboarding.viewSystemStatus")}</a>
          <button className="primary-action" type="button" onClick={onOpenDataForge}>{t("onboarding.openDataForge")}</button>
        </div>
      </>}
    </section>
  );
}

function JobRow({ job }: { job: JobDetail }) {
  const { t, language } = useI18n();
  const labels: Record<string, TranslationKey> = {
    QUEUED: "jobs.queued",
    RUNNING: "jobs.running",
    CANCELLING: "jobs.stopping",
    CANCELLED: "jobs.cancelled",
    FAILED: "jobs.failed",
    COMPLETE: "jobs.completed",
    SUCCEEDED: "jobs.completed",
    COMPLETED: "jobs.completed",
    PARTIAL: "jobs.attention",
  };
  return <div className="job-row"><span className={`job-state state-${job.state.toLowerCase()}`}>{t(labels[job.state] ?? "jobs.statusUnavailable")}</span><div className="job-summary"><strong>{t(job.expectedTaskCount === 1 ? "jobs.oneStep" : "jobs.manySteps", { count: job.expectedTaskCount })}</strong><span>{job.updatedAt ? t("jobs.updated", { date: new Date(job.updatedAt).toLocaleString(language === "vi" ? "vi-VN" : "en-US") }) : t("jobs.reportedByDataForge")}</span><details><summary>{t("import.technicalDetails")}</summary><dl><dt>{t("jobs.jobId")}</dt><dd><code>{job.jobId}</code></dd><dt>{t("jobs.backendState")}</dt><dd><code>{job.state}</code></dd><dt>{t("jobs.expectedWorkItems")}</dt><dd>{job.expectedTaskCount}</dd></dl></details></div></div>;
}

function WorkflowCard({ number, title, body, icon, href }: { number: string; title: string; body?: string; icon: string; href: string }) {
  return (
    <a className="workflow-card" href={href}>
      <span className="workflow-icon"><Icon name={icon} size={19} /></span>
      <span className="workflow-number">{number}</span>
      <strong>{title}</strong>
      {body && <span className="workflow-body">{body}</span>}
      <span className="workflow-arrow" aria-hidden="true"><Icon name="chevron" size={17} /></span>
    </a>
  );
}

export function EmptyPage({ route }: { route: Route }) {
  const { t } = useI18n();
  const keys = routeKeys[route.id];
  return (
    <section className="empty-surface" aria-labelledby="empty-title">
      <div className="empty-icon"><Icon name={route.icon} size={22} /></div>
      <div className="empty-eyebrow">{t("common.emptyEyebrow")}</div>
      <h2 id="empty-title">{t(keys.emptyTitle)}</h2>
      <p>{t(keys.emptyBody)}</p>
      <div className="empty-divider" />
      <div className="empty-footnote"><span className="mini-status" /> {t("common.nothingImported")}</div>
    </section>
  );
}
