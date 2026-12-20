"""Fail-closed multimodal weight surgery tensor allow/deny policy (v1.4.0)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

SURGERY_POLICY_SCHEMA = "dataforge.surgery_policy.v1"

_UNIVERSAL_DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lm_head", re.compile(r"(?:^|\.)lm_head(?:\.|$)")),
    ("token_embedding", re.compile(r"(?:^|\.)(?:embed_tokens|wte|wpe|token_embd)(?:\.|$)")),
    ("shared_embedding", re.compile(r"(?:^|\.)shared\.weight$")),
    ("positional_or_rope", re.compile(r"(?:^|\.)(?:rotary_emb|rope|pos_embed|position_embeddings?)(?:\.|$)")),
    (
        "normalization",
        re.compile(
            r"(?:^|\.)(?:layernorm|layer_norm|rmsnorm|rms_norm|groupnorm|group_norm|"
            r"input_layernorm|post_attention_layernorm|final_layer_norm|ln_\d+|ln_f|norm)(?:\.|$)"
        ),
    ),
)

_FAMILY_DENY_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "vlm": (
        (
            "vlm_projector",
            re.compile(
                r"(?:^|\.)(?:multi_modal_projector|mm_projector|visual_projector|merger|connector)(?:\.|$)"
            ),
        ),
    ),
    "video_vlm": (
        (
            "vlm_projector",
            re.compile(
                r"(?:^|\.)(?:multi_modal_projector|mm_projector|visual_projector|merger|connector)(?:\.|$)"
            ),
        ),
    ),
    "image_diffusion": (
        ("diffusion_vae", re.compile(r"(?:^|\.)(?:vae|first_stage_model)(?:\.|$)")),
        ("diffusion_conditioning", re.compile(r"(?:^|\.)(?:adaln|ada_norm|time_embed|time_embedding|time_proj|patch_embed)(?:\.|$)")),
        ("diffusion_cross_attn", re.compile(r"(?:^|\.)(?:cross_attn|attn2)(?:\.|$)")),
    ),
    "video_diffusion": (
        ("diffusion_vae", re.compile(r"(?:^|\.)(?:vae|first_stage_model)(?:\.|$)")),
        ("diffusion_conditioning", re.compile(r"(?:^|\.)(?:adaln|ada_norm|time_embed|time_embedding|time_proj|patch_embed)(?:\.|$)")),
        ("diffusion_cross_attn", re.compile(r"(?:^|\.)(?:cross_attn|attn2)(?:\.|$)")),
    ),
    "whisper_asr": (
        ("audio_frontend_conv", re.compile(r"(?:^|\.)(?:conv1|conv2)(?:\.|$)")),
        ("audio_codec_or_vocoder", re.compile(r"(?:^|\.)(?:rvq|quantizer|codebook|vocoder|istft)(?:\.|$)")),
        ("audio_cross_attn", re.compile(r"(?:^|\.)(?:cross_attn|encoder_attn)(?:\.|$)")),
    ),
    "tts": (
        ("audio_frontend_conv", re.compile(r"(?:^|\.)(?:conv1|conv2)(?:\.|$)")),
        ("audio_codec_or_vocoder", re.compile(r"(?:^|\.)(?:rvq|quantizer|codebook|vocoder|istft)(?:\.|$)")),
        ("audio_cross_attn", re.compile(r"(?:^|\.)(?:cross_attn|encoder_attn)(?:\.|$)")),
    ),
    "embedding": (
        ("embedding_pooling_or_head", re.compile(r"(?:^|\.)(?:pooling|pooler|l2_norm|normalize|dense)(?:\.|$)")),
    ),
}


@dataclass(frozen=True)
class SurgeryCheckResult:
    """Decision returned by the fail-closed weight surgery policy."""

    allowed: bool
    tensor_name: str
    model_family: str
    operation: str
    matched_rule: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_tensor_surgery_allowed(
    tensor_name: str,
    *,
    model_family: str,
    operation: str = "merge",
    allow_unsafe_override: bool = False,
) -> SurgeryCheckResult:
    """Check whether a tensor may be edited by steering/LASER/merge surgery."""
    clean = tensor_name.strip()
    if not clean:
        return SurgeryCheckResult(
            allowed=False,
            tensor_name=tensor_name,
            model_family=model_family,
            operation=operation,
            matched_rule="empty_tensor_name",
            reason="Empty tensor name rejected fail-closed",
        )

    lowered = clean.lower()
    for rule_name, pattern in (
        *_UNIVERSAL_DENY_PATTERNS,
        *_FAMILY_DENY_PATTERNS.get(model_family, ()),
    ):
        if pattern.search(lowered):
            if allow_unsafe_override:
                return SurgeryCheckResult(
                    allowed=True,
                    tensor_name=clean,
                    model_family=model_family,
                    operation=operation,
                    matched_rule=rule_name,
                    reason=f"Protected tensor rule '{rule_name}' bypassed by explicit allow_unsafe_override=True",
                )
            return SurgeryCheckResult(
                allowed=False,
                tensor_name=clean,
                model_family=model_family,
                operation=operation,
                matched_rule=rule_name,
                reason=f"Tensor '{clean}' is blocked fail-closed for {model_family}/{operation} by rule '{rule_name}'",
            )

    return SurgeryCheckResult(
        allowed=True,
        tensor_name=clean,
        model_family=model_family,
        operation=operation,
        matched_rule=None,
        reason=f"Tensor '{clean}' is permitted for {model_family}/{operation}",
    )
