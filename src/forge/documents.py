"""Document ingestion: extract text from an uploaded file, classify it, and pull
out the fields the engine profiles.

Two honest, deterministic steps (no black-box ML):

* ``classify_document`` decides **patent vs unpatented result** from explicit,
  auditable markers (patent numbers, claim headings, INID codes…) and reports
  *which* markers it matched, so the decision is explainable.
* ``extract_fields`` pulls a best-effort title / abstract / claim-or-description
  from the text. It is heuristic and says so — the asset is always reviewable.

Supported inputs: PDF (text layer) and plain text / markdown. A scanned PDF with
no text layer yields no text and is reported as such, never fabricated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from .db.models import AssetType


class DocumentError(ValueError):
    """Raised when a document cannot be read or has no extractable text."""


# -- text extraction --------------------------------------------------------
def extract_text(filename: str, raw: bytes) -> str:
    """Return the plain text of an uploaded file (PDF or text). Never guesses."""
    name = (filename or "").lower()
    if name.endswith(".pdf") or raw[:5] == b"%PDF-":
        return _extract_pdf_text(raw)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _extract_pdf_text(raw: bytes) -> str:
    try:
        import io

        from pypdf import PdfReader
    except Exception as exc:  # pragma: no cover - dependency wiring
        raise DocumentError(f"PDF support unavailable: {exc}") from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:
        raise DocumentError(f"could not read PDF: {exc}") from exc
    text = "\n".join(pages).strip()
    if not text:
        raise DocumentError(
            "no text found in PDF (a scanned image needs OCR, which is out of scope)"
        )
    return text


# -- classification (patent vs unpatented result) ---------------------------
# Explicit, auditable markers. Each is (label, compiled-pattern); a match is
# surfaced to the user as the reason for the classification.
_PATENT_MARKERS: list[tuple[str, re.Pattern]] = [
    ("claim heading", re.compile(r"\b(what is claimed|we claim|i claim|the claims? (is|are))\b", re.I)),
    ("patent number", re.compile(r"\b(?:EP|US|WO|CN|JP|DE|GB|FR)\s?\d[\d ,]{5,}\s?[AB]?\d?\b")),
    ("patent header", re.compile(r"\b(united states patent|european patent|patent application publication|patent no\.?)\b", re.I)),
    ("INID code", re.compile(r"\(\s*(?:54|57|71|72|73|21|22|45|51)\s*\)")),
    ("IPC class", re.compile(r"\bInt\.?\s?Cl\.?\b", re.I)),
]

# Markers that lean towards a non-patent research result (used only to explain).
_RESULT_MARKERS: list[tuple[str, re.Pattern]] = [
    ("references section", re.compile(r"\n\s*references\s*\n", re.I)),
    ("DOI", re.compile(r"\bdoi:\s*10\.\d{4,}", re.I)),
    ("deliverable/WP", re.compile(r"\b(deliverable|work package|work-package|wp\d)\b", re.I)),
    ("thesis/paper", re.compile(r"\b(thesis|dissertation|this paper|we present|preprint)\b", re.I)),
]


@dataclass
class DocumentClassification:
    asset_type: AssetType
    reasons: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return "patent" if self.asset_type is AssetType.patent else "unpatented result"


def classify_document(text: str) -> DocumentClassification:
    """Patent vs unpatented result, by explicit markers. Returns the reasons too."""
    patent_hits = [label for label, pat in _PATENT_MARKERS if pat.search(text)]
    result_hits = [label for label, pat in _RESULT_MARKERS if pat.search(text)]

    # A patent if it carries at least one strong patent marker AND patents are not
    # clearly outweighed by paper/deliverable markers; else an unpatented result.
    if patent_hits and len(patent_hits) >= len(result_hits):
        return DocumentClassification(
            AssetType.patent, [f"matched {h}" for h in patent_hits]
        )
    reasons = [f"matched {h}" for h in result_hits] or [
        "no patent markers found (no claims / patent number / INID codes)"
    ]
    return DocumentClassification(AssetType.project_result, reasons)


# -- field extraction -------------------------------------------------------
_HEADINGS = re.compile(
    r"^\s*\(?\d{0,2}\)?\s*(abstract|summary|background|claims?|description|"
    r"field of (the )?invention|references|introduction)\b",
    re.I,
)


def _clean(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text).strip()


# Patent front-page boilerplate that should never be part of a title — INID codes
# like (71)/(73), the applicant/assignee/inventor lines, and classification fields.
_TITLE_STOP = re.compile(
    r"\(\s*\d{2}\s*\)|\bApplicant\b|\bAssignee\b|\bInventor|\bU\.?\s?S\.?\s?Cl\b|"
    r"\bInt\.?\s?Cl\b|\bCPC\b|\bField of\b|\bPrior Publication\b|\bRelated\s+U\.?\s?S\b",
    re.I,
)


def _clean_title(text: str) -> str | None:
    """Strip patent front-page noise from a candidate title line.

    Cuts at the first boilerplate marker (INID code, applicant, classification),
    drops a leading (54)/'Title of Invention'/patent-number prefix, and trims
    stray punctuation. Returns None if nothing title-like remains.
    """
    s = _clean(text)
    cut = _TITLE_STOP.search(s)
    if cut:
        s = s[: cut.start()]
    s = re.sub(r"^\s*\(\s*54\s*\)\s*", "", s, flags=re.I)
    s = re.sub(r"^\s*title of (?:the )?invention\s*[:\-]?\s*", "", s, flags=re.I)
    s = re.sub(r"^\s*(?:united states patent|patent no\.?|US|EP|WO)\b[\s\d,./-]*", "", s, flags=re.I)
    s = _clean(s.strip(" .,:;-@#*|()/"))
    letters = sum(c.isalpha() for c in s)
    return s if letters >= 6 and len(s) <= 160 else None


def _first_title(text: str) -> str | None:
    # Prefer an explicit "Title of Invention" / (54) marker (cleaned), else the
    # first substantial line that reads like a title once boilerplate is stripped.
    m = re.search(r"(?:title of (?:the )?invention|\(\s*54\s*\))\s*[:\-]?\s*(.+)", text, re.I)
    if m:
        cleaned = _clean_title(m.group(1))
        if cleaned:
            return cleaned
    for line in text.splitlines():
        s = _clean(line)
        if not s or _HEADINGS.match(s) or " " not in s:
            continue
        cleaned = _clean_title(s)
        if cleaned:
            return cleaned
    return None


def _section(text: str, start: re.Pattern) -> str | None:
    """Text from a heading match until the next heading (or a blank gap)."""
    lines = text.splitlines()
    out: list[str] = []
    capturing = False
    for line in lines:
        if not capturing:
            m = start.search(line)
            if m:
                capturing = True
                # "What is claimed is: 1. ..." -> drop the trailing "is:" of the heading
                tail = re.sub(r"^\s*(is|are)\s*:", "", line[m.end():]).strip(" :.-")
                if tail and not _HEADINGS.match(tail):
                    out.append(tail)
            continue
        if _HEADINGS.match(line) or (not line.strip() and out):
            break
        if line.strip():
            out.append(line.strip())
    body = _clean(" ".join(out))
    return body or None


def extract_fields(text: str, asset_type: AssetType) -> dict:
    """Best-effort {title, abstract, claims_or_description} from the document text."""
    fields: dict[str, str] = {}
    title = _first_title(text)
    if title:
        fields["title"] = title

    abstract = _section(text, re.compile(r"\babstract\b", re.I)) or _section(
        text, re.compile(r"\bsummary\b", re.I)
    )
    if abstract:
        fields["abstract"] = abstract[:2000]

    claims = _section(text, re.compile(r"\b(what is claimed|we claim|claims?)\b", re.I))
    if claims is None:
        claims = _section(text, re.compile(r"\bdescription\b", re.I))
    if claims is None:
        # Fall back to the body after the abstract so there is something to profile.
        body = _clean(text)
        if abstract and abstract[:60] in body:
            body = body.split(abstract[:60], 1)[-1]
        claims = body[:2000] if body else None
    if claims:
        fields["claims_or_description"] = claims[:2000]

    return fields


@dataclass
class ParsedDocument:
    classification: DocumentClassification
    fields: dict
    char_count: int

    @property
    def asset_type(self) -> AssetType:
        return self.classification.asset_type


def parse_document(filename: str, raw: bytes) -> ParsedDocument:
    """Extract text, classify the document, and pull out the profilable fields."""
    text = extract_text(filename, raw)
    if not text.strip():
        raise DocumentError("the document has no readable text")
    classification = classify_document(text)
    fields = extract_fields(text, classification.asset_type)
    if "title" not in fields and "abstract" not in fields and "claims_or_description" not in fields:
        raise DocumentError("could not extract any title/abstract/description text")
    return ParsedDocument(classification=classification, fields=fields, char_count=len(text))


# -- bibliographic data (INID codes, publication number, kind code) ----------
# A patent front page carries its bibliographic data under standard INID codes
# (WIPO ST.9): (21) application number, (22) filing date, (30) priority, (43)/(45)
# publication / grant dates, (51) IPC, (71)/(73) applicant / proprietor, (72)
# inventors. Each value found is returned WITH the text it was read from, so the
# review page (and the stored provenance) can show exactly where it came from.
@dataclass
class Found:
    value: object
    evidence: str  # the snippet of the document the value was read from
    how: str  # e.g. "INID (72)", "kind code B2"


_PUB_NUMBER = re.compile(
    r"\b(EP|US|WO|DE|GB|FR|IT|CN|JP)\s?((?:\d{4}\s?/\s?\d{5,6})|(?:\d[\d ,.]{4,12}\d))\s?([ABU][1-9]?)\b")
_INID = re.compile(r"\(\s*(\d{2})\s*\)")  # any INID code ends the previous block
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DATE_PATTERNS = [
    (re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b"), "dmy"),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
    (re.compile(r"\b([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),\s*(\d{4})\b"), "mdy"),
    (re.compile(r"\b(\d{1,2})\s+([A-Z][a-z]{2})[a-z]*\.?\s+(\d{4})\b"), "dmy_text"),
]
_IPC = re.compile(r"\b([A-H]\d{2}[A-Z])\s?(\d{1,4}/\d{2,6})\b")
_NAME_STOP = re.compile(r"\s*(?:\d|\(|,\s*[A-Z]{2}\s*\(|$)")


def _first_date(text: str) -> str | None:
    best = None
    for pat, kind in _DATE_PATTERNS:
        m = pat.search(text)
        if not m or (best and m.start() > best[0]):
            continue
        a, b, c = m.groups()
        try:
            if kind == "dmy":
                d = date(int(c), int(b), int(a))
            elif kind == "ymd":
                d = date(int(a), int(b), int(c))
            elif kind == "mdy":
                d = date(int(c), _MONTHS[a.lower()[:3]], int(b))
            else:
                d = date(int(c), _MONTHS[b.lower()[:3]], int(a))
        except (ValueError, KeyError):
            continue
        best = (m.start(), d.isoformat())
    return best[1] if best else None


def _inid_blocks(text: str) -> dict[str, str]:
    """INID code -> the text that follows it, up to the next INID code (first occurrence)."""
    marks = list(_INID.finditer(text))
    out: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else min(len(text), m.end() + 200)
        out.setdefault(m.group(1), text[m.end():end].strip()[:400])
    return out


def _names(block: str) -> list[str]:
    """People / organisations listed in an INID block (one per ';' or line)."""
    block = re.sub(r"^(inventors?|applicants?|proprietors?|assignees?|patentees?)\s*:?\s*", "",
                   block.strip(), flags=re.I)
    names = []
    for part in re.split(r";|\n", block):
        part = part.strip(" ,.\t•·*-–")
        if not part:
            continue
        # "ROSSI, Mario 20100 Milano (IT)" -> "ROSSI, Mario"; "Acme Corp, Boston, MA (US)" -> "Acme Corp"
        bits = [b.strip() for b in part.split(",")]
        if len(bits) >= 2 and bits[0].isupper() and bits[1] and bits[1][0].isupper() and not bits[1].isupper():
            given = re.split(r"\s+\d|\s*\(", bits[1])[0]
            name = f"{bits[0]}, {given}"
        else:
            name = re.split(r"\s+\d|\s*\(", bits[0])[0]
        name = name.strip()
        if 2 <= len(name) <= 120 and name not in names:
            names.append(name)
    return names[:20]


def _snip(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= 140 else s[:137] + "…"


def extract_bibliographic(text: str) -> dict[str, Found]:
    """Best-effort bibliographic fields of a patent document, each with its evidence.

    Never guesses: a field not found is simply absent, and the person reviewing
    the upload fills it in (or loads the official record from EPO).
    """
    out: dict[str, Found] = {}
    head = text[:6000]  # bibliographic data sits on the front page
    m = _PUB_NUMBER.search(head)
    if m:
        number = re.sub(r"[\s,./]", "", m.group(2))
        out["publication_number"] = Found(f"{m.group(1)}{number}{m.group(3)}", _snip(m.group(0)), "patent number")
        kind = m.group(3)
        if m.group(1) in ("EP", "US", "DE", "GB", "FR", "IT") and kind.startswith("B"):
            out["legal_status"] = Found("granted", _snip(m.group(0)), f"kind code {kind}")
        elif kind.startswith("A"):
            out["legal_status"] = Found("published application", _snip(m.group(0)), f"kind code {kind}")
    blocks = _inid_blocks(head)
    for code, key in (("22", "filing_date"), ("30", "priority_date"), ("43", "publication_date"),
                      ("45", "grant_date")):
        if code in blocks:
            d = _first_date(blocks[code])
            if d:
                out[key] = Found(d, _snip(f"({code}) {blocks[code]}"), f"INID ({code})")
    if "21" in blocks:
        app_no = re.search(r"[A-Z]{0,2}\s?[\d][\d ./,]{4,}\d", blocks["21"])
        if app_no:
            out["application_number"] = Found(" ".join(app_no.group(0).split()), _snip(f"(21) {blocks['21']}"),
                                              "INID (21)")
    if "72" in blocks:
        names = _names(blocks["72"])
        if names:
            out["inventors"] = Found(names, _snip(f"(72) {blocks['72']}"), "INID (72)")
    for code in ("73", "71"):
        if code in blocks:
            names = _names(blocks[code])
            if names:
                out["owners"] = Found(names, _snip(f"({code}) {blocks[code]}"), f"INID ({code})")
                break
    codes = []
    for mm in _IPC.finditer(blocks.get("51", "") or head):
        c = f"{mm.group(1)} {mm.group(2)}"
        if c not in codes:
            codes.append(c)
    if codes:
        out["classification_codes"] = Found(codes[:12], _snip(f"(51) {blocks.get('51', codes[0])}"), "IPC classes")
    return out
