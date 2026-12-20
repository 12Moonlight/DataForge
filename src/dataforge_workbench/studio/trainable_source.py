"""Offline resolution of a checkpoint and its co-located tokenizer."""

from urllib.parse import urlsplit

from dataforge_workbench.security.supply_chain import validate_hf_revision

from .huggingface import validate_hf_repo_id
from .models import StudioError


def _repo(source):
    url = source.get("general.repo_url")
    if not url:
        return source.get("repo_id") or source.get("general.basename")
    if not isinstance(url, str):
        raise TypeError("Invalid Hub URL")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "huggingface.co":
        raise ValueError("Invalid Hub URL")
    return parsed.path.strip("/").removesuffix(".git")


def resolve_trainable_source(
    *,
    saved_source=None,
    gguf_metadata=None,
    user_source=None,
    expected_architecture=None,
    expected_tokenizer=None,
) -> dict:
    """Choose the first compatible pin. GGUF hints alone cannot establish a revision.

    Sizes are caller-supplied estimates in GB. Unknown values remain null.
    """
    meta = gguf_metadata or {}
    result = {
        "status": "missing_trainable_source",
        "chat_and_export_allowed": True,
        "source_origin": None,
        "repo_id": None,
        "revision": None,
        "tokenizer_compatible": False,
        "license": None,
        "download_size_gb": None,
        "estimated_train_vram_gb": None,
        "errors": [],
    }
    for origin, source in (
        ("saved_source", saved_source),
        ("gguf_metadata", meta),
        ("user_source", user_source),
    ):
        if not source:
            continue
        revision = source.get("revision") or source.get("general.revision")
        try:
            repo = _repo(source)
            if not isinstance(repo, str):
                raise TypeError("Invalid repo")
            repo = validate_hf_repo_id(repo)
            if not isinstance(revision, str) or revision != revision.strip():
                raise ValueError("Invalid revision")
            validate_hf_revision(revision, required=True)
        except (StudioError, ValueError, TypeError):
            result["errors"].append(
                {"source_origin": origin, "reason": "invalid_repo_or_revision"}
            )
            continue

        arch = source.get("architecture") or source.get("general.architecture")
        tokenizer = (
            source.get("tokenizer_model")
            or source.get("tokenizer")
            or source.get("tokenizer.ggml.model")
        )
        checks = {
            "architecture": (
                arch,
                expected_architecture,
                meta.get("general.architecture"),
            ),
            "tokenizer": (
                tokenizer,
                expected_tokenizer,
                meta.get("tokenizer.ggml.model"),
            ),
        }
        mismatch = next(
            (
                key
                for key, (actual, *expected) in checks.items()
                if any(value and value != actual for value in expected)
            ),
            None,
        )
        if source.get("tokenizer_compatible", True) is not True:
            mismatch = "tokenizer"
        if mismatch:
            result["errors"].append(
                {"source_origin": origin, "reason": f"{mismatch}_mismatch"}
            )
            continue
        result.update(
            status="ready",
            source_origin=origin,
            repo_id=repo,
            revision=revision,
            architecture=arch,
            tokenizer_model=tokenizer,
            tokenizer_compatible=True,
            license=source.get("license") or source.get("general.license"),
            download_size_gb=source.get("download_size_gb"),
            estimated_train_vram_gb=source.get("estimated_train_vram_gb"),
        )
        break
    return result
