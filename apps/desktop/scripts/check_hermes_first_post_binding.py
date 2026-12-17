"""Join existing DF-031 observations to independently retained host approval.

Pure data verification only: no IO, network/device access, Hermes invocation
or credential collection. The trusted operator must supply approval separately
and establish witness origin and the common monotonic clock. A pass is only
consistent text-only first-POST evidence joined to a selected tool policy.
This module cannot approve, enable, execute or verify a real tool call.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from check_hermes_offline_receipt import (
    _MAX_BYTES as _TEXT_MAX, _SCOPE, _distinct_pairs, _enum, _evaluate,
    _int, _label, _not_json_constant, _row, _scope, _sha, _tri,
)

_HOST_SCHEMA = "dataforge.hermes-first-post-binding.v1"
_HOST_MAX = 4096
_PINS = ("model_sha256", "runtime_executable_sha256", "effective_config_sha256",
         "effective_tool_template_sha256")
_IDENTITY = ("owner_instance", "worker_instance")
_PLAN = ("issued_port", "model_sha256", "client_image_sha256", "profile_sha256", "cutoff_ns")
_FIELDS = ("schema scope dispatch_id basis admitted_ns tool_policy_observed_ns "
           "stable_through_ns selected selected_policy_continuous observed_policy "
           "request_authenticated request_tools_present")


@dataclass(frozen=True, slots=True, repr=False)
class ApprovedFirstPost:
    """Independent owner approval supplied outside the two witness documents.

    Labels are opaque externally bound values, not PIDs, keys or fingerprints.
    A text route cannot opt into an unapproved tool profile by adding fields.
    """
    run_id: str
    client_instance: str
    listener_id: str
    generation: int
    attempt_id: str
    issued_port: int
    model_sha256: str
    client_image_sha256: str
    profile_sha256: str
    cutoff_ns: int
    owner_instance: str
    worker_instance: str
    runtime_executable_sha256: str
    effective_config_sha256: str
    effective_tool_template_sha256: str
    selected_tool_profile_approved: bool = False


def _result(status, reason):
    return {"status": status, "reason": reason, "execution_by_verifier": "NOT_RUN",
            "tool_execution": "NOT_VERIFIED"}


def _native_label(key, value):
    prefix = key.split("_", 1)[0]
    if type(value) is not str or re.fullmatch(prefix + r"-[a-z0-9]{1,24}", value) is None:
        raise ValueError
    return value


def _json(raw, limit):
    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        raise ValueError
    return json.loads(raw.decode("ascii"), object_pairs_hook=_distinct_pairs,
                      parse_constant=_not_json_constant)


def verify_first_post(*, approved, text_receipt, host_witness):
    """Return fixed limited diagnostics; do not echo any supplied values."""
    if approved is None or text_receipt is None or host_witness is None:
        return _result("HOLD", "independent_evidence_missing")
    try:
        if type(approved) is not ApprovedFirstPost or type(approved.selected_tool_profile_approved) is not bool:
            raise ValueError
        if not approved.selected_tool_profile_approved:
            return _result("HOLD", "selected_tool_profile_not_approved")
        scope = _scope({key: getattr(approved, key) for key in _SCOPE.split()})
        expected = {key: _sha(getattr(approved, key)) for key in _PINS}
        if len(set(expected.values())) != len(expected):
            raise ValueError
        expected.update({key: _native_label(key, getattr(approved, key)) for key in _IDENTITY})
        _sha(approved.client_image_sha256)
        _sha(approved.profile_sha256)
        _int(approved.issued_port, 1, 65535)
        _int(approved.cutoff_ns, 1)

        text = _json(text_receipt, _TEXT_MAX)
        prior = _evaluate(text)
        if prior["status"] != "RECEIPT_PASS":
            return _result(prior["status"], "text_receipt_not_established")
        plan = text["plan"]
        if (_scope(plan["scope"]) != scope
                or any(plan[key] != getattr(approved, key) for key in _PLAN)):
            return _result("REJECT", "text_plan_differs_from_approval")
        # `_evaluate` already fenced no fallback, unchanged effective route,
        # complete observation of both process trees, and first text POST.
        dispatch = text["dispatch"]
        w = _row(_json(host_witness, _HOST_MAX), _FIELDS)
        if w["schema"] != _HOST_SCHEMA or _scope(w["scope"]) != scope:
            return _result("REJECT", "host_scope_mismatch")
        if _enum(w["basis"], "declared_policy", "trusted_native_observation") != "trusted_native_observation":
            return _result("HOLD", "host_policy_not_observed")
        if _label(w["dispatch_id"]) != dispatch["dispatch_id"]:
            return _result("REJECT", "host_post_mismatch")
        allowed = _tri(w["request_authenticated"])
        has_tools = _tri(w["request_tools_present"])
        if allowed is False or has_tools is True:
            return _result("REJECT", "host_request_outside_text_probe")
        if allowed is None or has_tools is None:
            return _result("HOLD", "host_dispatch_unobserved")

        selected = _row(w["selected"], " ".join((*_PINS, *_IDENTITY)))
        if any(selected[key] is None for key in expected):
            return _result("HOLD", "selected_host_pins_unobserved")
        for key in _PINS:
            _sha(selected[key])
        for key in _IDENTITY:
            _native_label(key, selected[key])
        if selected != expected:
            return _result("REJECT", "selected_host_pin_mismatch")
        policy = w["observed_policy"]
        if policy is None:
            return _result("HOLD", "selected_tool_policy_unobserved")
        if _enum(policy, "text_only", "bounded_one_integer_client_only") == "text_only":
            return _result("REJECT", "selected_tool_policy_unavailable")

        continuity = _tri(w["selected_policy_continuous"])
        if continuity is False:
            return _result("REJECT", "selected_host_retired")
        if continuity is None:
            return _result("HOLD", "selected_host_continuity_unobserved")
        ts = _int(w["tool_policy_observed_ns"])
        admit = _int(w["admitted_ns"])
        stable_through = _int(w["stable_through_ns"])
        if not (text["command"]["started_ns"] <= ts < dispatch["at_ns"] <= admit
                < text["text"]["finished_ns"] <= stable_through
                <= text["command"]["finished_ns"] < approved.cutoff_ns):
            return _result("REJECT", "host_witness_outside_original_window")
        return _result("BINDING_RECEIPT_PASS", "consistent_first_text_post_selected_policy")
    except (ValueError, RecursionError):
        return _result("REJECT", "invalid_binding_evidence")
