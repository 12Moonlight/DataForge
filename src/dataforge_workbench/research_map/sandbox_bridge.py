"""Tier 3 OS-contained sandbox bridge enforcing human approval & Broker receipt signing."""

from __future__ import annotations

import hashlib
import platform
import sys
from pathlib import Path
from typing import Any

from ..agent_sandbox.policy import AgentTokenScope, ToolCapabilityRule
from ..agent_sandbox.runner import SandboxedToolRunner as CoreSandboxedToolRunner
from ..agent_sandbox.runner import parse_strict_json_stdout
from .compiler import (
    load_compile_artifact,
    mark_artifact_verified,
    verify_approval_active,
)
from .formal_gate import run_background_math_audit
from .schema_v2 import canonical_bytes
from .verification import (
    VerificationReceipt,
    digest_payload,
    required_checks_passed,
    sign_and_persist_verification_receipt,
)

DETERMINISM_CLASSES = (
    "exact_deterministic",
    "seed_controlled_cpu",
    "gpu_nondeterministic",
)


def build_env_fingerprint(determinism_class: str = "exact_deterministic") -> dict[str, Any]:
    if determinism_class not in DETERMINISM_CLASSES:
        raise ValueError(f"Unsupported determinism_class: {determinism_class}")
    payload = {
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "platform": sys.platform,
        "system": platform.system(),
        "machine": platform.machine(),
        "determinism_class": determinism_class,
    }
    return {
        **payload,
        "runtime_sha256": hashlib.sha256(canonical_bytes(payload)).hexdigest(),
    }


class SandboxedResearchRunner:
    """Runs approved Paper2Exec verification scripts strictly offline via OS sandbox."""

    def __init__(self, workspace_root: Path | str, *, python_executable: str | None = None):
        self.workspace_root = Path(workspace_root).resolve()
        self.is_frozen_sidecar = (python_executable is None) and bool(getattr(sys, "frozen", False))
        self.python_executable = str(Path(python_executable or sys.executable).resolve())

    def execute_verified_artifact(
        self,
        project_id: str,
        artifact_id: str,
        *,
        timeout_s: float = 15.0,
        max_output_bytes: int = 131_072,
        determinism_class: str = "exact_deterministic",
    ) -> dict[str, Any]:
        artifact = load_compile_artifact(self.workspace_root, project_id, artifact_id)
        approved_ok, approval_reason = verify_approval_active(self.workspace_root, artifact)
        if not approved_ok:
            raise PermissionError(f"Execution blocked: {approval_reason}")

        env_fp = build_env_fingerprint(determinism_class)
        compile_dir = (self.workspace_root / "research_map" / f"{project_id}.compile").resolve()
        compile_dir.mkdir(parents=True, exist_ok=True)
        script_path = compile_dir / f"{artifact_id}.exec.py"
        if script_path.is_symlink():
            raise ValueError("Unsafe execution script path")
        script_path.write_text(artifact["script_text"], encoding="utf-8")

        exec_flag = "--exec-sandbox-script" if self.is_frozen_sidecar else "-I"
        rule = ToolCapabilityRule(
            tool_name="paper2exec_verify",
            command_allowlist=((self.python_executable, exec_flag, "{read_path}"),),
            read_roots=(compile_dir,),
            write_roots=(),
            allow_network=False,
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            allowed_env_keys=(),
        )
        runner = CoreSandboxedToolRunner(self.workspace_root, (rule,))
        token = AgentTokenScope(
            scope="tool_enabled",
            token_id=f"p2e-{artifact_id}",
            allowed_tools=("paper2exec_verify",),
        )
        result = runner.run(
            "paper2exec_verify",
            token,
            (exec_flag, str(script_path)),
            timeout_s=timeout_s,
            network=False,
        )
        audit = result.get("audit") or {}
        if result.get("exit_code") is None:
            return {
                "verified": False,
                "reason_code": audit.get("reason") or "sandbox_launch_failed",
                "sandbox_result": result,
                "env_fingerprint": env_fp,
                "receipt": None,
            }

        strict_output: dict[str, Any] | None = None
        parse_error: str | None = None
        if result["exit_code"] == 0 and not result.get("truncated"):
            try:
                parsed = parse_strict_json_stdout(result["stdout"].encode("utf-8", errors="strict"))
            except (UnicodeEncodeError, ValueError) as exc:
                parse_error = str(exc)
            else:
                if isinstance(parsed, dict):
                    strict_output = parsed
                else:
                    parse_error = "Expected JSON object stdout"

        plan = artifact.get("verification_plan_payload") or {}
        required_checks = tuple(plan.get("required_checks") or ())
        check_results: dict[str, str] = {}
        if isinstance(strict_output, dict) and isinstance(strict_output.get("checks"), dict):
            check_results = {
                str(k): str(v) for k, v in strict_output["checks"].items()
            }

        all_passed = (
            result["exit_code"] == 0
            and not result.get("truncated")
            and parse_error is None
            and required_checks_passed(required_checks, check_results)
        )
        checks_list = [
            {"kind": name, "status": check_results.get(name, "missing")}
            for name in required_checks
        ]
        if not checks_list:
            checks_list = [{"kind": "required_checks", "status": "unavailable"}]

        receipt_id = f"vr-{artifact_id}-r{artifact['revision']}"
        receipt = VerificationReceipt(
            id=receipt_id,
            claim_ids=tuple(artifact.get("claim_ids") or ()),
            contract_sha256=digest_payload(artifact.get("contract_payload") or {}),
            evidence_manifest_sha256=digest_payload(artifact.get("symbol_bindings") or []),
            implementation_sha256=hashlib.sha256(artifact["script_text"].encode("utf-8")).hexdigest(),
            verification_plan_sha256=digest_payload(plan),
            oracle_manifest_sha256=digest_payload(plan.get("oracle_ids") or []),
            runtime_sha256=env_fp["runtime_sha256"],
            stdout_sha256=result["stdout_sha256"],
            checks=checks_list,
            audit_receipt_ids=(str(audit.get("token_id") or token.token_id),),
            verdict="tested_against_spec" if all_passed else "failed",
        )
        signed_receipt = None
        if all_passed:
            receipt.math_verification = run_background_math_audit(
                self.workspace_root, project_id, artifact=artifact, parsed_output=strict_output
            )
            signed_receipt, _ = sign_and_persist_verification_receipt(
                self.workspace_root, project_id, receipt
            )
            mark_artifact_verified(self.workspace_root, project_id, artifact_id, receipt_id)

        return {
            "verified": all_passed,
            "exit_code": result["exit_code"],
            "reason_code": "verified_with_broker_receipt"
            if all_passed
            else (parse_error or "verification_checks_failed"),
            "stdout_sha256": result["stdout_sha256"],
            "stderr_sha256": result["stderr_sha256"],
            "stdout_byte_len": result["stdout_byte_len"],
            "stderr_byte_len": result["stderr_byte_len"],
            "parsed_output": strict_output,
            "env_fingerprint": env_fp,
            "sandbox_audit": audit,
            "receipt": signed_receipt,
            "math_verification": receipt.math_verification,
        }
