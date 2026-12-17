"""Join approved DF-031 first POST to a *separate* bounded DF-032 tool trial.

Validate normalized, independently witnessed metadata, not raw protocol,
signatures, attribution or execution. Nothing here issues tool permission,
accepts a live response, launches a model, or changes the stock HTTP route.
"""
from __future__ import annotations

from dataclasses import dataclass

from check_hermes_first_post_binding import (
    ApprovedFirstPost, _HOST_MAX, _IDENTITY, _PINS, _json, _native_label, verify_first_post,
)
from check_hermes_offline_receipt import (
    _MAX_BYTES as _TEXT_MAX, _SCOPE, _enum, _int, _label, _row, _scope, _sha, _tri,
)

_SCHEMA = "dataforge.private-tool-trial-receipt.v1"
_MAX_BYTES = 8192


@dataclass(frozen=True, slots=True, repr=False)
class ApprovedToolTrial:
    """Out-of-band approval; never derive these values from witness JSON."""

    first_post: ApprovedFirstPost
    network_scope: str
    worker_listener_id: str
    worker_port: int
    call_attempt_id: str
    continuation_attempt_id: str
    selected_policy_sha256: str
    chat_template_sha256: str
    private_trial_approved: bool = False


class _Unobserved(ValueError):
    pass


def _result(status, reason):
    return {"status": status, "reason": reason, "execution_by_verifier": "NOT_RUN",
            "provenance": "EXTERNAL_REQUIRED", "tool_execution": "NOT_VERIFIED"}


def _affirm(*values):
    states = tuple(_tri(value) for value in values)
    if any(value is False for value in states):
        raise ValueError
    if any(value is None for value in states):
        raise _Unobserved


def _selection(value, expected):
    value = _row(value, " ".join(expected))
    for field in value:
        if value[field] is None:
            raise _Unobserved
        if field in _IDENTITY:
            _native_label(field, value[field])
        else:
            _sha(value[field])
    if value != expected:
        raise ValueError


