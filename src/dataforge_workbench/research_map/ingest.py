"""Offline evidence collection. Only read text, never import or run repository files."""

import os
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from .pdf_ingest import extract_pdf_offline
from .schema import ExperimentNode, ResearchMap, SourceCitation, validate_research_map
from .tex_ingest import SUFFIXES, ingest_tex_or_archive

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


def _read_bytes(path):
    if (
        path.is_symlink()
        or not path.is_file()
        or ".secrets" in path.resolve().as_posix().lower().split("/")
    ):
        raise ValueError("Expected a regular text source")
    return path.read_bytes()


def _read(path):
    return _read_bytes(path).decode("utf-8", errors="replace")


def _repository_files(root):
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d != "node_modules"
        )
        for name in sorted(files):
            file = Path(directory) / name
            if not name.startswith(".") and not file.is_symlink() and file.is_file():
                yield file


def _classify_source_type(source, links, repo_dir) -> str:
    if repo_dir is not None and not links:
        return "local_repo"
    for link in links:
        if _valid_url(link):
            host = (urlsplit(link).hostname or "").lower()
            if host == "arxiv.org" or host.endswith(".arxiv.org"):
                return "arxiv"
            if host in {"github.com", "gitlab.com", "bitbucket.org"}:
                return "github"
            if host in {
                "x.com",
                "www.x.com",
                "twitter.com",
                "www.twitter.com",
                "mobile.twitter.com",
            }:
                return "x_post"
            if host in {
                "facebook.com",
                "www.facebook.com",
                "m.facebook.com",
                "fb.com",
                "fb.watch",
            }:
                return "facebook_post"
            return "web_url"
    if isinstance(source, dict):
        return "web_url" if source.get("url") else "local_file"
    if repo_dir is not None:
        return "local_repo"
    return "local_file"


def ingest_paper_source(
    source, *, project_id="draft", repo_dir=None, title=None
) -> ResearchMap:
    """Accept a URL, {url, title, text} descriptor, UTF-8 extract or repository."""
    links = []
    extraction = {}
    anchors = []
    raw_hash = ""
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
            if path.suffix.lower() == ".pdf":
                extraction = extract_pdf_offline(path)
            elif path.name.lower().endswith(SUFFIXES):
                extraction = ingest_tex_or_archive(path)
            if extraction:
                paper = extraction["extracted_text"]
                anchors.extend(extraction["math_anchors"])
            else:
                raw = _read_bytes(path)
                paper = raw.decode("utf-8", errors="replace")
                raw_hash = sha256(raw).hexdigest()

    flags = set()
    code = {}
    if repo_dir is not None:
        root = Path(repo_dir)
        if (
            not root.is_dir()
            or root.is_symlink()
            or ".secrets" in root.resolve().as_posix().lower().split("/")
        ):
            raise ValueError("Expected a local repository")
        for file in _repository_files(root):
            rel = file.relative_to(root)
            if file.suffix in _CODE:
                code[rel.as_posix()] = _read(file)
            elif file.suffix.lower() in {".tex", ".bib", ".rst"}:
                tex = ingest_tex_or_archive(file)
                paper += "\n" + tex["extracted_text"]
                anchors.extend(tex["math_anchors"])
            elif file.suffix.lower() in {".md", ".txt"}:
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
    source_type = _classify_source_type(source, links, repo_dir)
    text_hash = sha256(paper.encode()).hexdigest()
    findings = {
        "raw_source_sha256": extraction.get(
            "raw_source_sha256", raw_hash or (text_hash if paper else "")
        ),
        "extracted_text_sha256": extraction.get("extracted_text_sha256", text_hash),
        "math_fidelity": extraction.get(
            "math_fidelity",
            "tex_verbatim" if anchors else ("text_only" if paper else "source_missing"),
        ),
        "pdf_extraction_status": extraction.get("extraction_status")
        if extraction.get("extractor") in ("stdlib_pdf", "docling", "unstructured")
        else None,
        "extractor": extraction.get("extractor", "flat_tex" if anchors else "text"),
        "math_anchor_count": len(anchors),
        "unparsed_manual_count": sum(a.unparsed_manual for a in anchors),
        "has_code": has_code,
        "missing_code": not has_code,
        "paper_code_discrepancy": bool(mismatches),
        "unmatched_claims": sorted(set(mismatches)),
        "security_flags": sorted(flags),
        "broken_links": broken,
        "missing_citations": not sources,
        "source_type": source_type,
        "requires_agent_compile": True,
    }
    if extraction.get("hint"):
        findings["extraction_hint"] = extraction["hint"]
    if source_type in {"x_post", "facebook_post"} and not paper.strip():
        findings["social_content_hint"] = (
            "Paste post text or let your connected MCP/CLI agent extract thread content."
        )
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
