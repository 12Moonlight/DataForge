import type { ResearchExample, ResearchProject, ResearchRule, ResearchRun } from "./desktopIpc";

// Mirror research_map/examples.py and m2n2_sim.py when no sidecar is available.
export function demoProject(example: ResearchExample): ResearchProject {
  const executable = example === "m2n2";
  const title = "Competition and Attraction Improve Model Fusion";
  const url = "https://arxiv.org/html/2508.16204v1";
  const method = {
    title,
    url: url + "#S3.SS3",
    section: "3.3",
    equation: "Eq. 4",
    code_ref: executable ? "SakanaAI/natural_niches/natural_niches_fn.py::sample_parents" : "",
    notes: "Abrantes, Lange and Tang (2025)",
  };
  const results = {
    title,
    url: url + "#S4.SS2",
    section: "4.2, Table 1",
    equation: "",
    code_ref: "",
    notes: "",
  };
  return {
    id: example,
    revision: 0,
    runs: [],
    map: { executable, sources: executable ? [method] : [method, results] },
    branches: {
      main: {
        id: "main",
        name: "main",
        parent_branch_id: null,
        parameters: executable ? { rule: "complementarity" } : {},
      },
    },
  };
}

export function simulate(rule: ResearchRule): ResearchRun["result"] {
  const candidates = ["B", "C", "D"] as const;
  const weights = { B: 0, C: 0, D: 0 };
  const per_question = Array.from({ length: 8 }, (_, i) => {
    const answers = { A: i < 5, B: i < 6, C: i === 1 || i >= 6, D: [0, 1, 3].includes(i) };
    const contributors = candidates.filter(
      (c) => answers[c] && (rule === "highest_score" || (rule === "complementarity" && !answers.A)),
    );
    for (const c of contributors) weights[c]++;
    return { question: "Q" + (i + 1), ...answers, contributors };
  });
  const selected_candidate =
    rule === "highest_score" ? candidates.reduce((a, b) => (weights[a] >= weights[b] ? a : b)) : null;
  const total = weights.B + weights.C + weights.D;
  for (const c of candidates) {
    weights[c] = selected_candidate ? Number(c === selected_candidate) : total ? weights[c] / total : 1 / 3;
  }
  return { rule, selected_candidate, probabilities: weights, per_question };
}
