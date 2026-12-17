"""DF-002: the desktop request must reach the real objective-aware estimator."""

import json
import unittest
from uuid import uuid4

from dataforge_workbench.desktop.adapter import DesktopAdapter
from dataforge_workbench.desktop.errors import ProtocolFault
from dataforge_workbench.desktop.protocol import PROTOCOL_VERSION, parse_request
from dataforge_workbench.studio.models import StudioError
from dataforge_workbench.studio.preflight import estimate_training_vram


class DesktopVramObjectiveTests(unittest.TestCase):
    def setUp(self):
        self.adapter = DesktopAdapter(start_workers=False)
        self.addCleanup(self.adapter.close, wait=False)

    def request(self, **extra):
        frame = {
            "protocol": PROTOCOL_VERSION,
            "type": "request",
            "id": str(uuid4()),
            "method": "studio.estimate_vram",
            "payload": {
                "base_model": "acme/Qwen-7B",
                "target_family": "text_causal",
                "available_vram_gb": "16",
                "known_model_params_b": "7",
                "pro_config": {"quantization_mode": "4bit", "gradient_checkpointing": "standard"},
                **extra,
            },
        }
        return self.adapter.dispatch(parse_request(json.dumps(frame).encode()))

    def test_objectives_match_preflight_with_identical_settings(self):
        results = {}
        for objective in ("sft", "dpo", "orpo"):
            with self.subTest(objective=objective):
                results[objective] = self.request(objective=objective)
                expected = estimate_training_vram(
                    base_model="acme/Qwen-7B", known_model_params_b=7, available_vram_gb=16,
                    quantization_mode="4bit", gradient_checkpointing="standard",
                    objective=objective,
                )
                self.assertEqual(results[objective], expected)
        for key in ("min_gb", "max_gb"):
            self.assertLess(results["sft"][key], results["orpo"][key])
            self.assertLess(results["orpo"][key], results["dpo"][key])
        self.assertEqual(self.request(), results["sft"])

    def test_health_opt_in_is_literal_true(self):
        frame = {"protocol": PROTOCOL_VERSION, "type": "request", "id": str(uuid4()),
                 "method": "health.ping", "payload": {}}
        health = self.adapter.dispatch(parse_request(json.dumps(frame).encode()))
        self.assertIs(health["vram_objective"], True)

    def test_conflicting_family_and_objective_never_produce_a_range(self):
        for family in ("text_mlx", "text_seq2seq"):
            self.assertEqual(self.request(target_family=family, objective="sft"), self.request(target_family=family))
            for objective in ("dpo", "orpo"):
                with self.subTest(family=family, objective=objective):
                    with self.assertRaises(ProtocolFault) as fault:
                        self.request(target_family=family, objective=objective)
                    self.assertEqual(fault.exception.code, "DF618")
                    with self.assertRaises(StudioError) as core:
                        estimate_training_vram(base_model="acme/Qwen-7B", target_family=family, objective=objective,
                                               known_model_params_b=7, available_vram_gb=16,
                                               quantization_mode="4bit", gradient_checkpointing="standard")
                    self.assertEqual(core.exception.code, "DF618")

    def test_seq2seq_model_name_cannot_claim_a_causal_preference_estimate(self):
        for objective in ("dpo", "orpo"):
            with self.assertRaises(ProtocolFault) as fault:
                self.request(base_model="facebook/nllb-200-distilled-600M", objective=objective)
            self.assertEqual(fault.exception.code, "DF618")

    def test_invalid_objectives_do_not_fall_back_to_sft(self):
        for value in ("", "DPO", "unknown", None, True, 0, [], {}):
            with self.subTest(value=value), self.assertRaises(ProtocolFault) as raised:
                self.request(objective=value)
            self.assertEqual(raised.exception.code, "DF618")
