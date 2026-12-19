"""Regression coverage for GGUF chat template inspection."""

import struct

import pytest

from dataforge_workbench.security.supply_chain import scan_gguf_metadata


def _string(text):
    raw = text.encode()
    return struct.pack("<Q", len(raw)) + raw


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("template,blocked", [
    ("{% set ns = namespace(multi_step_tool=true) %}", False),
    ("{% set ns = namespace (seen=false) %}{% set ns.seen = true %}{{ ns.seen }}", False),
    ("{{ messages | map(attribute='content') | list }}", False),
    ("{{ cycler.__init__.__globals__ }}", True),
    ("{{ lipsum.__globals__ }}", True),
    ("{{ namespace.__init__.__globals__ }}", True),
    ("{{ namespace['__init__'] }}", True),
    ("{{ namespace [key] }}", True),
    ("{{ namespace . __name__ }}", True),
    ("{{ ''|attr('__class__') }}", True),
    ("{{ joiner() }}", True),
    ("{{ cycler(1) }}", True),
    ("{{ lipsum[0] }}", True),
    ("{{ messages|map(attribute='__class__') }}", True),
    ("{{ '__cla' ~ 'ss__' }}", True),
    ("{{ eval(x) }}", True),
])
def test_gguf_template(tmp_path, version, template, blocked):
    path = tmp_path / "model.gguf"
    path.write_bytes(
        struct.pack("<4sIQQ", b"GGUF", version, 1, 3)
        + _string("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 2) + _string("a") + _string("b")
        + _string("tokenizer.ggml.token_type") + struct.pack("<IIQii", 9, 5, 2, 1, 1)
        + _string("tokenizer.chat_template") + struct.pack("<I", 8) + _string(template)
    )
    findings = scan_gguf_metadata(path)
    if blocked:
        assert any(f.code == "CHAT_TEMPLATE_SSTI" and f.severity == "CRITICAL" for f in findings)
    else:
        assert findings == []
