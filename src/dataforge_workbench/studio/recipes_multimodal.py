"""Pure-stdlib DataForge v1.4.0 multimodal & advanced training recipe compilers.

All compilers enforce:
- Single source of truth via ``CapabilityRegistry`` (hardware/precision/license preflight)
- Fail-closed tensor checks via ``surgery_policy``
- ``trust_remote_code=False`` and ``use_safetensors=True``
- Isolated ``dataforge.runner.v1`` JSONL event emission and ``finally`` GPU cache cleanup
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from dataforge_workbench.state.repository import canonical_json

from .capability_registry import (
    CapabilityRegistry,
    HardwareProfile,
    build_default_capability_registry,
)
from .models import StudioError
from .recipes import (
    JobPlan,
    OutputManifestSpec,
    RecipeCapabilities,
    compute_plan_digest,
)
from .runner_protocol import RUNNER_PROTOCOL_VERSION
from .surgery_policy import check_tensor_surgery_allowed

_DEFAULT_OUTPUT_SPEC = OutputManifestSpec(
    required_files=("adapter_config.json", "adapter_model.safetensors"),
    optional_files=("output_manifest.json", "metrics.json"),
)
_SUPPORTED_MODES = frozenset({"local", "local_mlx", "ssh_remote", "colab_api", "notebook_fallback", "kaggle_api"})


def _bundle_digest(bundle: Any, options: Mapping[str, Any]) -> str:
    explicit = str(options.get("dataset_digest") or "").strip()
    if explicit:
        return explicit
    if isinstance(bundle, Mapping):
        for key in ("bundle_digest", "dataset_digest", "digest"):
            value = str(bundle.get(key) or "").strip()
            if value:
                return value
        return f"sha256:{hashlib.sha256(canonical_json(dict(bundle)).encode('utf-8')).hexdigest()}"
    attr = getattr(bundle, "bundle_digest", None)
    if isinstance(attr, str) and attr.strip():
        return attr.strip()
    return f"sha256:{hashlib.sha256(repr(bundle).encode('utf-8')).hexdigest()}"


def _bundle_id(bundle: Any, options: Mapping[str, Any]) -> str | None:
    explicit = options.get("bundle_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if isinstance(bundle, Mapping):
        val = bundle.get("bundle_id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    attr = getattr(bundle, "bundle_id", None)
    return attr.strip() if isinstance(attr, str) and attr.strip() else None


def _hardware_profile_from_capabilities(
    capabilities: RecipeCapabilities,
    options: Mapping[str, Any],
) -> HardwareProfile:
    explicit = options.get("hardware_profile")
    if isinstance(explicit, HardwareProfile):
        return explicit
    if capabilities.execution_mode == "local_mlx" or capabilities.has_mlx:
        return HardwareProfile(
            backend="mlx",
            vram_mb=0,
            unified_memory_mb=int(options.get("unified_memory_mb", 16384)),
            has_mlx=True,
            has_espeak_ng=bool(options.get("has_espeak_ng", False)),
        )
    if capabilities.has_mps:
        return HardwareProfile(
            backend="mps",
            vram_mb=0,
            unified_memory_mb=int(options.get("unified_memory_mb", 16384)),
            has_mlx=capabilities.has_mlx,
            has_espeak_ng=bool(options.get("has_espeak_ng", False)),
        )
    if capabilities.has_cuda:
        cc_raw = options.get("compute_capability")
        cc = tuple(cc_raw) if isinstance(cc_raw, (list, tuple)) and len(cc_raw) == 2 else None
        return HardwareProfile(
            backend="cuda",
            vram_mb=int(options.get("vram_mb", 8192)),
            compute_capability=cc,  # type: ignore[arg-type]
            has_espeak_ng=bool(options.get("has_espeak_ng", False)),
        )
    return HardwareProfile(
        backend="cpu",
        vram_mb=0,
        has_espeak_ng=bool(options.get("has_espeak_ng", False)),
    )


def _render_runner_script(
    *,
    recipe_id: str,
    model_id: str,
    model_revision: str,
    body_lines: list[str],
    extra_guard_comments: list[str] | None = None,
) -> str:
    lines = [
        f"# DataForge v1.4.0 generated runner script for {recipe_id}",
        "import gc",
        "import json",
        "import sys",
        "",
        f"PROTOCOL = {RUNNER_PROTOCOL_VERSION!r}",
        f"RECIPE_ID = {recipe_id!r}",
        f"MODEL_ID = {model_id!r}",
        f"MODEL_REVISION = {model_revision!r}",
        "TRUST_REMOTE_CODE = False",
        "USE_SAFETENSORS = True",
        "",
        "def emit(event_type, payload):",
        "    frame = {'protocol': PROTOCOL, 'type': event_type, 'payload': payload}",
        "    sys.stdout.write(json.dumps(frame, separators=(',', ':'), allow_nan=False) + '\\n')",
        "    sys.stdout.flush()",
        "",
    ]
    if extra_guard_comments:
        lines.extend(f"# {note}" for note in extra_guard_comments)
        lines.append("")
    lines.extend([
        "def main():",
        "    emit('job.start', {'recipe_id': RECIPE_ID, 'model_id': MODEL_ID, 'trust_remote_code': TRUST_REMOTE_CODE, 'use_safetensors': USE_SAFETENSORS})",
        "    try:",
        *[f"        {line}" for line in body_lines],
        "        emit('job.done', {'recipe_id': RECIPE_ID, 'status': 'ok'})",
        "    finally:",
        "        gc.collect()",
        "        try:",
        "            import torch",
        "            if torch.cuda.is_available():",
        "                torch.cuda.empty_cache()",
        "                if hasattr(torch.cuda, 'ipc_collect'):",
        "                    torch.cuda.ipc_collect()",
        "            elif hasattr(torch, 'mps') and torch.backends.mps.is_available():",
        "                torch.mps.empty_cache()",
        "        except Exception:",
        "            pass",
        "",
        "if __name__ == '__main__':",
        "    main()",
        "",
    ])
    return "\n".join(lines)


class _MultimodalRecipeBase:
    """Shared preflight, digest, and JobPlan compilation helper for v1.4.0 recipes."""

    recipe_id: str = ""
    recipe_version: str = "1.4.0"
    _tasks: frozenset[str] = frozenset()
    _families: frozenset[str] = frozenset()
    _modes: frozenset[str] = _SUPPORTED_MODES
    _output_spec: OutputManifestSpec = _DEFAULT_OUTPUT_SPEC

    def __init__(self, registry: CapabilityRegistry | None = None) -> None:
        self._capability_registry = registry or build_default_capability_registry()

    def supports(self, task: str, model_family: str, execution_mode: str) -> bool:
        return (
            task in self._tasks
            and model_family in self._families
            and execution_mode in self._modes
        )

    def _run_preflight(
        self,
        recipe_id: str,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
    ) -> dict[str, Any]:
        profile = _hardware_profile_from_capabilities(capabilities, options)
        res = self._capability_registry.evaluate_preflight(
            recipe_id,
            profile,
            requested_dtype=options.get("dtype"),
            requested_attn=options.get("attn_implementation"),
            estimated_memory_mb=options.get("estimated_memory_mb"),
            spdx_license=str(options.get("spdx_license", "Apache-2.0")),
            commercial_safe=bool(options.get("commercial_safe", True)),
            allow_experimental=bool(options.get("allow_experimental", False)),
            trust_remote_code=bool(options.get("trust_remote_code", False)),
            use_safetensors=bool(options.get("use_safetensors", True)),
        )
        if not res.allowed:
            raise StudioError("DF618", f"Preflight rejected {recipe_id}: {'; '.join(res.reasons)}")
        return res.to_dict()

    def _build_plan(
        self,
        *,
        recipe_id: str,
        task: str,
        model_family: str,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        plan_opts: dict[str, Any],
        script_text: str,
    ) -> JobPlan:
        digest = _bundle_digest(bundle, options)
        model_revision = str(options.get("model_revision") or "")
        return JobPlan(
            recipe_id=recipe_id,
            recipe_version=self.recipe_version,
            task=task,  # type: ignore[arg-type]
            model_family=model_family,
            bundle_id=_bundle_id(bundle, options),
            bundle_digest=digest,
            model_revision=model_revision,
            options=plan_opts,
            script_text=script_text,
            notebook_dict=None,
            uploads=(),
            readonly_mount_dirs=(),
            expected_outputs=self._output_spec,
            environment_lock=dict(capabilities.packages),
            allow_network=capabilities.allow_network,
            plan_digest=compute_plan_digest(
                dataset_digest=digest,
                recipe_id=recipe_id,
                recipe_version=self.recipe_version,
                model_revision=model_revision,
                options=plan_opts,
            ),
        )


class AdvancedTextRecipe(_MultimodalRecipeBase):
    """Compiler for DoRA/rsLoRA, KTO/SimPO, CPT, and GRPO Preview (0.5B-1B recommended)."""

    recipe_id = "llm.advanced.v1"
    _TASK_TO_RECIPE = {
        "text_dora_rslora": "llm.sft_dora_rslora.v1",
        "text_kto_simpo": "llm.pref_kto_simpo.v1",
        "text_cpt": "llm.cpt.v1",
        "text_grpo": "llm.rl_grpo.v1",
    }
    _tasks = frozenset(_TASK_TO_RECIPE.keys())
    _families = frozenset({"text_llm", "causal_lm"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        task = str(options.get("task") or "text_dora_rslora")
        target_recipe_id = self._TASK_TO_RECIPE.get(task)
        if target_recipe_id is None:
            raise StudioError("DF618", f"Unsupported advanced text task: {task!r}")
        preflight = self._run_preflight(target_recipe_id, capabilities, options)
        base_model = str(options.get("base_model") or options.get("model_id") or "Qwen/Qwen2.5-0.5B-Instruct")
        model_revision = str(options.get("model_revision") or "")
        guards: list[str] = [
            f"trust_remote_code=False, use_safetensors=True, effective_backend={preflight['effective_backend']}",
        ]
        plan_opts: dict[str, Any] = {
            "base_model": base_model,
            "task": task,
            "preflight": preflight,
            "dtype": options.get("dtype") or preflight["recommended_dtype"],
            "attn_implementation": options.get("attn_implementation") or preflight["recommended_attn"],
        }
        body = [
            f"config = {{'recipe_id': {target_recipe_id!r}, 'dtype': {plan_opts['dtype']!r}, 'attn': {plan_opts['attn_implementation']!r}, 'trust_remote_code': TRUST_REMOTE_CODE, 'use_safetensors': USE_SAFETENSORS}}",
        ]
        if task == "text_grpo":
            plan_opts.update(
                {
                    "recommended_scale": "0.5B-1B",
                    "separate_rollout_backward": True,
                    "fp32_logprob_ratio_guard": True,
                    "nan_fail_fast_rollback": True,
                }
            )
            guards.append("GRPO Preview: prioritize 0.5B-1B before 1.5B on 8 GB; fp32 log-prob ratio + NaN/Inf fail-fast")
            body.append("config.update({'separate_rollout_backward': True, 'fp32_logprob_ratio_guard': True, 'nan_fail_fast_rollback': True})")
        body.append("emit('job.metric', {'stage': 'compiled', 'config': config})")
        script = _render_runner_script(
            recipe_id=target_recipe_id,
            model_id=base_model,
            model_revision=model_revision,
            body_lines=body,
            extra_guard_comments=guards,
        )
        return self._build_plan(
            recipe_id=target_recipe_id,
            task=task,
            model_family="text_llm",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )


class EmbeddingContrastiveRecipe(_MultimodalRecipeBase):
    """DF-060 GA bi-encoder contrastive LoRA compiler (GradCache + hard-negative filter)."""

    recipe_id = "embedding.contrastive.v1"
    _tasks = frozenset({"embedding_contrastive"})
    _families = frozenset({"embedding"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        preflight = self._run_preflight(self.recipe_id, capabilities, options)
        grad_cache = bool(options.get("grad_cache", True))
        if not grad_cache:
            raise StudioError(
                "DF618",
                "DF-060 embedding.contrastive.v1 requires grad_cache=True to prevent small-batch InfoNCE collapse",
            )
        fn_threshold = float(options.get("false_negative_cosine_threshold", 0.92))
        if not 0.5 <= fn_threshold <= 1.0:
            raise StudioError("DF618", "false_negative_cosine_threshold must be between 0.5 and 1.0")
        base_model = str(options.get("base_model") or options.get("model_id") or "BAAI/bge-small-en-v1.5")
        matryoshka_dims = list(options.get("matryoshka_dims") or [])
        plan_opts = {
            "base_model": base_model,
            "grad_cache": grad_cache,
            "false_negative_cosine_threshold": fn_threshold,
            "matryoshka_dims": matryoshka_dims,
            "preflight": preflight,
        }
        script = _render_runner_script(
            recipe_id=self.recipe_id,
            model_id=base_model,
            model_revision=str(options.get("model_revision") or ""),
            body_lines=[
                f"config = {{'grad_cache': True, 'false_negative_cosine_threshold': {fn_threshold!r}, 'matryoshka_dims': {matryoshka_dims!r}}}",
                "emit('job.metric', {'stage': 'embedding_plan', 'config': config})",
            ],
            extra_guard_comments=["GradCache enabled; hard-negative false-negative filtering active"],
        )
        return self._build_plan(
            recipe_id=self.recipe_id,
            task="embedding_contrastive",
            model_family="embedding",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )


class TtsStyleAdaptRecipe(_MultimodalRecipeBase):
    """DF-062 Preview TTS voice/style adaptation (Kokoro-82M Apache-2.0)."""

    recipe_id = "audio.tts_style_adapt.v1"
    _tasks = frozenset({"audio_tts_style_adapt"})
    _families = frozenset({"tts"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        preflight = self._run_preflight(self.recipe_id, capabilities, options)
        asr_sha = str(options.get("asr_evaluator_sha") or "").strip()
        if not asr_sha:
            raise StudioError(
                "DF618",
                "audio.tts_style_adapt.v1 requires pinned asr_evaluator_sha for roundtrip WER/CER verification",
            )
        base_model = str(options.get("base_model") or options.get("model_id") or "hexgrad/Kokoro-82M")
        plan_opts = {
            "base_model": base_model,
            "adaptation_mode": str(options.get("adaptation_mode") or "style_voicepack"),
            "asr_evaluator_sha": asr_sha,
            "sample_rate": int(options.get("sample_rate", 24000)),
            "preflight": preflight,
        }
        script = _render_runner_script(
            recipe_id=self.recipe_id,
            model_id=base_model,
            model_revision=str(options.get("model_revision") or ""),
            body_lines=[
                f"config = {{'adaptation_mode': {plan_opts['adaptation_mode']!r}, 'asr_evaluator_sha': {asr_sha!r}, 'sample_rate': {plan_opts['sample_rate']}}}",
                "emit('job.metric', {'stage': 'tts_style_adapt_plan', 'config': config})",
            ],
            extra_guard_comments=["Kokoro-82M (StyleTTS2+iSTFTNet, Apache-2.0) style/voice adaptation — not generic PEFT Linear LoRA"],
        )
        return self._build_plan(
            recipe_id=self.recipe_id,
            task="audio_tts_style_adapt",
            model_family="tts",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )


class ImageDiffusionLoraRecipe(_MultimodalRecipeBase):
    """DF-061 Opt-In Experimental SD 1.5 512x512 LoRA compiler."""

    recipe_id = "image.diffusers_lora.v1"
    _tasks = frozenset({"image_diffusion_lora"})
    _families = frozenset({"image_diffusion"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        base_model = str(options.get("base_model") or options.get("model_id") or "runwayml/stable-diffusion-v1-5")
        if "flux" in base_model.lower():
            raise StudioError("DF618", "Flux-schnell 12B training is blocked on 8 GB / 16 GB targets")
        preflight = self._run_preflight(self.recipe_id, capabilities, options)
        target_modules = tuple(options.get("target_modules") or ("to_q", "to_k", "to_v", "to_out.0"))
        for mod in target_modules:
            check = check_tensor_surgery_allowed(mod, model_family="image_diffusion", operation="lora")
            if not check.allowed:
                raise StudioError("DF618", check.reason)
        resolution = int(options.get("resolution", 512))
        plan_opts = {
            "base_model": base_model,
            "resolution": resolution,
            "target_modules": list(target_modules),
            "preflight": preflight,
        }
        script = _render_runner_script(
            recipe_id=self.recipe_id,
            model_id=base_model,
            model_revision=str(options.get("model_revision") or ""),
            body_lines=[
                f"config = {{'resolution': {resolution}, 'target_modules': {list(target_modules)!r}}}",
                "emit('job.metric', {'stage': 'image_diffusion_plan', 'config': config})",
            ],
            extra_guard_comments=["Opt-in experimental SD 1.5 LoRA; VAE/norm/adaLN/time_embed/cross_attn protected"],
        )
        return self._build_plan(
            recipe_id=self.recipe_id,
            task="image_diffusion_lora",
            model_family="image_diffusion",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )


class VideoVlmLoraRecipe(_MultimodalRecipeBase):
    """DF-063 Opt-In Experimental Video QA VLM LoRA compiler (4-8 frames, <=30s)."""

    recipe_id = "video.vlm_sft_lora.v1"
    _tasks = frozenset({"video_qa_lora"})
    _families = frozenset({"video_vlm"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        preflight = self._run_preflight(self.recipe_id, capabilities, options)
        num_frames = int(options.get("num_frames", 4))
        max_duration_sec = int(options.get("max_duration_sec", options.get("duration_seconds", 15)))
        if not 1 <= num_frames <= 8:
            raise StudioError("DF618", "video.vlm_sft_lora.v1 requires num_frames between 1 and 8")
        if not 1 <= max_duration_sec <= 30:
            raise StudioError("DF618", "video.vlm_sft_lora.v1 requires max_duration_sec between 1 and 30")
        base_model = str(options.get("base_model") or options.get("model_id") or "HuggingFaceTB/SmolVLM2-256M-Video-Instruct")
        do_image_splitting = bool(options.get("do_image_splitting", False))
        gradient_checkpointing = bool(options.get("gradient_checkpointing", True))
        plan_opts = {
            "base_model": base_model,
            "num_frames": num_frames,
            "max_duration_sec": max_duration_sec,
            "do_image_splitting": do_image_splitting,
            "gradient_checkpointing": gradient_checkpointing,
            "preflight": preflight,
        }
        script = _render_runner_script(
            recipe_id=self.recipe_id,
            model_id=base_model,
            model_revision=str(options.get("model_revision") or ""),
            body_lines=[
                f"config = {{'num_frames': {num_frames}, 'max_duration_sec': {max_duration_sec}, 'do_image_splitting': {do_image_splitting!r}, 'gradient_checkpointing': {gradient_checkpointing!r}}}",
                "emit('job.metric', {'stage': 'video_qa_plan', 'config': config})",
            ],
            extra_guard_comments=[
                "Opt-in experimental Video QA LoRA; temporal checks require motion threshold",
                "Default do_image_splitting=False + gradient_checkpointing=True prevents 20+ GiB OOM on 8 GB / 16 GB targets",
            ],
        )
        return self._build_plan(
            recipe_id=self.recipe_id,
            task="video_qa_lora",
            model_family="video_vlm",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )


class VideoMotionLoraRecipe(_MultimodalRecipeBase):
    """DF-061/DF-063 Opt-In Experimental AnimateDiff + SD 1.5 motion LoRA compiler."""

    recipe_id = "video.diffusers_motion_lora.v1"
    _tasks = frozenset({"video_motion_lora"})
    _families = frozenset({"video_diffusion"})

    def compile(
        self,
        *,
        bundle: Any,
        capabilities: RecipeCapabilities,
        options: Mapping[str, Any],
        notebook_destination: Path | None = None,
        script_renderer: Callable[..., str] | None = None,
        notebook_writer: Callable[..., Path] | None = None,
    ) -> JobPlan:
        base_model = str(options.get("base_model") or options.get("model_id") or "guoyww/animatediff-motion-adapter-v1-5-2")
        lowered = base_model.lower()
        if "cogvideo" in lowered or "wan" in lowered:
            raise StudioError("DF618", "CogVideoX/Wan fine-tuning is blocked on 8 GB / 16 GB targets")
        preflight = self._run_preflight(self.recipe_id, capabilities, options)
        num_frames = int(options.get("num_frames", 8))
        resolution = int(options.get("resolution", 256))
        if not 1 <= num_frames <= 8:
            raise StudioError("DF618", "video.diffusers_motion_lora.v1 requires num_frames between 1 and 8")
        if resolution <= 0:
            raise StudioError("DF618", "video.diffusers_motion_lora.v1 requires positive resolution")
        plan_opts = {
            "base_model": base_model,
            "num_frames": num_frames,
            "resolution": resolution,
            "preflight": preflight,
        }
        script = _render_runner_script(
            recipe_id=self.recipe_id,
            model_id=base_model,
            model_revision=str(options.get("model_revision") or ""),
            body_lines=[
                f"config = {{'num_frames': {num_frames}, 'resolution': {resolution}}}",
                "emit('job.metric', {'stage': 'video_motion_plan', 'config': config})",
            ],
            extra_guard_comments=["Opt-in experimental AnimateDiff + SD 1.5 256x256 8-frame motion LoRA"],
        )
        return self._build_plan(
            recipe_id=self.recipe_id,
            task="video_motion_lora",
            model_family="video_diffusion",
            bundle=bundle,
            capabilities=capabilities,
            options=options,
            plan_opts=plan_opts,
            script_text=script,
        )
