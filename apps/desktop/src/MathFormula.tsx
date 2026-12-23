import type { ReactNode } from "react";

const SYMBOLS: Record<string, string> = {
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  Delta: "Δ",
  epsilon: "ε",
  varepsilon: "ε",
  theta: "θ",
  Theta: "Θ",
  lambda: "λ",
  Lambda: "Λ",
  mu: "μ",
  pi: "π",
  sigma: "σ",
  Sigma: "Σ",
  tau: "τ",
  phi: "φ",
  varphi: "φ",
  Phi: "Φ",
  omega: "ω",
  Omega: "Ω",
  sum: "∑",
  prod: "∏",
  int: "∫",
  cap: "∩",
  cup: "∪",
  in: "∈",
  notin: "∉",
  subset: "⊂",
  subseteq: "⊆",
  cdot: "·",
  times: "×",
  pm: "±",
  leq: "≤",
  le: "≤",
  geq: "≥",
  ge: "≥",
  neq: "≠",
  ne: "≠",
  approx: "≈",
  equiv: "≡",
  forall: "∀",
  exists: "∃",
  to: "→",
  rightarrow: "→",
  leftarrow: "←",
  Rightarrow: "⇒",
  infty: "∞",
  partial: "∂",
  nabla: "∇",
  neg: "¬",
  land: "∧",
  lor: "∨",
  emptyset: "∅",
  ldots: "…",
  dots: "…",
  Vert: "‖",
  "|": "‖",
  ",": " ",
  ";": " ",
  " ": " ",
  "{": "{",
  "}": "}",
};

const BLACKBOARD: Record<string, string> = {
  R: "ℝ",
  N: "ℕ",
  Z: "ℤ",
  Q: "ℚ",
  C: "ℂ",
  E: "𝔼",
  P: "ℙ",
};

const FUNCS = new Set([
  "max",
  "min",
  "argmax",
  "argmin",
  "exp",
  "log",
  "ln",
  "sin",
  "cos",
  "tan",
  "softmax",
]);

function readGroup(input: string, pos: number): [string, number] {
  while (pos < input.length && input[pos] === " ") pos++;
  if (pos >= input.length) return ["", pos];
  if (input[pos] !== "{") {
    if (input[pos] === "\\") {
      let end = pos + 1;
      if (end < input.length && /[A-Za-z]/.test(input[end])) {
        while (end < input.length && /[A-Za-z]/.test(input[end])) end++;
      } else if (end < input.length) {
        end++;
      }
      return [input.slice(pos, end), end];
    }
    return [input[pos], pos + 1];
  }
  let depth = 0;
  const start = pos + 1;
  pos++;
  while (pos < input.length) {
    const ch = input[pos];
    if (ch === "\\" && pos + 1 < input.length) {
      pos += 2;
      continue;
    }
    if (ch === "{") depth++;
    else if (ch === "}") {
      if (depth === 0) return [input.slice(start, pos), pos + 1];
      depth--;
    }
    pos++;
  }
  return [input.slice(start), input.length];
}

function renderTex(input: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let i = 0;
  let k = 0;
  let buffer = "";

  const flush = () => {
    if (!buffer) return;
    nodes.push(buffer);
    buffer = "";
  };

  while (i < input.length) {
    const ch = input[i];

    if (ch === "\\") {
      flush();
      let end = i + 1;
      let cmd = "";
      if (end < input.length && /[A-Za-z]/.test(input[end])) {
        while (end < input.length && /[A-Za-z]/.test(input[end])) end++;
        cmd = input.slice(i + 1, end);
      } else if (end < input.length) {
        cmd = input[end];
        end++;
      }
      i = end;

      if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac") {
        const [num, afterNum] = readGroup(input, i);
        const [den, afterDen] = readGroup(input, afterNum);
        i = afterDen;
        nodes.push(
          <span key={`${keyPrefix}-f${k++}`} className="math-frac">
            <span className="math-num">{renderTex(num, `${keyPrefix}-n${k}`)}</span>
            <span className="math-den">{renderTex(den, `${keyPrefix}-d${k}`)}</span>
          </span>,
        );
      } else if (cmd === "text" || cmd === "mathrm" || cmd === "operatorname" || cmd === "mathit" || cmd === "mathbf") {
        const [inner, after] = readGroup(input, i);
        i = after;
        nodes.push(
          <span key={`${keyPrefix}-t${k++}`} className={cmd === "mathbf" ? "math-bold" : "math-rm"}>
            {inner}
          </span>,
        );
      } else if (cmd === "mathcal") {
        const [inner, after] = readGroup(input, i);
        i = after;
        nodes.push(
          <span key={`${keyPrefix}-c${k++}`} className="math-cal">
            {inner}
          </span>,
        );
      } else if (cmd === "mathbb") {
        const [inner, after] = readGroup(input, i);
        i = after;
        nodes.push(
          <span key={`${keyPrefix}-b${k++}`}>
            {inner.split("").map((c) => BLACKBOARD[c] ?? c).join("")}
          </span>,
        );
      } else if (cmd === "left" || cmd === "right") {
        if (i < input.length && input[i] === ".") i++;
      } else if (FUNCS.has(cmd)) {
        nodes.push(
          <span key={`${keyPrefix}-fn${k++}`} className="math-fn">
            {cmd}
          </span>,
        );
      } else if (Object.hasOwn(SYMBOLS, cmd)) {
        nodes.push(SYMBOLS[cmd]);
      } else if (cmd) {
        nodes.push(cmd);
      }
      continue;
    }

    if (ch === "_" || ch === "^") {
      flush();
      const [content, after] = readGroup(input, i + 1);
      i = after;
      const rendered = renderTex(content, `${keyPrefix}-${ch}${k++}`);
      nodes.push(
        ch === "_" ? (
          <sub key={`${keyPrefix}-sub${k}`}>{rendered}</sub>
        ) : (
          <sup key={`${keyPrefix}-sup${k}`}>{rendered}</sup>
        ),
      );
      continue;
    }

    if (ch === "{") {
      flush();
      const [content, after] = readGroup(input, i);
      i = after;
      nodes.push(
        <span key={`${keyPrefix}-g${k++}`}>{renderTex(content, `${keyPrefix}-gi${k}`)}</span>,
      );
      continue;
    }

    if (ch === "*") {
      buffer += " · ";
      i++;
      continue;
    }

    buffer += ch;
    i++;
  }

  flush();
  return nodes;
}

function normalizeAsciiFallback(raw: string): string {
  return raw
    .replace(/\bsum\b/g, "∑")
    .replace(/\blambda\b/g, "λ")
    .replace(/\balpha\b/g, "α")
    .replace(/\btheta\b/g, "θ")
    .replace(/\bTheta\b/g, "Θ")
    .replace(/\bin\b/g, "∈")
    .replace(/\s*\*\s*/g, " · ");
}

export function MathFormula({ tex, fallback }: { tex?: string; fallback?: string }) {
  const source = tex?.trim() ? tex.trim() : fallback?.trim() ? normalizeAsciiFallback(fallback.trim()) : "";
  if (!source) return null;
  return (
    <span className="paper2exec-math" aria-label={fallback?.trim() || tex?.trim()}>
      {renderTex(source, "m")}
    </span>
  );
}
