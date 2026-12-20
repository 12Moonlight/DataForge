"""Move an approved Behavior Lab export to a separate LoRA training run."""

from collections.abc import Callable
from hashlib import file_digest
from os import fstat
from pathlib import Path

from .models import StudioError


def verify_artifact(path: str | Path, sha256: str) -> int:
    """Stream the exact bytes, even for checkpoints larger than memory."""
    with Path(path).open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != sha256:
            raise StudioError("DF618", "Artifact SHA-256 mismatch")
        return fstat(stream.fileno()).st_size


def prepare_training_handoff(
    *,
    dataset_path: str | Path,
    dataset_count: int,
    lora_recipe: dict,
    original_artifact_path: str | Path,
    original_sha256: str,
    serving_active: bool,
    serving_port: int,
    serving_model_id: str,
    serving_device: str,
    same_device: bool,
    release_inference_fn: Callable[[], bool] | None = None,
) -> dict:
    """Accept path/count from behavior.build_dataset. Release requires explicit success."""
    if type(serving_active) is not bool or type(same_device) is not bool:
        raise StudioError("DF618", "Explicit serving and device status required")
    if (
        type(dataset_count) is not int
        or dataset_count < 1
        or not isinstance(lora_recipe, dict)
        or not lora_recipe
    ):
        raise StudioError("DF618", "Approved records and a LoRA recipe are required")
    with Path(dataset_path).open(encoding="utf-8") as stream:
        if sum(bool(line.strip()) for line in stream) != dataset_count:
            raise StudioError("DF618", "Approved dataset count mismatch")
    size = verify_artifact(original_artifact_path, original_sha256)
    warning = None
    if serving_active:
        warning = (
            f"Clients using {serving_model_id} on port {serving_port} "
            f"may lose access to inference on {serving_device} during training."
        )
    released = False
    if serving_active and same_device:
        try:
            released = (
                release_inference_fn is not None and release_inference_fn() is True
            )
        except Exception as exc:
            raise StudioError("DF618", f"{warning} Inference release failed") from exc
        if not released:
            raise StudioError("DF618", f"{warning} Inference release unconfirmed")
    return {
        "status": "ready",
        "dataset_path": str(dataset_path),
        "dataset_count": dataset_count,
        "lora_recipe": dict(lora_recipe),
        "client_warning": warning,
        "inference_released": released,
        "original_artifact_path": str(original_artifact_path),
        "original_sha256": original_sha256,
        "original_size_bytes": size,
    }


def run_handoff_with_preservation(handoff: dict, train_fn: Callable) -> dict:
    """Give the trainer only dataset and recipe. Verify integrity on every exit."""
    path, digest = handoff["original_artifact_path"], handoff["original_sha256"]
    if handoff["status"] != "ready":
        raise StudioError("DF618", "Training handoff is not ready")
    size = verify_artifact(path, digest)
    try:
        result = train_fn(handoff["dataset_path"], dict(handoff["lora_recipe"]))
    finally:
        if verify_artifact(path, digest) != size:
            raise StudioError("DF618", "Original artifact size changed")
    return {
        "result": result,
        "original_preserved": True,
        "original_sha256": digest,
        "original_size_bytes": size,
    }
