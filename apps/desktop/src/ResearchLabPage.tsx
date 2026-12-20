import { useEffect, useState } from "react";
import {
  desktopIpc,
  type ResearchExample,
  type ResearchProject,
  type ResearchRule,
  type ResearchRun,
} from "./desktopIpc";
import { useI18n } from "./i18n";
import { demoProject, simulate } from "./researchDemo";
import "./ResearchLabPage.css";

const rules: ResearchRule[] = ["highest_score", "complementarity", "uniform"];
const candidates = ["B", "C", "D"] as const;
const demos = new Map<string, ResearchProject>();

function Outcome({ run }: { run?: ResearchRun }) {
  const vi = useI18n().language === "vi";
  if (!run) return <p>{vi ? "Chưa chạy" : "Not run yet"}</p>;
  const { rule, selected_candidate, probabilities, per_question } = run.result;
  return (
    <>
      {run.stale && <strong>{vi ? "Dữ liệu đã thay đổi" : "Inputs changed"}</strong>}
      <p className="research-odds">
        {selected_candidate ? (
          <strong>
            {vi ? "Đã chọn" : "Selected"} · {selected_candidate}
          </strong>
        ) : (
          candidates.map((c) => (
            <span key={c}>
              {c} <strong>{probabilities[c] ? Math.round(probabilities[c] * 3) + "/3" : "0"}</strong>
            </span>
          ))
        )}
      </p>
      <table>
        <caption>{vi ? "8 câu hỏi · 1 đúng, 0 sai" : "8 questions · 1 correct, 0 incorrect"}</caption>
        <thead>
          <tr>
            {["#", "A", ...candidates, vi ? "Giải thích" : "Explanation"].map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {per_question.map((q) => (
            <tr key={q.question}>
              <th scope="row">{q.question}</th>
              {(["A", ...candidates] as const).map((c) => (
                <td key={c} className={q.contributors.includes(c) ? "research-credit" : ""}>
                  {Number(q[c])}
                </td>
              ))}
              <td>
                {rule === "uniform"
                  ? vi
                    ? "Chia đều"
                    : "Equal odds"
                  : rule === "complementarity" && q.A
                    ? vi
                      ? "A đã đúng"
                      : "A already correct"
                    : q.contributors.join(", ") +
                      (rule === "highest_score" ? " +1" : vi ? " bù cho A" : " covers A’s miss")}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

export function ResearchLabPage({ ready = false }: { ready?: boolean }) {
  const { language, t } = useI18n();
  const vi = language === "vi";
  const [example, setExample] = useState<ResearchExample>("m2n2");
  const [projectId, setProjectId] = useState<string>(example);
  const [draftId, setDraftId] = useState(projectId);
  const [generation, reopen] = useState(0);
  return (
    <div className="research-lab">
      <header>
        <h2>{t("nav.research")}</h2>
        <select
          aria-label={vi ? "Ví dụ" : "Example"}
          value={example}
          onChange={(e) => {
            const id = e.target.value as ResearchExample;
            setExample(id);
            setProjectId(id);
            setDraftId(id);
          }}
        >
          <option value="m2n2">M2N2 · Mate Selection</option>
          <option value="no-code">No-code Paper Example</option>
        </select>
        {ready && (
          <input
            aria-label={vi ? "Mã dự án" : "Project ID"}
            value={draftId}
            onChange={(e) => setDraftId(e.target.value)}
          />
        )}
        <button
          type="button"
          className="secondary-action"
          disabled={!draftId.trim()}
          onClick={() => {
            setProjectId(draftId.trim());
            reopen((g) => g + 1);
          }}
        >
          {vi ? "Mở lại" : "Reopen"}
        </button>
      </header>
      <small>{vi ? "Không tự chạy mã khi nhập gói" : "Never auto-executes on import"}</small>
      <Experiment
        key={JSON.stringify([ready, projectId, example, generation])}
        ready={ready}
        id={projectId}
        example={example}
      />
    </div>
  );
}

function Experiment({ ready, id, example }: { ready: boolean; id: string; example: ResearchExample }) {
  const { language, t } = useI18n();
  const vi = language === "vi";
  const [project, setProject] = useState(() => (!ready && demos.get(id)) || demoProject(example));
  const [native, setNative] = useState(ready);
  const [busy, setBusy] = useState(ready);
  const [error, setError] = useState(false);
  const [parent, setParent] = useState("main");
  const [active, setActive] = useState("main");
  const [compare, setCompare] = useState("main");
  const [rule, setRule] = useState<ResearchRule>("complementarity");
  const [name, setName] = useState("");

  useEffect(() => {
    if (!ready) return;
    let live = true;
    desktopIpc
      .researchMap(id, { action: "inspect" })
      .then((p) => {
        if (!live) return;
        if ("missing" in p) {
          if (id !== example) setError(true);
        } else {
          const initial = p.branches?.main ? "main" : Object.keys(p.branches ?? {})[0];
          if (!p.map || !initial) throw new Error("Invalid research project");
          setProject(p);
          setParent(initial);
          setActive(initial);
          setCompare(initial);
          setRule(p.branches[initial].parameters.rule ?? "complementarity");
        }
      })
      .catch(() => {
        if (live) {
          setNative(false);
          setProject(demos.get(example) ?? demoProject(example));
        }
      })
      .finally(() => {
        if (live) setBusy(false);
      });
    return () => {
      live = false;
    };
  }, [id, ready, example]);

  const { branches, runs, map } = project;
  const draft = "draft_status" in map && map.draft_status === "needs_review";
  function cancel(next = parent) {
    setName("");
    setParent(next);
    setRule(branches[next].parameters.rule ?? "complementarity");
  }
  function reset() {
    const initial = branches.main ? "main" : Object.keys(branches)[0];
    setActive(initial);
    setCompare(initial);
    cancel(initial);
    if (!native) {
      demos.delete(example);
      setProject(demoProject(example));
    }
  }
  async function save(action: "branch" | "run") {
    setBusy(true);
    try {
      let p = project;
      if (native && !p.revision) p = await desktopIpc.researchMap(id, { action: "init", example });
      const revision = p.revision;
      if (action === "branch") {
        let serial = revision + 1;
        while (Object.hasOwn(branches, "branch-" + serial)) serial++;
        const key = "branch-" + serial;
        const label = name.trim() || rule;
        p = native
          ? await desktopIpc.researchMap(id, { action, parent, id: key, name: label, rule, revision })
          : {
              ...p,
              revision: revision + 1,
              branches: {
                ...branches,
                [key]: { id: key, parent_branch_id: parent, name: label, parameters: { rule } },
              },
            };
        setActive(key);
        setCompare(parent);
        cancel();
      } else {
        const result = native
          ? await desktopIpc.researchMap(id, { action, branch: active, key: crypto.randomUUID(), revision })
          : {
              revision: revision + 1,
              run: { branch_id: active, stale: false, result: simulate(branches[active].parameters.rule!) },
            };
        p = { ...p, revision: result.revision, runs: [...runs, result.run] };
      }
      if (!native) demos.set(example, p);
      setProject(p);
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }
  if (busy && native && !project.revision) return <p role="status">{vi ? "Đang tải…" : "Loading…"}</p>;
  if (error)
    return (
      <p role="alert">
        {vi
          ? "Kiểm tra mã dự án rồi mở lại để tải phiên bản mới nhất."
          : "Check the project ID and reopen to load the latest revision."}
      </p>
    );
  const base = branches[active].parent_branch_id ?? active;
  const options = Object.values(branches).map((b) => (
    <option value={b.id} key={b.id}>
      {b.id === "main" ? "main" : b.name + " · " + b.id}
    </option>
  ));
  function panel(key: string, label: string, change: (v: string) => void) {
    const branch = branches[key];
    return (
      <section>
        <label>
          {label}
          <select value={key} onChange={(e) => change(e.target.value)}>
            {options}
          </select>
        </label>
        <h3>{branch.parameters.rule}</h3>
        {branch.parent_branch_id && (
          <p>
            {branch.parent_branch_id} → {key}
          </p>
        )}
        <Outcome run={runs.filter((r) => r.branch_id === key).at(-1)} />
      </section>
    );
  }
  return (
    <>
      <small role="status">
        {busy
          ? vi
            ? "Đang tải…"
            : "Working…"
          : native
            ? (vi ? "Không gian" : "Workspace") + " · " + id
            : vi
              ? "Bản thử · chỉ lưu trong phiên"
              : "Demo · saved for this session"}
      </small>
      <details open={!map.executable}>
        <summary>
          {vi ? "Vì sao?" : "Why?"} · {map.sources[0]?.title ?? (vi ? "Thiếu nguồn" : "Missing citation")}
          {map.sources[0]?.section && <> · §{map.sources[0].section} · {map.sources[0].equation}</>}
        </summary>
        {map.sources.map((s) => (
          <p key={s.url}>
            {/^https?:\/\//i.test(s.url) ? (
            <a href={s.url} target="_blank" rel="noreferrer">
              {s.section ? `§${s.section} ${s.equation}` : s.url}
            </a>
            ) : s.title}{" "}
            {s.notes} <code>{s.code_ref}</code>
          </p>
        ))}
        {draft ? (
          <p>{vi ? "Bản nháp cần được duyệt" : "Draft needs review"}</p>
        ) : (
        <p>
          {vi
            ? "Bài báo gợi ý cách chọn theo khả năng bù lỗi. Dữ liệu minh họa không dự đoán độ chính xác sau khi gộp mô hình."
            : "The paper motivates complementarity. Coverage on these toy questions does not predict merged model accuracy."}
        </p>
        )}
      </details>
      {!map.executable ? (
        <p>{t("research.paper")}</p>
      ) : (
        <fieldset disabled={busy}>
          <legend>{vi ? "Tạo nhánh thử nghiệm" : "Branch experiment"}</legend>
          <div className="research-controls">
            <label>
              {vi ? "Nhánh cha" : "Parent branch"}
              <select value={parent} onChange={(e) => cancel(e.target.value)}>
                {options}
              </select>
            </label>
            <label>
              {vi ? "Quy tắc chọn" : "Mate-selection rule"}
              <select value={rule} onChange={(e) => setRule(e.target.value as ResearchRule)}>
                {rules.map((r) => (
                  <option key={r}>{r}</option>
                ))}
              </select>
            </label>
            <label>
              {vi ? "Tên nhánh" : "Branch name"}
              <input placeholder={rule} value={name} onChange={(e) => setName(e.target.value)} />
            </label>
            <button className="secondary-action" type="button" onClick={() => save("branch")}>
              {vi ? "Tạo nhánh" : "Create branch"}
            </button>
            <button className="secondary-action" type="button" onClick={() => cancel()}>
              {vi ? "Hủy" : "Cancel"}
            </button>
          </div>
          <p>
            {vi ? "Nhánh mới" : "Draft"} ·{" "}
            <code>
              {branches[parent].parameters.rule} → {rule}
            </code>
          </p>
          <p>
            {vi ? "Xem trước" : "Preview"} · {base} → {active} ·{" "}
            <code>
              {branches[base].parameters.rule} → {branches[active].parameters.rule}
            </code>
          </p>
          <div className="research-controls">
            <button className="primary-action" type="button" onClick={() => save("run")}>
              {vi ? "Chạy" : "Run"} · {active}
            </button>
            <button className="secondary-action" type="button" onClick={reset}>
              {vi ? "Đặt lại" : "Reset"}
            </button>
            <small>CPU · {t("research.result")}</small>
          </div>
          <h3>
            {vi ? "So sánh" : "Compare"} · {branches[active].parameters.rule} →{" "}
            {branches[compare].parameters.rule}
          </h3>
          <div className="research-pair">
            {panel(active, vi ? "Nhánh đang chọn" : "Active branch", setActive)}
            {panel(compare, vi ? "So sánh với" : "Compare to", setCompare)}
          </div>
        </fieldset>
      )}
    </>
  );
}
