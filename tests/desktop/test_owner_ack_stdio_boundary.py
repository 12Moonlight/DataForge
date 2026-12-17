"""The normal frozen sidecar role cannot receive a native Owner commit.

This uses the packaged Python entrypoint and real stdio framing in memory, not
an installed app, a native peer, a worker or an authority fixture.
"""
import io
import json
from types import SimpleNamespace

from dataforge_workbench.desktop import __main__ as entry
from dataforge_workbench.desktop.protocol import PROTOCOL_VERSION, encode_frame, read_frame
from dataforge_workbench.local_serving_v11.desktop_stock_bootstrap import StockBootstrap


_TAG = bytes(range(16))
_COOKIE = 513
_BINARY_RECEIPT_SHAPE = b"DF-O1" + _TAG + _COOKIE.to_bytes(8, "big")
_HELLO = {"protocol": PROTOCOL_VERSION, "type": "hello"}
_OWNER_REQUEST = "d2272d3e-e3fa-4d12-9c50-a92b34403bc2"
_HEALTH_REQUEST = "b2e01ac6-4159-451d-a4c7-3cd81fc8f865"


def _json_frame(value):
    return encode_frame(json.dumps(value).encode())


def _request(request_id, method, payload):
    return _json_frame({
        "protocol": PROTOCOL_VERSION, "type": "request",
        "id": request_id, "method": method, "payload": payload,
    })


def _stdio_main(monkeypatch, incoming):
    output = io.BytesIO()
    adapter = entry.DesktopAdapter
    with monkeypatch.context() as patch:
        # Exercise the same main() used by PyInstaller; do not start the app,
        # worker subprocesses, or a descriptor transfer.
        patch.setattr(entry.sys, "frozen", True, raising=False)
        patch.setattr(entry.sys, "argv", ["dataforge-sidecar"])
        patch.setattr(entry.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(incoming)))
        patch.setattr(entry.sys, "stdout", SimpleNamespace(buffer=output))
        patch.setattr(entry, "DesktopAdapter", lambda: adapter(start_workers=False))
        status = entry.main()
    raw = output.getvalue()
    output.seek(0)
    frames = []
    while (frame := read_frame(output)) is not None:
        frames.append(json.loads(frame))
    return status, frames, raw


def _trace_stock_entry(monkeypatch):
    calls = []

    def denied_constructor(*args, **kwargs):
        calls.append(True)
        raise AssertionError("ordinary stdio reached private StockBootstrap")

    monkeypatch.setattr(StockBootstrap, "__init__", denied_constructor)
    return calls


def test_hello_cannot_select_private_owner_role(monkeypatch):
    calls = _trace_stock_entry(monkeypatch)
    status, frames, raw = _stdio_main(monkeypatch, _json_frame({
        **_HELLO, "role": "stock-owner", "tag": _TAG.hex(), "reader_cookie": _COOKIE,
    }))
    assert status == 2
    assert [frame["type"] for frame in frames] == ["response"]
    assert frames[0]["ok"] is False
    assert frames[0]["id"] is None
    assert [d["code"] for d in frames[0]["diagnostics"]] == ["DF622"]
    assert _TAG.hex().encode() not in raw
    assert b"stock-owner" not in raw
    assert calls == []


def test_ordinary_ready_does_not_allow_native_owner_ack_frames(monkeypatch):
    calls = _trace_stock_entry(monkeypatch)
    status, frames, raw = _stdio_main(
        monkeypatch, _json_frame(_HELLO) + encode_frame(_BINARY_RECEIPT_SHAPE)
        + _request(_OWNER_REQUEST, "native.owner.commit", {
            "tag": _TAG.hex(), "reader_cookie": _COOKIE,
        })
        + _request(_HEALTH_REQUEST, "health.ping", {}),
    )
    assert status == 0
    ready, packet_rejected, named_request_rejected, healthy = frames
    assert set(ready) == {"protocol", "type", "dataforge_version"}
    assert ready["type"] == "ready"
    assert packet_rejected["ok"] is False and packet_rejected["id"] is None
    assert [d["code"] for d in packet_rejected["diagnostics"]] == ["DF617"]
    assert named_request_rejected["ok"] is False and named_request_rejected["id"] == _OWNER_REQUEST
    assert [d["code"] for d in named_request_rejected["diagnostics"]] == ["DF619"]
    assert healthy["id"] == _HEALTH_REQUEST and healthy["result"]["state"] == "healthy"
    assert _BINARY_RECEIPT_SHAPE not in raw
    assert _TAG.hex().encode() not in raw
    assert b"native.owner.commit" not in raw
    assert calls == []
