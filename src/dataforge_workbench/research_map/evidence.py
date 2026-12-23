from dataclasses import dataclass, field

from .schema_v2 import SOURCE_FIDELITY_LEVELS, check_hashes


@dataclass
class EvidenceSpan:
    id: str
    source_id: str
    page: int | None = None
    section: str = ""
    line_start: int | None = None
    line_end: int | None = None
    quote: str = ""
    quote_sha256: str = ""

    def __post_init__(self):
        check_hashes(self.quote_sha256)


@dataclass
class MathAnchor:
    id: str
    kind: str
    raw_tex: str = ""
    normalized_text: str = ""
    math_fidelity: str = "text_only"
    unparsed_manual: bool = False
    reason: str = ""
    evidence_ids: list[str] = field(default_factory=list)

    def __post_init__(self):
        if (
            self.kind not in ("equation", "table", "figure", "algorithm")
            or self.math_fidelity not in SOURCE_FIDELITY_LEVELS
        ):
            raise ValueError("Invalid math anchor")


@dataclass
class SymbolBinding:
    symbol: str
    file_path: str
    function_name: str
    function_ast_hash: str = ""
    domain: str = ""
    unit: str = ""
    material: bool = True
