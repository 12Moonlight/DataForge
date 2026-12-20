import json

from ..studio.models import atomic_write_text
from .schema import ResearchMap, validate_research_map, workspace_path


def load_research_map(path, workspace_root=None) -> ResearchMap:
    data = json.loads(workspace_path(path, workspace_root).read_text(encoding="utf-8"))
    return validate_research_map(data, workspace_root)


def save_research_map(rmap, path, workspace_root=None) -> None:
    data = validate_research_map(rmap, workspace_root).to_dict()
    atomic_write_text(
        workspace_path(path, workspace_root),
        json.dumps(data, ensure_ascii=False, indent=2),
    )
