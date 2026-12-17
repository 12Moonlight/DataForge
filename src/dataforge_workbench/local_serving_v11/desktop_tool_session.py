"""Bind private selected-tool authorization to an existing enrolled profile.

This is the listener/credential half, not a provider issuer, HTTP route, or
an assertion about a client's effective fallback policy. An approved text
connection profile is necessary here but cannot confer native tool admission.
"""
from __future__ import annotations

import asyncio
import math

from ._tool_provider import ToolLoad, ToolProfile
from ._tool_runtime import SelectedToolRuntime
from .desktop_serve_attachment import _ServeAttachment, _socket_stamp
from .owner import Unavailable, _hex
from .server import _ProfileGrant, _ProfileTicket


class _ProfileAuthorization:
    """Retain the original enrolled row, never its bearer or digest."""

    __slots__ = ("_attachment", "_grant", "_plan", "_deadline")

    def __init__(self, attachment, grant, plan, deadline):
        self._attachment, self._grant, self._plan = attachment, grant, plan
        self._deadline = deadline

    def current(self):
        a = self._attachment
        gateway = a._gateway
        try:
            if (asyncio.get_running_loop() is not a._loop
                    or not a._loop.time() < self._deadline
                    or a._spent or not a._same() or not gateway._enabled
                    or gateway._stop_task is not None or not a._host._ready
                    or not a._owner._enabled or a._owner._closing or a._owner._failed
                    or a._owner._plan is not self._plan or a._host._plan is not self._plan
                    or not a._server.is_serving()
                    or gateway.base_url != f"http://127.0.0.1:{a._stamp[3]}/v1"):
                return False
            current, = a._server.sockets
            return (_socket_stamp(current) == a._stamp
                    and any(row is self._grant and digest in gateway._keys
                            for digest, row in gateway._profile_grants.items())
                    and a._loop.time() < self._deadline)
        except (OSError, RuntimeError, ValueError):
            return False

    def __call__(self, digest):
        if type(digest) is not bytes or len(digest) != 32 or not self.current():
            return False
        gateway = self._attachment._gateway
        return (gateway._profile_grants.get(digest) is self._grant
                and gateway._authorized(digest)
                and self._attachment._loop.time() < self._deadline)


def _open_selected_profile_runtime(attachment, *, epoch, ticket, profile, deadline):
    """Narrow an already selected native runtime; never enroll a client.

    Only the original trusted Owner loop can use this binding. The caller
    must supply its existing selected ToolProfile and original cutoff; the
    retained native authority must still independently observe the effective
    tool template and admit each original exact worker attempt.
    """
    try:
        if (type(attachment) is not _ServeAttachment or epoch is not attachment.epoch
                or type(ticket) is not _ProfileTicket or type(profile) is not ToolProfile
                or type(deadline) is not float or not math.isfinite(deadline)
                or asyncio.get_running_loop() is not attachment._loop
                or not attachment._loop.time() < deadline
                or profile.binding is not attachment._binding
                or profile.plan is not attachment._owner._plan):
            raise Unavailable()
        row = next((row for row in attachment._gateway._profile_grants.values()
                    if row.ticket is ticket), None)
        if (type(row) is not _ProfileGrant or row.source is not attachment._owner
                or row.model != ("df-" + profile.plan.model_sha256, profile.loaded_at)):
            raise Unavailable()
        authorization = _ProfileAuthorization(attachment, row, profile.plan, deadline)
        if not authorization.current() or not _hex(profile.tool_template_sha256):
            raise Unavailable()
        runtime = SelectedToolRuntime(attachment._host, profile,
                                      authorized=authorization, deadline=deadline)
        observed = runtime._load(profile.binding)
        if (type(observed) is not ToolLoad or not _hex(observed.tool_template_sha256)
                or observed.tool_template_sha256 != profile.tool_template_sha256
                or not authorization.current()):
            raise Unavailable()
        return runtime
    except (Exception, asyncio.CancelledError):
        raise Unavailable() from None
