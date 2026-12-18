"""Standalone commands requiring no initialized workspace."""

import json
import os
from pathlib import Path

from ..security.paths import open_artifact_file
from ..security.trust_root import verify_bundle


_MAX_TRUST_TEXT_BYTES = 64 * 1024


def _read_trust_text(path: Path) -> str:
    with open_artifact_file(path) as stream:
        raw = stream.read(_MAX_TRUST_TEXT_BYTES + 1)
    if len(raw) > _MAX_TRUST_TEXT_BYTES:
        raise ValueError("Trust artifact exceeds size limit")
    return raw.decode("utf-8")


def _resolve_trust_material(manifest_path: Path) -> dict[str, str]:
    resolved: dict[str, str] = {}
    sig_env = os.environ.get("DATAFORGE_TRUST_SIGNATURE")
    sig_path_env = os.environ.get("DATAFORGE_TRUST_SIGNATURE_PATH")
    if sig_env and sig_env.strip():
        resolved["signature"] = sig_env
    elif sig_path_env and sig_path_env.strip():
        resolved["signature"] = _read_trust_text(Path(sig_path_env))
    else:
        adjacent_sig = Path(f"{manifest_path}.minisig")
        if adjacent_sig.exists() or adjacent_sig.is_symlink():
            resolved["signature"] = _read_trust_text(adjacent_sig)

    pub_env = os.environ.get("DATAFORGE_TRUST_PUBLIC_KEY")
    pub_path_env = os.environ.get("DATAFORGE_TRUST_PUBLIC_KEY_PATH")
    if pub_env and pub_env.strip():
        resolved["public_key"] = pub_env
    elif pub_path_env and pub_path_env.strip():
        resolved["public_key"] = _read_trust_text(Path(pub_path_env))
    return resolved


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


def _reject_constant(value):
    raise ValueError("Invalid JSON number")


def _read_json(path):
    with open_artifact_file(path) as stream:
        return json.load(
            stream, object_pairs_hook=_unique_fields, parse_constant=_reject_constant
        )


def trust_bench_command(args):
    try:
        if args.command == "verify-bundle":
            options = _resolve_trust_material(Path(args.manifest_path))
            if args.revocations:
                snapshot = _read_json(args.revocations)
                if not isinstance(snapshot, dict) or not isinstance(
                    snapshot.get("revoked_key_ids"), list
                ):
                    raise ValueError("Invalid revocations")
                options.update(
                    {
                        "revoked_key_ids": snapshot["revoked_key_ids"],
                        "revocation_checked_at": snapshot.get("revocation_checked_at"),
                    }
                )
            report = verify_bundle(
                args.bundle_dir,
                _read_json(args.manifest_path),
                strict=not args.allow_extra,
                **options,
            )
            ok = report["verified"]
        else:
            from ..benchmark import (
                BenchmarkSpec,
                export_benchmark_bundle,
                run_benchmark,
            )

            prompts = _read_json(args.prompts_path)
            if isinstance(prompts, dict):
                prompts = prompts.get("prompts")
            spec = BenchmarkSpec(
                model_id=args.model,
                prompts=prompts,
                cold_runs=args.cold_runs,
                warm_runs=args.warm_runs,
                endpoint=args.endpoint,
            )
            report = export_benchmark_bundle(
                run_benchmark(spec), args.out, impact_out=args.impact_out
            )
            ok = report["stats"]["error_count"] == 0
    except (ValueError, OSError) as exc:
        report = {"ok": False, "error": type(exc).__name__, "command": args.command}
        ok = False
    print(
        json.dumps(
            report, sort_keys=True, allow_nan=False, indent=None if args.json else 2
        )
    )
    return 0 if ok else 1
