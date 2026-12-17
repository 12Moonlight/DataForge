"""Local operator CLI. Policy files and token scope must come from a trusted caller."""

import argparse
import json
import time
from pathlib import Path

from ..agent_sandbox import (
    AgentTokenScope,
    SandboxedToolRunner,
    ToolCapabilityRule,
    authorize_tool_call,
)
from ..agent_sandbox.audit import receipt


def add_sandbox_subparsers(commands):
    sandbox = commands.add_parser("sandbox", help="check or run an opt-in agent tool")
    actions = sandbox.add_subparsers(dest="sandbox_command", required=True)
    for action in ("check", "run"):
        parser = actions.add_parser(action)
        parser.add_argument(
            "--policy",
            type=Path,
            required=True,
            help='trusted JSON containing "workspace" and a "tools" array of rules',
        )
        parser.add_argument("--tool", required=True)
        parser.add_argument(
            "--scope", choices=("chat_only", "tool_enabled"), default="chat_only"
        )
        parser.add_argument("--revoked", action="store_true")
        parser.add_argument("--json", action="store_true")
        if action == "check":
            parser.add_argument("--path", type=Path, help="check an absolute read path")
        else:
            parser.add_argument("--timeout-s", type=float)
            parser.add_argument(
                "args", nargs=argparse.REMAINDER, help="-- followed by exact arguments"
            )


def _sandbox_command(args, json_output):
    start = time.monotonic()
    token = AgentTokenScope(args.scope, "cli", args.revoked, (args.tool,))
    try:
        data = json.loads(args.policy.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError
        if "tools" in data:
            workspace = Path(data.get("workspace", args.policy.parent))
            rules = tuple(ToolCapabilityRule(**item) for item in data["tools"])
        else:
            workspace = args.policy.parent
            rules = (ToolCapabilityRule(**data),)
        runner = SandboxedToolRunner(workspace, rules)
        if args.sandbox_command == "run":
            argv = args.args[1:] if args.args[:1] == ["--"] else args.args
            result = runner.run(args.tool, token, argv, timeout_s=args.timeout_s)
        else:
            rule = runner.rules.get(args.tool)
            authorize_tool_call(
                rule, token, args.tool, read_paths=(args.path,) if args.path else ()
            )
            result = {
                "audit": receipt(
                    args.tool,
                    token,
                    "allowed",
                    "preflight",
                    start,
                    network_allowed=rule.allow_network,
                )
            }
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, PermissionError) and exc.errno is None
            else "invalid_policy"
        )
        result = {"audit": receipt(args.tool, token, "denied", reason, start)}
    ok = result["audit"]["decision"] == "allowed" and result.get("exit_code", 0) == 0
    print(json.dumps({"ok": ok, **result}, indent=None if json_output else 2))
    return 0 if ok else 1
