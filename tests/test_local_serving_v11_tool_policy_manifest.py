"""Canonical bytes only; no private signer, network or actual provider."""
import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from dataforge_workbench.local_serving_v11._tool_policy_manifest import _PolicyScope, _policy_signature_input
from dataforge_workbench.local_serving_v11._tool_provider import ToolProfile
from dataforge_workbench.local_serving_v11._tool_wire import ToolDeclaration
from dataforge_workbench.local_serving_v11.entrypoint import review_plan
from dataforge_workbench.local_serving_v11.linux_host import LinuxHost, Receipt
from dataforge_workbench.local_serving_v11.owner import Attempt, Binding, Owner


_DOMAIN = b"dataforge.desktop.selected-tool-policy.v1\0"
_BUILD = "e" * 40
_TOOL = "d" * 64


def _compact(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class PolicyBytesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.cutoff = self.loop.time() + 10.0
        self.binding = Binding(object(), object(), object(), object(), 1)
        self.plan = review_plan(config_sha256="a" * 64)
        # State-only fixture: no listener, real authority, GGUF or loaded worker.
        self.host = LinuxHost()
        self.host._loop, self.host._binding, self.host._plan = self.loop, self.binding, self.plan
        self.host._ready, self.host._pins, self.host._authority = True, object(), object()
        self.receipt = self.host._receipt = Receipt(
            1, 2, 10001, 3, "/unused.gguf", "synthetic", "b" * 64, 4, 1)
        self.owner = Owner(self.binding, self.plan, self.host)
        self.attempt = Attempt(self.binding)
        self.profile = ToolProfile(self.binding, self.plan, self.receipt.loaded_at,
                                   self.receipt.receipt_sha256, _TOOL, "synthetic")
        self.decl = ToolDeclaration("add", (("x", 0, 9), ("y", 0, 9)))
        self.scope = _PolicyScope(self.owner, self.host, self.receipt, self.host._authority,
                                  self.host._pins, self.profile, self.attempt, self.decl,
                                  _BUILD, self.loop, self.cutoff)

    def fields(self):
        p = self.plan
        return {
            "distribution_build_sha": _BUILD,
            "runtime": {
                "build": p.runtime_build, "commit": p.runtime_commit,
                "archive_sha256": p.archive_sha256, "members_sha256": p.manifest_sha256,
                "executable_sha256": p.executable_sha256, "model_sha256": p.model_sha256,
                "effective_config_sha256": p.config_sha256,
                "chat_template_sha256": p.template_sha256, "effective_tool_template_sha256": _TOOL,
            },
            "policy": {"transport": "ipv4-loopback", "remote_fallback": False,
                       "execution": "client-only", "parallel": False},
            "tools": [{"type": "function", "function": {
                "name": "add", "strict": True,
                "parameters": {"type": "object", "required": ["x", "y"],
                               "additionalProperties": False,
                               "properties": {
                                   name: {"type": "integer", "minimum": 0, "maximum": 9}
                                   for name in ("x", "y")
                               }},
            }}],
        }

    def message(self, fields=None, *, domain=_DOMAIN):
        return domain + _compact(self.fields() if fields is None else fields) + b"\n"

    def read(self, raw=None, **changes):
        fields = dict(expected=self.scope, owner=self.owner, attempt=self.attempt)
        return _policy_signature_input(self.message() if raw is None else raw, **(fields | changes))

    async def test_only_the_original_bytes_return_for_a_later_signature_check(self):
        raw = self.message()
        self.assertIs(self.read(raw), raw)
        self.assertIs(type(self.read(raw)), bytes)
        self.assertNotIn(b"receipt", raw)
        self.assertNotIn(b"cutoff", raw)
        self.assertNotIn(b"session", raw)
        self.assertIsNone(self.read(expected=None))

    async def test_build_and_archive_assertions_are_not_policy_messages(self):
        for foreign in (b"dataforge.desktop.build-release.v1\0", b"dataforge.desktop.installed-inventory.v1\0"):
            self.assertIsNone(self.read(self.message(domain=foreign)))
        build_only = {"distribution_build_sha": _BUILD, "archive_sha256": self.plan.archive_sha256}
        self.assertIsNone(self.read(self.message(build_only)))

    async def test_same_build_rejects_each_changed_effective_pin(self):
        for name in ("model_sha256", "executable_sha256", "effective_config_sha256",
                     "chat_template_sha256", "effective_tool_template_sha256", "members_sha256"):
            with self.subTest(field=name):
                data = self.fields()
                data["runtime"][name] = "f" * 64
                self.assertIsNone(self.read(self.message(data)))

    async def test_policy_flags_and_declaration_are_exact_not_legacy_defaults(self):
        for field, wrong in (("remote_fallback", True), ("parallel", True),
                             ("execution", "server"), ("transport", "unknown")):
            with self.subTest(field=field):
                data = self.fields()
                data["policy"][field] = wrong
                self.assertIsNone(self.read(self.message(data)))
        data = self.fields()
        data["tools"][0]["function"]["parameters"]["properties"]["x"]["maximum"] = 10
        self.assertIsNone(self.read(self.message(data)))
        data = self.fields()
        data["tools"][0]["function"]["description"] = "not a canonical policy field"
        self.assertIsNone(self.read(self.message(data)))

    async def test_canonical_only_no_duplicate_fields_trailing_bytes_or_wrong_representation(self):
        raw = self.message()
        class BytesLike(bytes):
            pass

        malformed = (raw + b"\n", raw.replace(b'"policy":', b'"policy" :'),
                     raw.replace(b'"remote_fallback":false', b'"remote_fallback":false,"remote_fallback":false'),
                     raw[:-2] + b',"Extra":true}\n', b"x" * 8193, BytesLike(raw), bytearray(raw))
        for altered in malformed:
            with self.subTest(value_type=type(altered), length=len(altered)):
                self.assertIsNone(self.read(altered))

    async def test_equal_binding_is_not_the_original_owner_or_attempt(self):
        other = Owner(self.binding, self.plan, self.host)
        self.assertIsNone(self.read(owner=other))
        self.assertIsNone(self.read(attempt=Attempt(self.binding)))
        self.assertIs(type(self.read()), bytes)

    async def test_equal_receipt_or_replaced_authority_cannot_pass(self):
        self.host._receipt = replace(self.receipt)
        self.assertEqual(self.host._receipt, self.receipt)
        self.assertIsNone(self.read())
        self.host._receipt = self.receipt
        self.host._authority = object()
        self.assertIsNone(self.read())
        self.host._authority = self.scope.authority
        self.host._pins = object()
        self.assertIsNone(self.read())

    async def test_cutoff_equality_or_loss_before_final_check_never_yields_bytes(self):
        raw = self.message()
        with patch.object(self.loop, "time", return_value=self.cutoff):
            self.assertIsNone(self.read(raw))
        with patch.object(self.loop, "time", side_effect=[self.cutoff - 1.0, self.cutoff]):
            self.assertIsNone(self.read(raw))
        self.owner._closing = True
        self.assertIsNone(self.read(raw))

    async def test_foreign_running_loop_does_not_consume_valid_original_scope(self):
        async def foreign():
            return self.read()
        self.assertIsNone(await asyncio.to_thread(lambda: asyncio.run(foreign())))
        self.assertIs(type(self.read()), bytes)

    async def test_partial_policy_input_cannot_add_scope_or_replace_expected_build(self):
        raw = self.message()
        self.assertIsNone(self.read(raw, expected=replace(self.scope, distribution_build_sha="f" * 40)))
        self.assertIsNone(self.read(raw, expected=replace(
            self.scope, profile=replace(self.profile, tool_template_sha256="f" * 64))))
        self.assertIsNone(self.read(raw, expected=replace(self.scope, cutoff=float("inf"))))
