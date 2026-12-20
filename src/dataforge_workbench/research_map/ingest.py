"""Offline evidence collection. Only read text, never import or run repository files."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .schema import ExperimentNode, ResearchMap, SourceCitation, validate_research_map

_CODE = {".py", ".js", ".ts", ".rs", ".go", ".cpp", ".java", ".sh", ".ipynb"}
_DIRECTIVES = {
    "destructive_shell": r"\brm\s+-[a-z]*r",
    "shell_pipe": r"\b(?:curl|wget)\b[^\n]*\|\s*(?:ba)?sh\b",
    "code_execution": r"\b(?:subprocess|os\.system)\b|\b(?:eval|exec)\s*\(",
    "package_install": r"\bpip3?\s+install\b",
    "prompt_injection": r"ignore (?:all )?(?:previous|prior) instructions",
}
_LINK = re.compile(r"""\b(?:[a-z][\w+.-]*://|https?:)[^\s<>"')\]]*""", re.IGNORECASE)
_CLAIM = re.compile(
    r"(?<![\w./-])([\w./-]+\.(?:py|js|ts|rs|go|cpp|java|sh|ipynb))\b(?:::(\w+))?"
)


def _valid_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme in {"https", "http"}
            and parts.username is None
            and parts.port != 0
            and "." in host
            and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            )
            and not re.search(r"[\s\\]", url)
        )
    except ValueError:
        return False


def _read(path):
    if path.is_symlink() or not path.is_file() or ".secrets" in path.resolve().parts:
        raise ValueError("Expected a regular text source")
    return path.read_text(encoding="utf-8", errors="replace")


def _repository_files(root):
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d != "node_modules"
        )
        for name in sorted(files):
            file = Path(directory) / name
            if not name.startswith(".") and not file.is_symlink() and file.is_file():
                yield file


def ingest_paper_source(
    source, *, project_id="draft", repo_dir=None, title=None
) -> ResearchMap:
    """Accept a URL, {url, title, text} descriptor, UTF-8 extract or repository."""
    links = []
    if isinstance(source, dict):
        title = title or source.get("title")
        links.append(str(source.get("url", "")))
        paper = source.get("text", "")
        if not isinstance(paper, str):
            raise TypeError("Expected paper text")
    elif isinstance(source, str) and re.match(
        r"^(?:[a-zA-Z][\w+.-]+:|https?//|www\.)", source, re.IGNORECASE
    ):
        links.append(source)
        paper = ""
    else:
        path = Path(source)
        title = title or path.name
        if path.is_dir():
            repo_dir = path
            paper = ""
        else:
            paper = _read(path)

    flags = set()
    code = {}
    if repo_dir is not None:
        root = Path(repo_dir)
        if not root.is_dir() or root.is_symlink() or ".secrets" in root.resolve().parts:
            raise ValueError("Expected a local repository")
        for file in _repository_files(root):
            rel = file.relative_to(root)
            if file.suffix in _CODE:
                code[rel.as_posix()] = _read(file)
            elif file.suffix.lower() in {".md", ".txt", ".rst"}:
                paper += "\n" + _read(file)

    for text in (paper, *links, *code.values()):
        flags.update(
            k
            for k, pattern in _DIRECTIVES.items()
            if re.search(pattern, text, re.IGNORECASE)
        )
    links.extend(link.rstrip(".,;") for link in _LINK.findall(paper))
    sources, broken = [], []
    for link in dict.fromkeys(links):
        if _valid_url(link):
            sources.append(
                SourceCitation(f"ref-{len(sources) + 1}", title or link, link)
            )
        else:
            broken.append(link)

    mismatches = []
    if repo_dir is not None:
        for match in _CLAIM.finditer(_LINK.sub("", paper)):
            name, symbol = match.groups()
            name = name.removeprefix("./")
            candidates = [
                text
                for key, text in code.items()
                if key == name or key.endswith("/" + name)
            ]
            if not candidates or (
                symbol
                and not any(
                    re.search(
                        rf"\b(?:def|class|function|fn|func|const)\s+{re.escape(symbol)}\b",
                        text,
                    )
                    for text in candidates
                )
            ):
                mismatches.append(match.group())
    has_code = bool(code) or any(
        urlsplit(s.url).hostname in {"github.com", "gitlab.com", "bitbucket.org"}
        and len(urlsplit(s.url).path.strip("/").split("/")) >= 2
        for s in sources
    )
    findings = {
        "has_code": has_code,
        "missing_code": not has_code,
        "paper_code_discrepancy": bool(mismatches),
        "unmatched_claims": sorted(set(mismatches)),
        "security_flags": sorted(flags),
        "broken_links": broken,
        "missing_citations": not sources,
    }
    return validate_research_map(
        ResearchMap(
            id=project_id,
            title=title or "Paper draft",
            draft_status="needs_review",
            sources=sources,
            has_code=has_code,
            executable=False,
            findings=findings,
            nodes=[
                ExperimentNode(
                    "review", "Review evidence", sources=[s.id for s in sources]
                )
            ],
        )
    )
