"""Offline research projects shared by the CLI and Desktop."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

from ..research_map import (
    ResearchMapStore,
    RevisionConflictError,
    ingest_paper_source,
    m2n2_example,
    no_code_example,
    pack_experiment_bundle,
    simulate_m2n2,
    unpack_experiment_bundle,
)

EXAMPLES = {"m2n2": m2n2_example, "no-code": no_code_example}


def add_research_map_subparsers(commands):
    actions = commands.add_parser("research-map").add_subparsers(
        dest="action", required=True
    )
    for action in (
        "list-examples",
        "init",
        "inspect",
        "branch",
        "preview",
        "run",
        "compare",
        "export-bundle",
        "ingest",
        "pack",
        "unpack",
    ):
        p = actions.add_parser(action)
        p.add_argument("--json", action="store_true")
        p.add_argument("--workspace", type=Path, default=Path.cwd())
        if action == "list-examples":
            continue
        if action == "init":
            p.add_argument("example_id", choices=EXAMPLES)
            p.add_argument("--project-id")
            continue
        if action in ("ingest", "unpack"):
            p.add_argument("source")
            p.add_argument("--project-id")
            if action == "ingest":
                p.add_argument("--repo", type=Path)
                p.add_argument("--title")
            continue
        p.add_argument("project_id")
        if action == "pack":
            p.add_argument("--out", required=True, type=Path)
            p.add_argument("--branch", action="append")
            p.add_argument("--no-runs", action="store_true")
        if action == "inspect":
            p.add_argument(
                "--allow-missing", action="store_true", help=argparse.SUPPRESS
            )
        if action in ("branch", "run"):
            p.add_argument("--expected-revision", type=int)
        if action == "branch":
            for flag in ("parent", "branch-id", "name", "params"):
                p.add_argument("--" + flag, required=True)
        if action in ("preview", "run"):
            p.add_argument("--branch", required=True)
        if action == "preview":
            p.add_argument("--compare-to")
        if action == "run":
            p.add_argument("--idempotency-key")
        if action == "compare":
            p.add_argument("branch_a")
            p.add_argument("branch_b")
        if action == "export-bundle":
            p.add_argument("--out-dir", required=True, type=Path)


def _branch(project, key):
    if key not in project["branches"]:
        raise ValueError(f"Unknown branch: {key}")
    return project["branches"][key]


def _run(store, project, args):
    if (
        not project["map"]["executable"]
        or project["map"]["nodes"][0]["id"] != "mate-selection"
    ):
        raise ValueError("Paper has no executable simulation")
    rule = _branch(project, args.branch)["parameters"]["rule"]
    record = {}
    if args.idempotency_key is not None:
        if not args.idempotency_key.strip():
            raise ValueError("Empty idempotency key")
        record["id"] = sha256(args.idempotency_key.encode()).hexdigest()

    # Compare-and-swap against the snapshot we searched. A concurrent replay
    # must see the winner even if the caller supplied the original revision.
    while True:
        if "id" in record:
            for run in project["runs"]:
                if run["id"] == record["id"]:
                    if run["branch_id"] != args.branch:
                        raise ValueError(
                            "Idempotency key already used on another branch"
                        )
                    return {"run": run, "revision": project["revision"]}
        rev = project["revision"]
        if args.expected_revision is not None and args.expected_revision != rev:
            raise RevisionConflictError(
                f"Expected revision {args.expected_revision}, found {rev}"
            )
        record["result"] = simulate_m2n2(rule)
        try:
            saved = store.record_run(project["id"], args.branch, record, rev)
            return {"run": saved["runs"][-1], "revision": saved["revision"]}
        except RevisionConflictError:
            project = store.load_project(project["id"])


def _compare(store, project, a, b):
    diff = store.diff_branches(project["id"], a, b)
    latest = {run["branch_id"]: run for run in project["runs"]}
    rows = []
    if a in latest and b in latest:
        left, right = (latest[key]["result"]["per_question"] for key in (a, b))
        rows = [
            {"question": x["question"], "before": x, "after": y, "changed": x != y}
            for x, y in zip(left, right, strict=True)
        ]
    return {
        "branch_a": a,
        "branch_b": b,
        "diff": diff,
        "per_question": rows,
        "runs": [latest.get(a), latest.get(b)],
    }


def _export(project, directory):
    # Never copy arbitrary parameters, runtime metadata, input files or credentials.
    sources = project["map"]["sources"]
    branches = {
        key: {
            "name": b["name"],
            "parent_branch_id": b["parent_branch_id"],
            "rule": b["parameters"].get("rule"),
        }
        for key, b in project["branches"].items()
    }
    runs = [
        {k: run[k] for k in ("id", "branch_id", "stale", "result")}
        for run in project["runs"]
    ]
    bundle = {
        "id": project["id"],
        "revision": project["revision"],
        "executable": project["map"]["executable"],
        "citations": sources,
        "branches": branches,
        "runs": runs,
    }
    lines = [
        f"# {project['map']['title']} ({project['id']})",
        "",
        "Read-only snapshot. Pair coverage does not predict merged model accuracy.",
        "",
        "## Citations",
    ]
    for s in sources:
        lines.append(
            f"- [{s['title']}]({s['url']}) §{s['section']} {s['equation']} {s['code_ref']} — {s['notes']}"
        )
    lines += ["", "## Branches"]
    for key, b in branches.items():
        lines.append(
            f"- {key} ({b['name']}) · parent {b['parent_branch_id']} · {b['rule']}"
        )
    lines += ["", "## Runs"]
    for run in runs:
        result = run["result"]
        lines.append(
            f"- {run['id']} · {run['branch_id']} · stale={run['stale']} · "
            f"{result['selected_candidate'] or result['probabilities']}"
        )
    directory.mkdir(parents=True, exist_ok=True)
    md, js = directory / "README.md", directory / "research-map.json"
    if any(p.exists() or p.is_symlink() for p in (md, js)):
        raise ValueError("Bundle files already exist")
    for path, content in (
        (md, "\n".join(lines)),
        (js, json.dumps(bundle, ensure_ascii=False, indent=2)),
    ):
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content + "\n")
    return {"markdown": str(md), "json": str(js)}


def _execute(args):
    store = ResearchMapStore(args.workspace)
    action = args.action
    if action == "list-examples":
        return {
            "examples": [
                {
                    "id": key,
                    "title": ex.title,
                    "executable": ex.executable,
                    "has_code": ex.has_code,
                }
                for key, factory in EXAMPLES.items()
                for ex in [factory()]
            ]
        }
    if action == "init":
        example = EXAMPLES[args.example_id]()
        example.id = args.project_id if args.project_id is not None else args.example_id
        return store.create_project(example)
    pid = args.project_id
    if action == "ingest":
        draft = ingest_paper_source(
            args.source, project_id=pid or "draft", repo_dir=args.repo, title=args.title
        )
        return store.create_project(draft)
    if action == "pack":
        return pack_experiment_bundle(
            store, pid, args.out, branch_ids=args.branch, include_runs=not args.no_runs
        )
    if action == "unpack":
        return unpack_experiment_bundle(args.source, args.workspace, project_id=pid)
    if action == "inspect":
        try:
            return store.check_staleness(pid)
        except FileNotFoundError:
            if args.allow_missing:
                return {"missing": True}
            raise
    project = store.load_project(pid)
    if action == "branch":
        patch = json.loads(args.params)
        if not isinstance(patch, dict):
            raise ValueError("Expected a JSON object")
        if (
            "rule" in patch
            and patch["rule"] not in m2n2_example().nodes[0].parameters["rules"]
        ):
            raise ValueError("Unknown selection rule")
        return store.create_branch(
            pid, args.parent, args.branch_id, args.name, patch, args.expected_revision
        )
    if action == "preview":
        branch = _branch(project, args.branch)
        base = args.compare_to or branch["parent_branch_id"] or args.branch
        return {
            "branch": branch,
            "compare_to": base,
            "citations": project["map"]["sources"],
            "diff": store.diff_branches(pid, base, args.branch),
        }
    if action == "run":
        return _run(store, project, args)
    if action == "compare":
        return _compare(store, project, args.branch_a, args.branch_b)
    return _export(project, args.out_dir)


def research_map_command(args):
    try:
        data = _execute(args)
    except (ValueError, OSError, KeyError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else str(exc))
        return 2
    print(json.dumps(data, ensure_ascii=False, indent=None if args.json else 2))
    return 0
