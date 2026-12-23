"""Read flat text only. No TeX engine, include expansion or filesystem extraction."""

import gzip
import io
import re
import stat
import tarfile
import zipfile
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from .evidence import MathAnchor

_MIB = 1024 * 1024
_LIMIT = 50 * _MIB
_TEXT = (".tex", ".bib", ".rst")
SUFFIXES = (*_TEXT, ".zip", ".tar.gz", ".tgz", ".tar")
_REASON = "dynamic_or_recursive_macro_requires_manual_review"


def _check_member(name, count, total, compressed, size):
    path = PureWindowsPath(name)
    if (
        not name
        or path.anchor
        or ".." in path.parts
        or ":" in name
        or ".secrets" in name.lower().replace("\\", "/").split("/")
        or "\0" in name
        or count > 500
        or total > _LIMIT
        or size < 0
        or (size > _MIB and size > 100 * compressed)
    ):
        raise ValueError("Unsafe archive member or expansion limit")


def _archive(raw, is_zip):
    total = 0
    parts = []
    if is_zip:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for i, entry in enumerate(archive.infolist(), 1):
                total += entry.file_size
                _check_member(
                    entry.orig_filename, i, total, entry.compress_size, entry.file_size
                )
                if (
                    stat.S_IFMT(entry.external_attr >> 16)
                    not in (0, stat.S_IFDIR, stat.S_IFREG)
                    or entry.flag_bits & 1
                ):
                    raise ValueError("Unsafe ZIP member")
                if not entry.is_dir() and entry.filename.lower().endswith(_TEXT):
                    parts.append(archive.read(entry))
    else:
        if raw.startswith(b"\x1f\x8b"):
            # Bound tar headers and padding as well, before tarfile reads extended metadata.
            cap = min(_LIMIT + 2 * _MIB, max(_MIB, len(raw) * 100))
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as reader:
                raw = reader.read(cap + 1)
            if len(raw) > cap:
                raise ValueError("Unsafe compressed tar size")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for i, entry in enumerate(archive, 1):
                total += entry.size
                _check_member(entry.name, i, total, len(raw), entry.size)
                if not (entry.isfile() or entry.isdir()) or entry.sparse is not None:
                    raise ValueError("Unsafe TAR member")
                if entry.isfile() and entry.name.lower().endswith(_TEXT):
                    with archive.extractfile(entry) as reader:
                        parts.append(reader.read())
    if total > _MIB and total > 100 * len(raw):
        raise ValueError("Unsafe compression ratio")
    return parts


_DECL = re.compile(
    r"\\(?:re)?newcommand\*?\s*\{\s*(\\[A-Za-z]+)\s*\}\s*(?:\[(\d)\]\s*)?"
)
_COMMAND = re.compile(r"\\[A-Za-z]+")
_DYNAMIC = re.compile(
    r"\\(?:[egx]?def|expandafter|csname|input|include|catcode|let|futurelet)(?![A-Za-z])"
)
_BEGIN = re.compile(r"\\begin\{((?:equation|align|table|algorithm)\*?)\}|\\\[|\$\$")


def _group(text, start):
    while start < len(text) and text[start].isspace():
        start += 1
    if text[start : start + 1] != "{":
        raise ValueError("Expected braced macro argument")
    depth = 1
    pos = start + 1
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            pos += 2
            continue
        depth += (char == "{") - (char == "}")
        if not depth:
            return text[start + 1 : pos], pos + 1
        pos += 1
    raise ValueError("Unclosed group")


def _expand(text, macros, budget):
    chunks = []
    pos = 0
    while match := _COMMAND.search(text, pos):
        chunks.append(text[pos : match.start()])
        pos = match.end()
        if match[0] not in macros:
            chunks.append(match[0])
            continue
        count, body = macros[match[0]]
        args = {}
        for i in range(count):
            arg, pos = _group(text, pos)
            args[str(i + 1)] = arg
        if any(
            c in macros
            for value in (body, *args.values())
            for c in _COMMAND.findall(value)
        ):
            raise ValueError("Nested expansion")
        if (
            len(body) + sum(len(args.get(k, "")) for k in re.findall(r"#(\d)", body))
            > budget
        ):
            raise ValueError("Expansion limit")
        value = re.sub(r"#(\d)", lambda m, args=args: args[m[1]], body)
        budget -= len(value)
        chunks.append(value)
    return "".join(chunks) + text[pos:], budget


def _anchors(text):
    macros = {}
    manual = bool(_DYNAMIC.search(text))
    cursor = 0
    while match := _DECL.search(text, cursor):
        try:
            body, cursor = _group(text, match.end())
            if _DECL.search(body) or len(macros) >= 10000:
                manual = True
                break
        except ValueError:
            manual = True
            break
        macros[match[1]] = (int(match[2] or 0), body)
    if any(c in macros for _, body in macros.values() for c in _COMMAND.findall(body)):
        manual = True
    anchors = []
    budget = 4 * _MIB
    pos = 0
    while match := _BEGIN.search(text, pos):
        if len(anchors) >= 50000:
            raise ValueError("Too many math anchors")
        env = match[1]
        close = r"\end{" + env + "}" if env else (r"\]" if match[0] == r"\[" else "$$")
        end = text.find(close, match.end())
        if end < 0:
            manual = True
            end = len(text)
        pos = end + len(close)
        raw = text[match.start() : pos]
        kind = (env or "equation").rstrip("*")
        if kind == "align":
            kind = "equation"
        normalized = raw
        if not manual and macros:
            try:
                normalized, budget = _expand(raw, macros, budget)
            except (KeyError, ValueError):
                manual = True
        anchors.append(
            MathAnchor(
                f"tex-{len(anchors) + 1}",
                kind,
                raw,
                normalized,
                "tex_verbatim",
                manual,
                _REASON if manual else "",
            )
        )
    if manual and not any(a.unparsed_manual for a in anchors):
        anchors.append(
            MathAnchor(
                "tex-manual",
                "equation",
                math_fidelity="tex_verbatim",
                unparsed_manual=True,
                reason=_REASON,
            )
        )
    return anchors


def ingest_tex_or_archive(path: Path) -> dict:
    path = Path(path)
    name = path.name.lower()
    if (
        not name.endswith(SUFFIXES)
        or path.is_symlink()
        or ".secrets" in path.resolve().as_posix().lower().split("/")
        or not path.is_file()
        or path.stat().st_size > _LIMIT + 2 * _MIB
    ):
        raise ValueError("Expected regular TeX source within size limit")
    raw = path.read_bytes()
    try:
        parts = [raw] if name.endswith(_TEXT) else _archive(raw, name.endswith(".zip"))
    except (
        tarfile.TarError,
        zipfile.BadZipFile,
        EOFError,
        OSError,
        NotImplementedError,
    ) as exc:
        raise ValueError("Invalid source archive") from exc
    text = "\n".join(part.decode("utf-8") for part in parts)
    return {
        "raw_source_sha256": sha256(raw).hexdigest(),
        "extracted_text": text,
        "extracted_text_sha256": sha256(text.encode()).hexdigest(),
        "extractor": "flat_tex",
        "extraction_status": "extracted" if text.strip() else "source_missing",
        "math_fidelity": "tex_verbatim" if text.strip() else "source_missing",
        "math_anchors": _anchors(text),
    }