def verify_tool_trial(*, approved, text_receipt, first_host_witness, tool_witness):
    """Never accept opaque digests/labels alone as proof of a real tool trial."""
    if approved is None or tool_witness is None:
        return _result("HOLD", "independent_tool_evidence_missing")
    try:
        if (type(approved) is not ApprovedToolTrial
                or type(approved.private_trial_approved) is not bool):
            raise ValueError
        if not approved.private_trial_approved:
            return _result("HOLD", "private_tool_trial_not_approved")
        first = approved.first_post
        if type(first) is not ApprovedFirstPost:
            raise ValueError
        prior = verify_first_post(approved=first, text_receipt=text_receipt,
                                  host_witness=first_host_witness)
        if prior["status"] != "BINDING_RECEIPT_PASS":
            return _result(prior["status"], "first_text_binding_not_established")

        scope = _scope({key: getattr(first, key) for key in _SCOPE.split()})
        picked = {key: getattr(first, key) for key in (*_PINS, *_IDENTITY)}
        picked.update(selected_policy_sha256=_sha(approved.selected_policy_sha256),
                      chat_template_sha256=_sha(approved.chat_template_sha256))
        network = _label(approved.network_scope)
        listener = _label(approved.worker_listener_id)
        worker_port = _int(approved.worker_port, 1, 65535)
        call_attempt = _label(approved.call_attempt_id)
        next_attempt = _label(approved.continuation_attempt_id)
        if (listener == first.listener_id or worker_port == first.issued_port
                or len({first.attempt_id, call_attempt, next_attempt}) != 3):
            raise ValueError
        expected_route = f"http://127.0.0.1:{first.issued_port}/v1"
        worker_url = f"http://127.0.0.1:{worker_port}/v1"
        text = _json(text_receipt, _TEXT_MAX)
        old_dispatch = text["dispatch"]["dispatch_id"]
        w = _row(_json(tool_witness, _MAX_BYTES),
                 "schema scope parent_dispatch_id command continuity network call result continuation")
        if (w["schema"] != _SCHEMA or _scope(w["scope"]) != scope
                or _label(w["parent_dispatch_id"]) != old_dispatch):
            raise ValueError

        cmd = _row(w["command"], "started_ns finished_ns outcome exit_code")
        start, end = _int(cmd["started_ns"]), _int(cmd["finished_ns"])
        if (not text["command"]["finished_ns"] <= start < end < first.cutoff_ns
                or _enum(cmd["outcome"], "exited", "timed_out", "interrupted") != "exited"):
            raise ValueError
        if cmd["exit_code"] is None:
            raise _Unobserved
        if _int(cmd["exit_code"], -255, 255) != 0:
            raise ValueError
        c = _row(w["continuity"], "basis observed_from_ns observed_through_ns "
                 "selection_continuous same_original_owner_loop policy_signature_verified selected")
        if _enum(c["basis"], "trusted_native_observation", "declared_policy") != "trusted_native_observation":
            raise _Unobserved
        _selection(c["selected"], picked)
        _affirm(c["selection_continuous"], c["same_original_owner_loop"], c["policy_signature_verified"])
        native = _json(first_host_witness, _HOST_MAX)
        if (not _int(c["observed_from_ns"]) <= _int(native["tool_policy_observed_ns"])
                or _int(c["observed_through_ns"]) < end):
            raise _Unobserved

        egress = _row(w["network"], "scope observed_from_ns observed_through_ns "
                      "non_loopback_attempts complete blocked_non_loopback client_tree_covered "
                      "host_runtime_tree_covered")
        if _label(egress["scope"]) != network:
            raise ValueError
        if egress["non_loopback_attempts"] is None:
            raise _Unobserved
        if _int(egress["non_loopback_attempts"]) != 0:
            raise ValueError
        _affirm(egress["complete"], egress["blocked_non_loopback"],
                egress["client_tree_covered"], egress["host_runtime_tree_covered"])
        if not _int(egress["observed_from_ns"]) <= start < end <= _int(egress["observed_through_ns"]):
            raise _Unobserved

        def phase(row, *, attempt, terminal):
            phase = _row(row, "attempt_id dispatch_id request_scope_verified selected "
                         "route_basis effective_base_url worker_base_url network_scope effective_fallback_count "
                         "worker_listener_id route_observed_ns admitted_ns idle_ns finished_ns "
                         "terminal native_idle_exact exact_body_admitted response_model_id")
            if (_label(phase["attempt_id"]) != attempt or phase["effective_base_url"] != expected_route
                    or phase["worker_base_url"] != worker_url
                    or _label(phase["network_scope"]) != network
                    or _label(phase["worker_listener_id"]) != listener
                    or phase["response_model_id"] != "df-" + first.model_sha256):
                raise ValueError
            _enum(phase["terminal"], *terminal)
            if _enum(phase["route_basis"], "trusted_effective_request_observation",
                     "declared_profile") != "trusted_effective_request_observation":
                raise _Unobserved
            _selection(phase["selected"], picked)
            if phase["effective_fallback_count"] is None:
                raise _Unobserved
            if _int(phase["effective_fallback_count"]) != 0:
                raise ValueError
            _affirm(phase["request_scope_verified"], phase["native_idle_exact"],
                    phase["exact_body_admitted"])
            route, admission, idle, done = (_int(phase[key]) for key in
                                            ("route_observed_ns", "admitted_ns", "idle_ns", "finished_ns"))
            if not start <= route < admission < idle <= done < end:
                raise ValueError
            return _label(phase["dispatch_id"]), route, done

        first_call = _row(w["call"], "phase call_id")
        call_id = _label(first_call["call_id"])
        call_dispatch, _, published = phase(first_call["phase"], attempt=call_attempt,
                                             terminal=("tool_calls",))
        accepted = _row(w["result"], "attempt_id call_id accepted_ns caller_and_credential_match "
                        "client_result_consumed_once server_tool_executed")
        if (_label(accepted["attempt_id"]) != call_attempt or _label(accepted["call_id"]) != call_id
                or _tri(accepted["server_tool_executed"]) is True):
            raise ValueError
        if accepted["server_tool_executed"] is None:
            raise _Unobserved
        _affirm(accepted["caller_and_credential_match"], accepted["client_result_consumed_once"])
        accepted_ns = _int(accepted["accepted_ns"])
        followup = _row(w["continuation"], "phase consumed_call_id normal_text")
        if _label(followup["consumed_call_id"]) != call_id:
            raise ValueError
        _affirm(followup["normal_text"])
        reply_dispatch, next_route, _ = phase(followup["phase"], attempt=next_attempt,
                                               terminal=("stop", "length"))
        if not published < accepted_ns < next_route or len({old_dispatch, call_dispatch, reply_dispatch}) != 3:
            raise ValueError
        return _result("CONSISTENT", "bounded_tool_trial_receipts_agree")
    except _Unobserved:
        return _result("HOLD", "trusted_tool_observation_incomplete")
    except (ValueError, RecursionError):
        return _result("REJECT", "invalid_or_mismatched_tool_trial")
