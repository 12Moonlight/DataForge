"""Standalone commands requiring no initialized workspace."""

import json

from ..security.paths import open_artifact_file
from ..security.trust_root import verify_bundle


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
            options = {}
            if args.revocations:
                snapshot = _read_json(args.revocations)
                if not isinstance(snapshot, dict) or not isinstance(
                    snapshot.get("revoked_key_ids"), list
                ):
                    raise ValueError("Invalid revocations")
                options = {
                    "revoked_key_ids": snapshot["revoked_key_ids"],
                    "revocation_checked_at": snapshot.get("revocation_checked_at"),
                }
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
