import json

from ..studio.models import atomic_write_text
from .fidelity_store import checked_ref
from .schema import ResearchMap, validate_research_map, workspace_path
from .schema_v2 import SCHEMA_VERSION_V2, ResearchMapV2, validate_research_map_v2


def validate_snapshot(data, workspace_root=None):
    if isinstance(data, ResearchMapV2) or (
        isinstance(data, dict) and data.get("schema_version") == SCHEMA_VERSION_V2
    ):
        result = validate_research_map_v2(data, workspace_root)
        for i, ref in enumerate(result.fidelity_refs):
            if ref.ui_state == "VERIFIED":
                if workspace_root is None:
                    ref.ui_state, ref.reason_code = "UNVERIFIED", "unverified"
                else:
                    result.fidelity_refs[i] = checked_ref(workspace_root, result, ref)
        return result
    return validate_research_map(data, workspace_root)


def load_research_map(path, workspace_root=None) -> ResearchMap | ResearchMapV2:
    data = json.loads(workspace_path(path, workspace_root).read_text(encoding="utf-8"))
    return validate_snapshot(data, workspace_root)


def save_research_map(rmap, path, workspace_root=None) -> None:
    data = validate_snapshot(rmap, workspace_root).to_dict()
    atomic_write_text(
        workspace_path(path, workspace_root),
        json.dumps(data, ensure_ascii=False, indent=2),
    )
