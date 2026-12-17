"""Trusted policies contain complete argv arrays, never shell strings.

Only {read_path} and {write_path} slots can vary. The caller supplies the
arguments after argv[0]. A check without arguments checks capability only.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..security.paths import (
    contained_destination,
    regular_artifact_mode,
    reject_link_ancestors,
)


@dataclass(frozen=True)
class ToolCapabilityRule:
    tool_name: str
    command_allowlist: tuple[tuple[str, ...], ...]
    read_roots: tuple[Path, ...] = ()
    write_roots: tuple[Path, ...] = ()
    allow_network: bool = False
    timeout_s: float = 10.0
    max_output_bytes: int = 65536
    allowed_env_keys: tuple[str, ...] = ()

    def __post_init__(self):
        if not re.fullmatch(r"[\w.-]{1,128}", self.tool_name):
            raise ValueError("invalid_tool")
        if (
            type(self.allow_network) is not bool
            or not valid_timeout(self.timeout_s)
            or type(self.max_output_bytes) is not int
            or self.max_output_bytes <= 0
        ):
            raise ValueError("invalid_limits")
        for key in (
            "command_allowlist",
            "read_roots",
            "write_roots",
            "allowed_env_keys",
        ):
            values = getattr(self, key)
            if not isinstance(values, (list, tuple)):
                raise TypeError("invalid_list")
            if key.endswith("_roots"):
                values = tuple(map(Path, values))
            elif key == "command_allowlist":
                for cmd in values:
                    if (
                        not isinstance(cmd, (list, tuple))
                        or not cmd
                        or not all(isinstance(s, str) and "\0" not in s for s in cmd)
                        or not Path(cmd[0]).is_absolute()
                        or ".." in Path(cmd[0]).parts
                    ):
                        raise ValueError("invalid_command")
                values = tuple(map(tuple, values))
            elif not all(isinstance(s, str) for s in values):
                raise ValueError("invalid_environment")
            object.__setattr__(self, key, tuple(values))


def valid_timeout(value):
    return type(value) in (float, int) and 0 < value <= sys.float_info.max


@dataclass(frozen=True)
class AgentTokenScope:
    scope: Literal["chat_only", "tool_enabled"]
    token_id: str
    revoked: bool = False
    allowed_tools: tuple[str, ...] = ()


def _check_path(path: Path, roots: tuple[Path, ...], write: bool):
    if (
        not path.is_absolute()
        or ".." in path.parts
        or any(p.casefold() == ".secrets" for p in path.parts)
    ):
        raise ValueError
    for root in roots:
        if not path.is_relative_to(root):
            continue
        if (
            path != root
            and contained_destination(root, path.relative_to(root).as_posix()) != path
        ):
            raise ValueError
        try:
            mode = path.lstat()
        except FileNotFoundError:
            if not write:
                raise
            reject_link_ancestors(path.parent)
        else:
            regular_artifact_mode(mode)
            reject_link_ancestors(path)
        return
    raise ValueError


def authorize_tool_call(
    rule: ToolCapabilityRule | None,
    token: AgentTokenScope,
    tool_name: str,
    args: tuple[str, ...] | None = None,
    *,
    read_paths=(),
    write_paths=(),
    network: bool = False,
) -> tuple[str, ...]:
    """Return the authorized command (empty for preflight), or raise PermissionError."""
    if token.revoked is not False:
        raise PermissionError("revoked")
    if token.scope != "tool_enabled":
        raise PermissionError("scope_denied")
    if (
        not isinstance(token.token_id, str)
        or not token.token_id.strip()
        or not isinstance(token.allowed_tools, tuple)
        or tool_name not in token.allowed_tools
        or not rule
        or rule.tool_name != tool_name
        or not rule.command_allowlist
    ):
        raise PermissionError("tool_denied")
    if network is not False and not rule.allow_network:
        raise PermissionError("network_denied")
    try:
        for root in (*rule.read_roots, *rule.write_roots):
            if (
                not root.is_absolute()
                or ".." in root.parts
                or any(p.casefold() == ".secrets" for p in root.parts)
            ):
                raise ValueError
            reject_link_ancestors(root)
            if not root.is_dir():
                raise ValueError
        for path in read_paths:
            _check_path(Path(path), rule.read_roots, False)
        for path in write_paths:
            _check_path(Path(path), rule.write_roots, True)
        if args is None:
            return ()
        if not all(isinstance(arg, str) and "\0" not in arg for arg in args):
            raise ValueError
        for cmd in rule.command_allowlist:
            if len(cmd) != len(args) + 1:
                continue
            for pattern, arg in zip(cmd[1:], args):
                if pattern == "{write_path}":
                    _check_path(Path(arg), rule.write_roots, True)
                elif pattern == "{read_path}":
                    _check_path(Path(arg), rule.read_roots, False)
                elif pattern != arg:
                    break
                else:
                    # Fixed path literals (including --option=/path) need grants too.
                    value = (
                        arg.partition("=")[2]
                        if arg.startswith("-") and "=" in arg
                        else arg
                    )
                    if "/" in value or "\\" in value or value in (".", ".."):
                        _check_path(Path(value), rule.read_roots, False)
            else:
                return (cmd[0], *args)
    except (OSError, ValueError, RuntimeError, TypeError):
        raise PermissionError("path_denied") from None
    raise PermissionError("command_denied")
