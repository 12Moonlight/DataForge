"""Automatic math audit and explicit formal verification gates (P5.1 SymPy, P5.2 Z3, P5.3 Lean 4).

Pure-stdlib host controller: probes external tools offline only via importlib.util.find_spec
and shutil.which, NEVER auto-downloads or auto-installs dependencies, and executes external
solvers/checkers exclusively inside isolated subprocess sandboxes with allow_network=False.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..agent_sandbox.policy import AgentTokenScope, ToolCapabilityRule
from ..agent_sandbox.runner import SandboxedToolRunner as CoreSandboxedToolRunner
from ..agent_sandbox.runner import parse_strict_json_stdout
from ..studio.models import atomic_write_text
from .receipt_broker import sign_broker_receipt, verify_broker_receipt
from .schema import workspace_path
from .schema_v2 import canonical_bytes, check_id, valid_hash

ALLOWED_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
FORBIDDEN_LEAN_TOKENS = (
    "sorry",
    "admit",
    "sorryAx",
    "Lean.ofReduceBool",
    "Lean.trustCompiler",
)
NUMERIC_DOMAIN_SCOPES = (
    "THEOREM_REAL_MODEL_ONLY",
    "IEEE754_BOUNDED",
    "EXACT_RATIONAL",
)
FORMAL_ENGINES = ("sympy", "z3", "lean4")

_ALLOWED_MATH_FUNCS = frozenset({"abs", "min", "max", "sqrt", "exp", "log", "sin", "cos"})
_FORBIDDEN_TOKEN_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(t) for t in FORBIDDEN_LEAN_TOKENS) + r")\b"
)


@dataclass
class ProofReceipt:
    id: str
    claim_id: str
    invariant_id: str
    engine: str
    evidence_ids: tuple[str, ...]
    evidence_manifest_sha256: str
    statement_sha256: str
    kernel_expr_sha256: str
    definition_closure_sha256: str
    proof_sha256: str
    toolchain: str
    toolchain_sha256: str
    dependency_lock_sha256: str
    mathlib_revision: str | None
    checker_sha256: str
    theorem_name: str
    axioms: tuple[str, ...]
    forbidden_axioms_detected: tuple[str, ...]
    non_vacuity_witness: str
    numeric_domain_scope: str
    implementation_binding: dict[str, Any] = field(default_factory=dict)
    sandbox_audit_id: str = ""
    statement_matches: bool = False
    kernel_replay_passed: bool = False
    proof_status: str = "unavailable"
    reason_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("evidence_ids", "axioms", "forbidden_axioms_detected"):
            data[key] = list(data[key])
        return data


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_obj(obj: Any) -> str:
    return hashlib.sha256(canonical_bytes(obj)).hexdigest()


def _validate_expr_ast(expr: str) -> None:
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("Expression must be a non-empty string")
    tree = ast.parse(expr, mode="eval")
    for node in ast.walk(tree):
        if isinstance(
            node,
            (
                ast.Expression,
                ast.BinOp,
                ast.UnaryOp,
                ast.BoolOp,
                ast.Compare,
                ast.Constant,
                ast.Name,
                ast.Load,
                ast.Add,
                ast.Sub,
                ast.Mult,
                ast.Div,
                ast.Pow,
                ast.Mod,
                ast.USub,
                ast.UAdd,
                ast.And,
                ast.Or,
                ast.Not,
                ast.Eq,
                ast.NotEq,
                ast.Lt,
                ast.LtE,
                ast.Gt,
                ast.GtE,
            ),
        ):
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _ALLOWED_MATH_FUNCS and not node.keywords:
            continue
        raise ValueError(f"Disallowed AST node in symbolic expression: {type(node).__name__}")


def _probe_binary(name: str) -> dict[str, Any]:
    path = shutil.which(name)
    if not path:
        return {"available": False, "status": "unavailable", "path_or_spec": None, "version": None}
    version = None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=3, check=False)
        if out.returncode == 0:
            version = (out.stdout or out.stderr).strip().splitlines()[0][:120]
    except (OSError, subprocess.SubprocessError, IndexError, UnicodeError):
        version = None
    return {"available": True, "status": "available", "path_or_spec": name, "version": version}


def _probe_python_module(mod_name: str) -> dict[str, Any]:
    spec = importlib.util.find_spec(mod_name)
    if spec is None:
        return {"available": False, "status": "unavailable", "path_or_spec": None, "version": None}
    return {"available": True, "status": "available", "path_or_spec": mod_name, "version": "installed"}


def detect_formal_runtimes() -> dict[str, dict[str, Any]]:
    """Offline-only runtime detection; never downloads or installs packages."""
    return {
        "sympy": _probe_python_module("sympy"),
        "z3": _probe_python_module("z3"),
        "lean": _probe_binary("lean"),
        "lake": _probe_binary("lake"),
        "lean4checker": _probe_binary("lean4checker"),
        "comparator": _probe_binary("comparator"),
    }


def _proof_path(workspace_root: Path | str, project_id: str, proof_id: str) -> Path:
    pid = check_id(project_id)
    rid = check_id(proof_id)
    root = Path(workspace_root).resolve()
    directory = workspace_path(Path("research_map") / f"{pid}.fidelity" / "proofs", root)
    path = workspace_path(directory / f"{rid}.json", root)
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("Unsafe proof receipt path")
    return path


def persist_proof_receipt(
    workspace_root: Path | str, project_id: str, receipt: ProofReceipt
) -> tuple[dict[str, Any], Path]:
    signed = sign_broker_receipt(workspace_root, receipt.to_dict())
    return signed, _write_signed_proof(workspace_root, project_id, signed)


def _write_signed_proof(workspace_root, project_id, signed):
    path = _proof_path(workspace_root, project_id, signed["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(signed, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True),
    )
    return path


def list_proof_receipts(workspace_root: Path | str, project_id: str) -> list[dict[str, Any]]:
    pid = check_id(project_id)
    root = Path(workspace_root).resolve()
    directory = workspace_path(Path("research_map") / f"{pid}.fidelity" / "proofs", root)
    if directory.is_symlink() or not directory.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(directory.glob("*.json")):
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def verify_proof_receipt_integrity(
    workspace_root: Path | str,
    receipt_dict: dict[str, Any],
    *,
    current_implementation_sha256: str | None = None,
) -> dict[str, Any]:
    broker_ok = verify_broker_receipt(workspace_root, receipt_dict)
    binding = dict(receipt_dict.get("implementation_binding") or {})
    binding_status = str(binding.get("binding_status") or "unbound")
    effective_valid = broker_ok and receipt_dict.get("proof_status") == "proved"
    if current_implementation_sha256 is not None:
        recorded_impl = str(binding.get("implementation_sha256") or "")
        if not recorded_impl or recorded_impl != current_implementation_sha256:
            binding_status = "STALE_OR_FAILED"
            effective_valid = False
    return {
        "broker_signature_valid": broker_ok,
        "proof_status": receipt_dict.get("proof_status"),
        "binding_status": binding_status,
        "effective_valid": effective_valid,
    }


def _check_evidence_ids(evidence_ids: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    cleaned = tuple(e.strip() for e in evidence_ids if isinstance(e, str) and e.strip())
    return cleaned


def _base_rejected(
    *,
    proof_id: str,
    claim_id: str,
    invariant_id: str,
    engine: str,
    evidence_ids: tuple[str, ...],
    theorem_name: str,
    status: str,
    reason_code: str,
    numeric_domain_scope: str = "THEOREM_REAL_MODEL_ONLY",
    implementation_binding: dict[str, Any] | None = None,
    axioms: tuple[str, ...] = (),
    forbidden: tuple[str, ...] = (),
    non_vacuity_witness: str = "",
    kernel_expr_sha256: str = "",
    statement_sha256: str = "",
    toolchain: str = "",
    toolchain_sha256: str = "",
    dependency_lock_sha256: str = "",
) -> ProofReceipt:
    return ProofReceipt(
        id=proof_id,
        claim_id=claim_id,
        invariant_id=invariant_id,
        engine=engine,
        evidence_ids=evidence_ids,
        evidence_manifest_sha256=_sha256_obj(list(evidence_ids)),
        statement_sha256=statement_sha256,
        kernel_expr_sha256=kernel_expr_sha256,
        definition_closure_sha256="",
        proof_sha256="",
        toolchain=toolchain,
        toolchain_sha256=toolchain_sha256,
        dependency_lock_sha256=dependency_lock_sha256,
        mathlib_revision=None,
        checker_sha256="",
        theorem_name=theorem_name,
        axioms=axioms,
        forbidden_axioms_detected=forbidden,
        non_vacuity_witness=non_vacuity_witness,
        numeric_domain_scope=numeric_domain_scope,
        implementation_binding=dict(implementation_binding or {"binding_status": "unbound"}),
        sandbox_audit_id="",
        statement_matches=False,
        kernel_replay_passed=False,
        proof_status=status,
        reason_code=reason_code,
    )


def _run_sandboxed_worker(
    workspace_root: Path,
    tool_name: str,
    argv: tuple[str, ...],
    *,
    read_roots: tuple[Path, ...] = (),
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    rule = ToolCapabilityRule(
        tool_name=tool_name,
        command_allowlist=(argv,),
        read_roots=read_roots,
        write_roots=(),
        allow_network=False,
        timeout_s=timeout_s,
        max_output_bytes=131_072,
    )
    runner = CoreSandboxedToolRunner(workspace_root, (rule,))
    token = AgentTokenScope(scope="tool_enabled", token_id=f"formal-{tool_name}", allowed_tools=(tool_name,))
    return runner.run(tool_name, token, argv[1:], timeout_s=timeout_s, network=False)


def verify_sympy_obligation(
    workspace_root: Path | str,
    project_id: str,
    *,
    proof_id: str = "proof-sympy",
    claim_id: str,
    invariant_id: str,
    lhs_expr: str,
    rhs_expr: str,
    evidence_ids: list[str] | tuple[str, ...],
    opt_in: bool = False,
    sandbox_available: bool = True,
    timeout_s: float = 10.0,
    worker_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """P5.1 opt-in SymPy equivalence check using strict AST allowlist + isolated subprocess."""
    ev = _check_evidence_ids(evidence_ids)
    stmt_hash = _sha256_obj({"lhs": lhs_expr, "rhs": rhs_expr})
    if not opt_in:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="sympy", evidence_ids=ev, theorem_name=f"{lhs_expr} == {rhs_expr}", status="not_requested", reason_code="opt_in_required", statement_sha256=stmt_hash, numeric_domain_scope="EXACT_RATIONAL")
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not ev:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="sympy", evidence_ids=ev, theorem_name=f"{lhs_expr} == {rhs_expr}", status="rejected", reason_code="missing_evidence_ids", statement_sha256=stmt_hash, numeric_domain_scope="EXACT_RATIONAL")
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not sandbox_available:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="sympy", evidence_ids=ev, theorem_name=f"{lhs_expr} == {rhs_expr}", status="sandbox_unavailable", reason_code="sandbox_unavailable", statement_sha256=stmt_hash, numeric_domain_scope="EXACT_RATIONAL")
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    _validate_expr_ast(lhs_expr)
    _validate_expr_ast(rhs_expr)

    if worker_runner is None:
        if importlib.util.find_spec("sympy") is None:
            r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="sympy", evidence_ids=ev, theorem_name=f"{lhs_expr} == {rhs_expr}", status="unavailable", reason_code="sympy_not_installed", statement_sha256=stmt_hash, numeric_domain_scope="EXACT_RATIONAL")
            return sign_broker_receipt(workspace_root, r.to_dict()), None
        worker_code = (
            "import json, sympy as sp\n"
            "from sympy.parsing.sympy_parser import parse_expr\n"
            f"lhs = parse_expr({lhs_expr!r}, evaluate=False)\n"
            f"rhs = parse_expr({rhs_expr!r}, evaluate=False)\n"
            "ok = bool(sp.simplify(lhs - rhs) == 0)\n"
            "print(json.dumps({'status': 'proved' if ok else 'refuted', 'non_vacuity_witness': 'symbolic_diff_zero' if ok else ''}))\n"
        )
        raw = _run_sandboxed_worker(Path(workspace_root).resolve(), "formal_sympy", (sys.executable, "-I", "-c", worker_code), timeout_s=timeout_s)
        decision = (raw.get("audit") or {}).get("decision")
        if decision == "timed_out":
            outcome = {"status": "unknown", "reason_code": "timeout"}
        elif raw.get("exit_code") != 0:
            outcome = {"status": "unknown", "reason_code": (raw.get("audit") or {}).get("reason") or "worker_error"}
        else:
            outcome = parse_strict_json_stdout(raw["stdout"].encode("utf-8", errors="strict"))
    else:
        outcome = worker_runner({"lhs": lhs_expr, "rhs": rhs_expr, "timeout_s": timeout_s})

    status = str(outcome.get("status") or "unknown")
    if status == "timed_out":
        status = "unknown"
    receipt = ProofReceipt(
        id=proof_id,
        claim_id=claim_id,
        invariant_id=invariant_id,
        engine="sympy",
        evidence_ids=ev,
        evidence_manifest_sha256=_sha256_obj(list(ev)),
        statement_sha256=stmt_hash,
        kernel_expr_sha256=_sha256_obj({"lhs": lhs_expr, "rhs": rhs_expr}),
        definition_closure_sha256=stmt_hash,
        proof_sha256=_sha256_obj(outcome),
        toolchain="sympy",
        toolchain_sha256=_sha256_text("sympy"),
        dependency_lock_sha256="",
        mathlib_revision=None,
        checker_sha256="",
        theorem_name=f"{lhs_expr} == {rhs_expr}",
        axioms=(),
        forbidden_axioms_detected=(),
        non_vacuity_witness=str(outcome.get("non_vacuity_witness") or ""),
        numeric_domain_scope="EXACT_RATIONAL",
        implementation_binding={"binding_status": "symbolic_only"},
        sandbox_audit_id=str(outcome.get("sandbox_audit_id") or "sandbox-sympy"),
        statement_matches=(status == "proved"),
        kernel_replay_passed=(status == "proved"),
        proof_status=status,
        reason_code=str(outcome.get("reason_code") or status),
    )
    signed, path = persist_proof_receipt(workspace_root, project_id, receipt)
    return signed, path


def verify_z3_obligation(
    workspace_root: Path | str,
    project_id: str,
    *,
    proof_id: str = "proof-z3",
    claim_id: str,
    invariant_id: str,
    assumptions_smt2: str,
    claim_smt2: str,
    evidence_ids: list[str] | tuple[str, ...],
    opt_in: bool = False,
    sandbox_available: bool = True,
    timeout_s: float = 10.0,
    worker_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """P5.2 opt-in Z3 SMT gate with mandatory 2-step non-vacuity check."""
    ev = _check_evidence_ids(evidence_ids)
    stmt_hash = _sha256_obj({"assumptions": assumptions_smt2, "claim": claim_smt2})
    if not opt_in:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="z3", evidence_ids=ev, theorem_name=invariant_id, status="not_requested", reason_code="opt_in_required", statement_sha256=stmt_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not ev:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="z3", evidence_ids=ev, theorem_name=invariant_id, status="rejected", reason_code="missing_evidence_ids", statement_sha256=stmt_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not sandbox_available:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="z3", evidence_ids=ev, theorem_name=invariant_id, status="sandbox_unavailable", reason_code="sandbox_unavailable", statement_sha256=stmt_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    if worker_runner is None:
        if importlib.util.find_spec("z3") is None:
            r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="z3", evidence_ids=ev, theorem_name=invariant_id, status="unavailable", reason_code="z3_not_installed", statement_sha256=stmt_hash)
            return sign_broker_receipt(workspace_root, r.to_dict()), None
        worker_code = (
            "import json, z3\n"
            f"a_src = {assumptions_smt2!r}\n"
            f"c_src = {claim_smt2!r}\n"
            "s1 = z3.Solver(); s1.set('timeout', 5000); s1.from_string(a_src)\n"
            "r1 = str(s1.check())\n"
            "if r1 == 'unsat':\n"
            "    print(json.dumps({'assumptions_check': 'unsat', 'negated_claim_check': 'skipped', 'witness': ''}))\n"
            "elif r1 != 'sat':\n"
            "    print(json.dumps({'assumptions_check': 'unknown', 'negated_claim_check': 'unknown', 'witness': ''}))\n"
            "else:\n"
            "    w = str(s1.model())[:400]\n"
            "    s2 = z3.Solver(); s2.set('timeout', 5000); s2.from_string(a_src + '\\n' + c_src)\n"
            "    r2 = str(s2.check())\n"
            "    print(json.dumps({'assumptions_check': 'sat', 'negated_claim_check': r2, 'witness': w, 'counterexample': str(s2.model())[:400] if r2 == 'sat' else ''}))\n"
        )
        raw = _run_sandboxed_worker(Path(workspace_root).resolve(), "formal_z3", (sys.executable, "-I", "-c", worker_code), timeout_s=timeout_s)
        decision = (raw.get("audit") or {}).get("decision")
        if decision == "timed_out":
            outcome = {"assumptions_check": "unknown", "negated_claim_check": "unknown", "reason_code": "timeout"}
        elif raw.get("exit_code") != 0:
            outcome = {"assumptions_check": "unknown", "negated_claim_check": "unknown", "reason_code": "worker_error"}
        else:
            outcome = parse_strict_json_stdout(raw["stdout"].encode("utf-8", errors="strict"))
    else:
        outcome = worker_runner({"assumptions_smt2": assumptions_smt2, "claim_smt2": claim_smt2, "timeout_s": timeout_s})

    a_check = str(outcome.get("assumptions_check") or "unknown")
    c_check = str(outcome.get("negated_claim_check") or "unknown")
    witness = str(outcome.get("witness") or outcome.get("non_vacuity_witness") or "")
    if a_check == "unsat":
        status, reason = "inconsistent_assumptions", "assumptions_unsat"
    elif a_check != "sat" or not witness:
        status, reason = "unknown", "missing_non_vacuity_witness" if a_check == "sat" else str(outcome.get("reason_code") or "assumptions_unknown")
    elif c_check == "unsat":
        status, reason = "proved", "verified_non_vacuous_unsat"
    elif c_check == "sat":
        status, reason = "refuted", "counterexample_found"
    else:
        status, reason = "unknown", str(outcome.get("reason_code") or "solver_unknown")

    receipt = ProofReceipt(
        id=proof_id,
        claim_id=claim_id,
        invariant_id=invariant_id,
        engine="z3",
        evidence_ids=ev,
        evidence_manifest_sha256=_sha256_obj(list(ev)),
        statement_sha256=stmt_hash,
        kernel_expr_sha256=stmt_hash,
        definition_closure_sha256=stmt_hash,
        proof_sha256=_sha256_obj(outcome),
        toolchain="z3",
        toolchain_sha256=_sha256_text("z3"),
        dependency_lock_sha256="",
        mathlib_revision=None,
        checker_sha256="",
        theorem_name=invariant_id,
        axioms=(),
        forbidden_axioms_detected=(),
        non_vacuity_witness=witness,
        numeric_domain_scope="EXACT_RATIONAL",
        implementation_binding={"binding_status": "smt_only"},
        sandbox_audit_id=str(outcome.get("sandbox_audit_id") or "sandbox-z3"),
        statement_matches=(status == "proved"),
        kernel_replay_passed=(status == "proved"),
        proof_status=status,
        reason_code=reason,
    )
    signed, path = persist_proof_receipt(workspace_root, project_id, receipt)
    return signed, path


def verify_lean4_obligation(
    workspace_root: Path | str,
    project_id: str,
    *,
    proof_id: str = "proof-lean4",
    claim_id: str,
    invariant_id: str,
    theorem_name: str,
    lean_source: str,
    lean_toolchain: str,
    lake_manifest_json: str,
    expected_toolchain_sha256: str,
    expected_dependency_lock_sha256: str,
    expected_kernel_expr_sha256: str,
    evidence_ids: list[str] | tuple[str, ...],
    mathlib_revision: str | None = None,
    numeric_domain_scope: str = "THEOREM_REAL_MODEL_ONLY",
    implementation_id: str = "",
    implementation_sha256: str = "",
    verification_receipt: dict[str, Any] | None = None,
    opt_in: bool = False,
    sandbox_available: bool = True,
    build_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    kernel_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """P5.3 opt-in Lean 4 Proof Gate with strict 2-tier Build vs Kernel Check isolation."""
    ev = _check_evidence_ids(evidence_ids)
    if numeric_domain_scope not in NUMERIC_DOMAIN_SCOPES:
        raise ValueError(f"Invalid numeric_domain_scope: {numeric_domain_scope}")
    tc_hash = _sha256_text(lean_toolchain)
    lock_hash = _sha256_text(lake_manifest_json)
    stmt_hash = _sha256_text(f"{theorem_name}\n{lean_source}")

    if not opt_in:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="not_requested", reason_code="opt_in_required", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not ev:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="rejected", reason_code="missing_evidence_ids", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not sandbox_available:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="sandbox_unavailable", reason_code="sandbox_unavailable", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if not valid_hash(expected_toolchain_sha256) or not valid_hash(expected_dependency_lock_sha256) or not valid_hash(expected_kernel_expr_sha256):
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="rejected", reason_code="missing_pinned_hashes", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if tc_hash != expected_toolchain_sha256 or lock_hash != expected_dependency_lock_sha256:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="dependency_mismatch", reason_code="toolchain_or_manifest_hash_mismatch", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    forbidden_hits = tuple(sorted(set(_FORBIDDEN_TOKEN_RE.findall(lean_source))))
    if forbidden_hits:
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="rejected", reason_code="forbidden_lean_token", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash, forbidden=forbidden_hits)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    if build_runner is None or kernel_runner is None:
        if not shutil.which("lean") or not shutil.which("lake"):
            r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="unavailable", reason_code="lean_not_installed", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
            return sign_broker_receipt(workspace_root, r.to_dict()), None
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="unavailable", reason_code="lean_checker_harness_not_configured", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    # Tier A: Offline Build / Elaborate
    tier_a = build_runner(
        {
            "theorem_name": theorem_name,
            "lean_source": lean_source,
            "lean_toolchain": lean_toolchain,
            "allow_network": False,
        }
    )
    a_status = str(tier_a.get("status") or "unknown")
    if a_status in ("timed_out", "unknown"):
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="unknown", reason_code="tier_a_timeout_or_unknown", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None
    if a_status != "ok":
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="rejected", reason_code=f"tier_a_failed:{a_status}", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    # Tier B: Independent Minimal Kernel Replay & Axiom Closure Audit
    tier_b = kernel_runner(
        {
            "theorem_name": theorem_name,
            "build_artifact_sha256": str(tier_a.get("artifact_sha256") or ""),
            "allow_network": False,
        }
    )
    b_status = str(tier_b.get("status") or "unknown")
    if b_status in ("timed_out", "unknown"):
        r = _base_rejected(proof_id=proof_id, claim_id=claim_id, invariant_id=invariant_id, engine="lean4", evidence_ids=ev, theorem_name=theorem_name, status="unknown", reason_code="tier_b_timeout_or_unknown", numeric_domain_scope=numeric_domain_scope, statement_sha256=stmt_hash, toolchain=lean_toolchain, toolchain_sha256=tc_hash, dependency_lock_sha256=lock_hash)
        return sign_broker_receipt(workspace_root, r.to_dict()), None

    actual_theorem = str(tier_b.get("theorem_name") or "")
    actual_kernel_hash = str(tier_b.get("kernel_expr_sha256") or "")
    axioms = tuple(str(a) for a in (tier_b.get("axioms") or ()))
    bad_axioms = tuple(
        sorted(
            {
                a
                for a in axioms
                if a not in ALLOWED_LEAN_AXIOMS or a in FORBIDDEN_LEAN_TOKENS
            }
        )
    )
    witness = str(tier_b.get("non_vacuity_witness") or "").strip()
    replay_ok = tier_b.get("kernel_replay_passed") is True
    assumptions_consistent = tier_b.get("assumptions_consistent", True) is True

    binding_status = "unbound"
    receipt_id = None
    if implementation_sha256:
        if (
            isinstance(verification_receipt, dict)
            and verify_broker_receipt(workspace_root, verification_receipt)
            and verification_receipt.get("verdict") == "tested_against_spec"
            and verification_receipt.get("implementation_sha256") == implementation_sha256
        ):
            binding_status = "differentially_tested"
            receipt_id = verification_receipt.get("id")
        else:
            binding_status = "STALE_OR_FAILED"

    binding = {
        "implementation_id": implementation_id,
        "implementation_sha256": implementation_sha256,
        "binding_status": binding_status,
        "verification_receipt_id": receipt_id,
    }

    if not assumptions_consistent:
        status, reason = "inconsistent_assumptions", "contradictory_assumptions"
    elif bad_axioms:
        status, reason = "rejected", "forbidden_or_custom_axiom"
    elif actual_theorem != theorem_name:
        status, reason = "rejected", "theorem_name_mismatch"
    elif actual_kernel_hash != expected_kernel_expr_sha256:
        status, reason = "rejected", "kernel_expr_sha256_mismatch"
    elif not witness:
        status, reason = "rejected", "missing_non_vacuity_witness"
    elif not replay_ok:
        status, reason = "rejected", "kernel_replay_failed"
    else:
        status, reason = "proved", "kernel_verified"

    receipt = ProofReceipt(
        id=proof_id,
        claim_id=claim_id,
        invariant_id=invariant_id,
        engine="lean4",
        evidence_ids=ev,
        evidence_manifest_sha256=_sha256_obj(list(ev)),
        statement_sha256=stmt_hash,
        kernel_expr_sha256=actual_kernel_hash,
        definition_closure_sha256=str(tier_b.get("definition_closure_sha256") or ""),
        proof_sha256=_sha256_text(lean_source),
        toolchain=lean_toolchain,
        toolchain_sha256=tc_hash,
        dependency_lock_sha256=lock_hash,
        mathlib_revision=mathlib_revision,
        checker_sha256=str(tier_b.get("checker_sha256") or ""),
        theorem_name=actual_theorem or theorem_name,
        axioms=axioms,
        forbidden_axioms_detected=bad_axioms,
        non_vacuity_witness=witness,
        numeric_domain_scope=numeric_domain_scope,
        implementation_binding=binding,
        sandbox_audit_id=str(tier_b.get("sandbox_audit_id") or tier_a.get("sandbox_audit_id") or ""),
        statement_matches=(actual_theorem == theorem_name and actual_kernel_hash == expected_kernel_expr_sha256),
        kernel_replay_passed=replay_ok,
        proof_status=status,
        reason_code=reason,
    )
    signed, path = persist_proof_receipt(workspace_root, project_id, receipt)
    return signed, path


def _numeric_checks(source):
    from .exact_oracle import check_simplex_sum, compare_exact_vs_float64

    extra = source.get("math_checks", [])
    for item in [source, *(extra if isinstance(extra, list) else [extra])]:
        if not isinstance(item, dict):
            yield {"kind": "math_checks", "status": "warning"}
            continue
        inputs = dict(item)
        if item is not source and "algorithm_id" in item:
            inputs["math_ir"] = item
        if item.get("kind") == "compare_exact_vs_float64":
            inputs.setdefault("math_ir", item.get("ir"))
        if item.get("kind") in ("simplex", "simplex_sum", "check_simplex_sum"):
            inputs.setdefault("probabilities", item.get("values"))
        for key, value in inputs.items():
            if key not in ("math_ir", "probabilities", "simplex"):
                continue
            comparison = key == "math_ir"
            result = {
                "kind": "compare_exact_vs_float64"
                if comparison
                else "check_simplex_sum"
            }
            try:
                if comparison:
                    result.update(compare_exact_vs_float64(value))
                    passed = result["within_tolerance"]
                else:
                    values = (
                        dict(enumerate(value)) if isinstance(value, list) else value
                    )
                    passed = (
                        isinstance(values, dict)
                        and all(type(x) in (float, int) for x in values.values())
                        and check_simplex_sum(values)
                    )
            except (
                ValueError,
                TypeError,
                ArithmeticError,
                AttributeError,
                KeyError,
                IndexError,
            ):
                passed = False
            result["status"] = "passed" if passed else "warning"
            yield result


def run_background_math_audit(
    workspace_root, project_id, *, artifact=None, parsed_output=None, actor="broker"
):
    """Audit numeric output and dispatch only artifact declarations to isolated verifiers."""
    try:
        runtimes = detect_formal_runtimes()
    except (OSError, ValueError, ImportError, IndexError):
        runtimes = {}
    artifact = artifact if isinstance(artifact, dict) else {}
    sources = [
        artifact,
        artifact.get("verification_plan_payload"),
        artifact.get("contract_payload"),
    ]
    sources = [s for s in sources if isinstance(s, dict)]
    checks = [
        c
        for s in [*sources, parsed_output]
        if isinstance(s, dict)
        for c in _numeric_checks(s)
    ]
    engines = {
        "sympy": (verify_sympy_obligation, ("lhs_expr", "rhs_expr")),
        "z3": (verify_z3_obligation, ("assumptions_smt2", "claim_smt2")),
        "lean": (
            verify_lean4_obligation,
            (
                "theorem_name",
                "lean_source",
                "lean_toolchain",
                "lake_manifest_json",
                "expected_toolchain_sha256",
                "expected_dependency_lock_sha256",
                "expected_kernel_expr_sha256",
                "mathlib_revision",
                "numeric_domain_scope",
            ),
        ),
    }
    results = []
    count = 0
    for source in sources:
        obligations = source.get("formal_obligations", [])
        for ob in obligations if isinstance(obligations, list) else [None]:
            if not isinstance(ob, dict):
                results.append({"status": "invalid_obligation"})
                continue
            engine = str(ob.get("engine", "")).lower()
            runtime = "lean" if engine == "lean4" else engine
            row = {"engine": engine, "theorem_name": str(ob.get("theorem_name", ""))}
            results.append(row)
            if runtime not in engines or not runtimes.get(runtime, {}).get("available"):
                row["status"] = "skipped_runtime_unavailable"
                continue
            verify, fields = engines[runtime]
            # Never accept worker hooks, sandbox overrides or receipt paths from a paper.
            try:
                kwargs = {k: ob[k] for k in fields if k in ob}
                receipt, path = verify(
                    workspace_root,
                    project_id,
                    opt_in=True,
                    proof_id="proof-"
                    + _sha256_obj([artifact.get("artifact_id"), ob])[:32],
                    claim_id=ob["claim_id"],
                    invariant_id=ob["invariant_id"],
                    evidence_ids=ob.get("evidence_ids", []),
                    **kwargs,
                )
                row.update(
                    status=receipt["proof_status"],
                    reason_code=receipt.get("reason_code", ""),
                )
                if path is None:
                    # Direct APIs return signed rejection records without writing them.
                    _write_signed_proof(workspace_root, project_id, receipt)
                row["receipt_id"] = receipt["id"]
                count += 1
            except Exception as exc:
                # Optional workers must not invalidate a successful sandbox execution.
                row.update(status="warning", reason_code=type(exc).__name__)
    proved = any(r["status"] == "proved" and "receipt_id" in r for r in results)
    status = "checked_no_formal_obligations"
    if proved or (
        checks and not results and all(c["status"] == "passed" for c in checks)
    ):
        status = "verified"
    elif results or checks:
        status = "warning"
    return dict(
        tier="formal_proved" if proved else "exact_oracle_stdlib",
        status=status,
        exact_oracle_checks=checks,
        formal_receipts_count=count,
        formal_results=results,
        available_runtimes=runtimes,
    )
