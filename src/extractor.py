"""Format-specific RFQ extraction.

Turns one RFQ file into an ExtractedRFQ: customer, raw line items and
non-item rows. Extraction never invents information: a value that is not in
the document stays None and the line carries a flag explaining why.

Supported inputs
  .txt / .eml  email text, including forwarded chains with later revisions
  .pdf         pdfplumber tables (falls back to text lines)
  .xlsx        openpyxl, header detection, blank cells, "same as above" rows
  image        only the permitted single-line stub for rfq_04_handwritten
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from rapidfuzz import fuzz

from .config import CUSTOMERS_CSV, STUB_ALLOWED_RFQ, STUB_FLAG


# --------------------------------------------------------------------------
# Data structures
# --------------------------------------------------------------------------

@dataclass
class RawLine:
    as_written: str                       # original source text, untouched
    description: str                      # text used for matching (qty/unit removed)
    quantity: Optional[float] = None
    unit: Optional[str] = None
    part_number: Optional[str] = None     # identifier given in a dedicated column
    flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    is_stub: bool = False

    def add_flag(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags.append(flag)


@dataclass
class ExtractedRFQ:
    rfq_id: str
    source_format: str
    customer_id: Optional[str]
    customer_name: Optional[str]
    lines: list[RawLine]
    non_item_rows: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Units and quantities
# --------------------------------------------------------------------------

UNIT_ALIASES = {
    "ea": "EA", "each": "EA", "pc": "EA", "pcs": "EA", "piece": "EA", "pieces": "EA",
    "bx": "BX", "box": "BX", "boxes": "BX",
    "cs": "CS", "case": "CS", "cases": "CS",
    "pr": "PR", "pair": "PR", "pairs": "PR",
    "pk": "PK", "pack": "PK", "packs": "PK",
    "rl": "RL", "roll": "RL", "rolls": "RL",
    "ft": "FT", "feet": "FT",
    "pail": "PAIL", "pails": "PAIL",
}
_UNIT_WORDS = "|".join(sorted(UNIT_ALIASES, key=len, reverse=True))
VAGUE_QUANTITY_WORDS = r"a few|a couple(?: of)?|some|several|a bunch of|multiple"
# words that, right after a number, mean the number is a spec, not a quantity
SPEC_UNIT_AFTER_NUMBER = re.compile(
    r"^\s*(?:hp|in\b|inch|\"|''|micron|mil\b|ml\b|oz\b|gal|gallon|rpm|psi|lb|#|v\b|vac|ft\b|x\s*\d|/|-\d)",
    re.IGNORECASE,
)


def normalize_unit(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return UNIT_ALIASES.get(text.lower(), text.upper())


def _to_number(text: str) -> float:
    return float(text.replace(",", ""))


def parse_quantity(text: str) -> tuple[Optional[float], Optional[str], str, list[str]]:
    """Find quantity and unit in a free-text item line.

    Returns (quantity, unit, description_without_quantity, flags).
    Handles quantity before or after the description, "x 3", "qty 24",
    ", 2 boxes", "- 300", and vague amounts such as "a few boxes".
    """
    flags: list[str] = []
    work = text.strip()

    # 1. explicit "qty N" anywhere
    m = re.search(r"\bqty\.?\s*:?\s*(\d[\d,]*(?:\.\d+)?)\b", work, re.IGNORECASE)
    if m:
        qty = _to_number(m.group(1))
        desc = (work[: m.start()] + work[m.end():]).strip(" -,;:")
        return qty, None, desc, flags

    # 2. vague quantity: "a few boxes"
    m = re.search(rf"(?:^|[\s,\-])({VAGUE_QUANTITY_WORDS})\s+({_UNIT_WORDS})\b", work, re.IGNORECASE)
    if m:
        flags.append("quantity_unspecified")
        desc = (work[: m.start()] + work[m.end():]).strip(" -,;:")
        return None, normalize_unit(m.group(2)), desc, flags

    # 3. trailing "x N" / "xN" -- but not a dimension such as '1/2-13 x 2'
    m = re.search(r"(?:^|\s)[x×]\s*(\d[\d,]*)\s*$", work, re.IGNORECASE)
    if m:
        before = work[: m.start()].strip(" -,;:")
        previous_token = before.split()[-1] if before.split() else ""
        if not re.fullmatch(r"[\d/.\-]+\"?", previous_token):
            return _to_number(m.group(1)), None, before, flags

    # 4. trailing ", N unit" / " - N unit" / " - N": the separator must be a comma or a
    #    spaced dash, so spec suffixes like 1/2-13 or AS568-214 are not quantities
    m = re.search(rf"(?:,|\s[\-–])\s*(\d[\d,]*(?:\.\d+)?)\s*({_UNIT_WORDS})?\s*$", work, re.IGNORECASE)
    if m:
        return _to_number(m.group(1)), normalize_unit(m.group(2)), work[: m.start()].strip(" -,;:"), flags

    # 5. leading "N [unit] description" (but not "3 HP", '2" gasket', "1/2-13")
    m = re.match(rf"^(\d[\d,]*(?:\.\d+)?)\s+(?:({_UNIT_WORDS})\b\s*)?(.+)$", work, re.IGNORECASE)
    if m and not SPEC_UNIT_AFTER_NUMBER.match(work[len(m.group(1)):]):
        return _to_number(m.group(1)), normalize_unit(m.group(2)), m.group(3).strip(" -,;:"), flags

    # 6. a unit word with a number somewhere before it: "... 2 cases"
    m = re.search(rf"\b(\d[\d,]*)\s+({_UNIT_WORDS})\b", work, re.IGNORECASE)
    if m:
        desc = (work[: m.start()] + work[m.end():]).strip(" -,;:")
        return _to_number(m.group(1)), normalize_unit(m.group(2)), desc, flags

    flags.append("missing_quantity")
    return None, None, work, flags


def build_free_text_line(text: str) -> RawLine:
    """Create a RawLine from one free-text request line (email bullet, etc.)."""
    original = text.strip()
    body = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", original)

    # Parenthetical remarks are kept as notes, not used as quantities.
    remarks = re.findall(r"\(([^)]*)\)", body)
    core = re.sub(r"\s*\([^)]*\)", "", body).strip()

    qty, unit, desc, flags = parse_quantity(core)
    line = RawLine(as_written=body, description=desc, quantity=qty, unit=unit)
    for f in flags:
        line.add_flag(f)
    for remark in remarks:
        line.notes.append(f"Customer remark: {remark.strip()}")
        if re.search(r"\b(?:usually|normally)\b.*\b(?:" + _UNIT_WORDS + r")\b", remark, re.IGNORECASE):
            # e.g. "300 (we usually get boxes)": count of pieces vs boxes is unclear
            line.add_flag("unit_ambiguous")
            line.notes.append("Quantity unit unclear: the number may be pieces or packages; confirm with the customer")
    if re.search(r"\b(?:same|like)\b.*\b(?:last|previous|prior)\s+(?:order|time|quote)\b", body, re.IGNORECASE):
        line.add_flag("references_order_history")
        line.notes.append("Refers to a previous order that is not available to this pipeline.")
    return line


# --------------------------------------------------------------------------
# Customers
# --------------------------------------------------------------------------

def load_customers(path: Path = CUSTOMERS_CSV) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def identify_customer(text: str, customers: list[dict]) -> tuple[Optional[str], Optional[str]]:
    """Match a customer by name in the text, then by sender email domain."""
    lowered = text.lower()
    best: tuple[float, Optional[dict]] = (0.0, None)
    for cust in customers:
        name = cust["name"].lower().rstrip(".")
        score = fuzz.partial_ratio(name, lowered) if len(name) >= 6 else 0
        if score > best[0]:
            best = (score, cust)
    if best[1] is not None and best[0] >= 92:
        return best[1]["customer_id"], best[1]["name"]

    domains = re.findall(r"@([a-z0-9-]+)\.", lowered)
    domains = [d for d in domains if "ridgeline" not in d]
    best = (0.0, None)
    for dom in domains:
        for cust in customers:
            name = _compact(cust["name"])
            score = fuzz.partial_ratio(dom, name) if len(dom) >= 5 else 0
            if score > best[0]:
                best = (score, cust)
    if best[1] is not None and best[0] >= 90:
        return best[1]["customer_id"], best[1]["name"]
    return None, None


# --------------------------------------------------------------------------
# Email / plain text
# --------------------------------------------------------------------------

SEGMENT_MARKER = re.compile(
    r"^\s*-{2,}\s*(?:forwarded message|original message)\s*-{2,}\s*$|^\s*on .{5,} wrote:\s*$",
    re.IGNORECASE,
)
HEADER_LINE = re.compile(r"^(?:from|to|cc|date|sent|subject):", re.IGNORECASE)
SIGNOFF = re.compile(
    r"^(?:thanks|thank you|regards|best|cheers|sincerely|sent from my)\b", re.IGNORECASE
)
BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S")
INTRO = re.compile(
    r"(?:^(?:hi|hello|hey|dear)\b)|(?::\s*$)|(?:\b(?:can you|could you|please)\s+(?:quote|send|price)\b)",
    re.IGNORECASE,
)


@dataclass
class _Segment:
    headers: list[str]
    body: list[str]


def _split_segments(text: str) -> list[_Segment]:
    """Split an email (or forwarded chain) into messages, newest first."""
    segments: list[_Segment] = []
    current = _Segment([], [])
    in_headers = True
    for raw in text.splitlines():
        line = raw.rstrip()
        if SEGMENT_MARKER.match(line):
            segments.append(current)
            current, in_headers = _Segment([], []), True
            continue
        if in_headers and HEADER_LINE.match(line):
            current.headers.append(line)
            continue
        if in_headers and not line.strip():
            if current.headers:
                in_headers = False
            continue
        in_headers = False
        current.body.append(line)
    segments.append(current)
    return [s for s in segments if s.headers or any(b.strip() for b in s.body)]


def _body_lines(segment: _Segment) -> list[str]:
    """Body lines before the sign-off, with quoted ('>') lines unquoted."""
    out = []
    for line in segment.body:
        stripped = line.strip()
        if SIGNOFF.match(stripped):
            break
        if stripped.startswith(">"):
            stripped = stripped.lstrip("> ").strip()
        out.append(stripped)
    return out


QTY_REVISION = re.compile(
    r"\b(?:bump|change|increase|raise|reduce|drop|lower|make|update)\s+the\s+([a-z\- ]+?)\s+(?:qty\s+)?to\s+(\d[\d,]*)\b",
    re.IGNORECASE,
)
SPEC_REVISION = re.compile(
    r"\bmake\s+the\s+([a-z\- ]+?)\s+(\d+(?:\.\d+)?)\s*([a-z\"]+)?\s+not\s+(?:the\s+)?(\d+(?:\.\d+)?)\s*([a-z\"]+)?",
    re.IGNORECASE,
)
NO_CHANGE = re.compile(r"\b([a-z\- ]+?)\s+(?:is|are)\s+fine\s+as\s+is\b", re.IGNORECASE)


def _singular(word: str) -> str:
    word = word.lower().strip()
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _find_target(lines: list[RawLine], phrase: str) -> Optional[RawLine]:
    words = [_singular(w) for w in re.findall(r"[a-z]+", phrase.lower()) if w not in {"the", "a"}]
    if not words:
        return None
    head = words[-1]
    hits = [ln for ln in lines if head in {_singular(w) for w in re.findall(r"[a-z]+", ln.description.lower())}]
    return hits[0] if len(hits) == 1 else None


def _apply_revisions(lines: list[RawLine], newer_text: str, non_item_rows: list[str]) -> None:
    """Apply explicit revisions found in newer messages of a thread."""
    for m in SPEC_REVISION.finditer(newer_text):
        target = _find_target(lines, m.group(1))
        new_val, new_unit, old_val = m.group(2), (m.group(3) or m.group(5) or ""), m.group(4)
        if target is None or not new_unit:
            non_item_rows.append(m.group(0))
            continue
        pattern = re.compile(rf"\b{re.escape(old_val)}\s*{re.escape(new_unit)}\b", re.IGNORECASE)
        if pattern.search(target.description):
            target.description = pattern.sub(f"{new_val} {new_unit.upper()}", target.description, count=1)
            target.add_flag("revised_in_thread")
            target.notes.append(
                f"Revised per later message: {old_val} {new_unit.upper()} -> {new_val} {new_unit.upper()} "
                f"(\"{m.group(0).strip()}\")."
            )
        else:
            non_item_rows.append(m.group(0))
    for m in QTY_REVISION.finditer(newer_text):
        target = _find_target(lines, m.group(1))
        if target is None:
            non_item_rows.append(m.group(0))
            continue
        old = target.quantity
        target.quantity = _to_number(m.group(2))
        target.add_flag("revised_in_thread")
        old_text = "unspecified" if old is None else f"{old:g}"
        target.notes.append(
            f"Quantity revised per later message: {old_text} -> {target.quantity:g} (\"{m.group(0).strip()}\")."
        )
    for m in NO_CHANGE.finditer(newer_text):
        target = _find_target(lines, m.group(1))
        if target is not None:
            target.notes.append(f"Confirmed unchanged in later message (\"{m.group(0).strip()}\").")


def extract_email(path: Path, customers: list[dict]) -> ExtractedRFQ:
    text = path.read_text(encoding="utf-8", errors="replace")
    segments = _split_segments(text)
    bodies = [_body_lines(s) for s in segments]

    has_bullets = any(BULLET.match(line) for body in bodies for line in body)
    lines: list[RawLine] = []
    non_item_rows: list[str] = []
    seen: dict[str, RawLine] = {}
    item_segment_index: Optional[int] = None

    # Items are read oldest message first so newer messages can revise them.
    for index in range(len(bodies) - 1, -1, -1):
        body = bodies[index]
        for line in body:
            if not line.strip():
                continue
            if has_bullets:
                if not BULLET.match(line):
                    continue
            elif INTRO.search(line) or HEADER_LINE.match(line):
                continue
            item = build_free_text_line(line)
            key = re.sub(r"\s+", " ", item.as_written.lower())
            if key in seen:  # duplicated quoted content
                continue
            seen[key] = item
            lines.append(item)
            item_segment_index = index if item_segment_index is None else item_segment_index

    # Newer messages (lower index than the one holding the items) can revise items.
    if item_segment_index is not None:
        for index in range(item_segment_index - 1, -1, -1):
            newer = " ".join(l for l in bodies[index] if l and not BULLET.match(l))
            _apply_revisions(lines, newer, non_item_rows)

    cust_id, cust_name = identify_customer(text, customers)
    return ExtractedRFQ(path.stem, "email", cust_id, cust_name, lines, non_item_rows)


# --------------------------------------------------------------------------
# Tabular helpers (PDF and Excel)
# --------------------------------------------------------------------------

HEADER_KEYWORDS = {
    "part": re.compile(r"part|item\s*#|item no|sku|supplier", re.IGNORECASE),
    "description": re.compile(r"desc", re.IGNORECASE),
    "quantity": re.compile(r"^\s*(?:qty|quantity|quan)\b", re.IGNORECASE),
    "unit": re.compile(r"\b(?:uom|unit|u/m)\b", re.IGNORECASE),
    "notes": re.compile(r"note|comment|remark", re.IGNORECASE),
    "line": re.compile(r"^\s*(?:line|ln|#)\s*$", re.IGNORECASE),
}
REFERENCE_ROW = re.compile(
    r"\b(?:same\s+as\s+(?:above|line\s*(\d+)|previous|prior)|ditto|as\s+above)\b", re.IGNORECASE
)
INSTRUCTION_ROW = re.compile(
    r"\b(?:deliver|delivery|ship|shipping|dock|receiving|call|contact|please|terms|due|"
    r"invoice|billing|note|attn|attention|hours|closes|opens)\b",
    re.IGNORECASE,
)
SIZE_TOKEN = re.compile(r"(\d+-\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*(\"|''|in\b|inch)?")


def _map_header(row: list) -> Optional[dict[str, int]]:
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(row):
        if cell is None:
            continue
        text = str(cell).strip()
        for key, pattern in HEADER_KEYWORDS.items():
            if key not in mapping and pattern.search(text):
                mapping[key] = idx
                break
    if "description" in mapping and "quantity" in mapping:
        return mapping
    return None


def _cell(row: list, mapping: dict[str, int], key: str) -> Optional[str]:
    idx = mapping.get(key)
    if idx is None or idx >= len(row) or row[idx] is None:
        return None
    text = str(row[idx]).strip()
    return text or None


def _parse_table_qty(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    m = re.fullmatch(r"\s*(\d[\d,]*(?:\.\d+)?)\s*", str(raw))
    return _to_number(m.group(1)) if m else None


def _override_size(base: str, override: str) -> Optional[str]:
    """Replace the first size token in `base` with the size in `override`."""
    new = SIZE_TOKEN.search(override)
    old = SIZE_TOKEN.search(base)
    if not new or not old:
        return None
    replacement = new.group(1) + (new.group(2) or old.group(2) or "")
    return base[: old.start()] + replacement + base[old.end():]


def _rows_to_lines(rows: list[list], mapping: dict[str, int]) -> tuple[list[RawLine], list[str]]:
    lines: list[RawLine] = []
    non_item_rows: list[str] = []
    for row in rows:
        values = [str(c).strip() for c in row if c is not None and str(c).strip()]
        if not values:
            continue  # blank row
        part = _cell(row, mapping, "part")
        desc = _cell(row, mapping, "description")
        qty_raw = _cell(row, mapping, "quantity")
        unit = normalize_unit(_cell(row, mapping, "unit"))
        notes = _cell(row, mapping, "notes")
        qty = _parse_table_qty(qty_raw)

        if part is None and qty_raw is None and unit is None and (
            desc is None or INSTRUCTION_ROW.search(" ".join(values))
        ):
            non_item_rows.append(" ".join(values))  # instruction / comment row
            continue

        as_written = " | ".join(values)
        description = " ".join(x for x in (desc, notes) if x) or (part or "")
        item = RawLine(as_written=as_written, description=description, quantity=qty, unit=unit, part_number=part)
        if notes:
            item.notes.append(f"Row note: {notes}")
        if qty is None:
            item.add_flag("missing_quantity" if qty_raw is None else "quantity_unspecified")

        ref = REFERENCE_ROW.search(desc or "")
        if ref and lines:
            src_index = int(ref.group(1)) - 1 if ref.group(1) else len(lines) - 1
            if 0 <= src_index < len(lines):
                base = lines[src_index]
                base_desc = base.description
                tail = (desc or "")[ref.end():]
                override = re.sub(r"^\s*(?:but|except|with)\s+", "", tail, flags=re.IGNORECASE).strip()
                derived = _override_size(base_desc, override) if override else base_desc
                item.description = " ".join(x for x in (derived or base_desc, notes) if x)
                item.add_flag("references_previous_row")
                item.notes.append(
                    f"Description derived from line {src_index + 1} (\"{base_desc}\")"
                    + (f" with override \"{override}\"" if override else "")
                    + "; that line's part number was not reused."
                )
        lines.append(item)
    return lines, non_item_rows


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def extract_pdf(path: Path, customers: list[dict]) -> ExtractedRFQ:
    import pdfplumber

    lines: list[RawLine] = []
    non_item_rows: list[str] = []
    text_parts: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            text_parts.append(page.extract_text() or "")
            for table in page.extract_tables():
                if not table:
                    continue
                mapping = None
                for start, row in enumerate(table):
                    mapping = _map_header(row)
                    if mapping:
                        found, extra = _rows_to_lines(table[start + 1:], mapping)
                        lines.extend(found)
                        non_item_rows.extend(extra)
                        break
    full_text = "\n".join(text_parts)
    for raw in full_text.splitlines():
        if re.match(r"^\s*(?:ship\s+to|deliver(?:y)?\s+to|note|notes|instructions?)\s*:", raw, re.IGNORECASE):
            non_item_rows.append(raw.strip())
    if not lines:  # no table found: fall back to bullet-like text lines
        for raw in full_text.splitlines():
            if BULLET.match(raw):
                lines.append(build_free_text_line(raw))
    cust_id, cust_name = identify_customer(full_text, customers)
    return ExtractedRFQ(path.stem, "pdf", cust_id, cust_name, lines, non_item_rows)


# --------------------------------------------------------------------------
# Excel
# --------------------------------------------------------------------------

def extract_xlsx(path: Path, customers: list[dict]) -> ExtractedRFQ:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    lines: list[RawLine] = []
    non_item_rows: list[str] = []
    text_parts: list[str] = []
    try:
        for ws in wb.worksheets:
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            for r in rows:
                text_parts.append(" ".join(str(c) for c in r if c is not None))
            for start, row in enumerate(rows):
                mapping = _map_header(row)
                if mapping:
                    found, extra = _rows_to_lines(rows[start + 1:], mapping)
                    lines.extend(found)
                    non_item_rows.extend(extra)
                    break
    finally:
        wb.close()
    cust_id, cust_name = identify_customer("\n".join(text_parts), customers)
    return ExtractedRFQ(path.stem, "xlsx", cust_id, cust_name, lines, non_item_rows)


# --------------------------------------------------------------------------
# Image stub
# --------------------------------------------------------------------------

def extract_image_stub(path: Path) -> ExtractedRFQ:
    if path.stem != STUB_ALLOWED_RFQ:
        raise ValueError(f"{path.name}: only {STUB_ALLOWED_RFQ} may be stubbed; no OCR is available")
    stub = RawLine(
        as_written=f"Handwritten request list ({path.name}); not transcribed",
        description="",
        is_stub=True,
        flags=[STUB_FLAG],
        notes=[
            "Stub: this RFQ is a photo of a handwritten list. The pipeline is local and "
            "deterministic with no OCR, so a person must transcribe it before quoting."
        ],
    )
    return ExtractedRFQ(path.stem, "image", None, None, [stub], [])


# --------------------------------------------------------------------------
# Dispatcher
# --------------------------------------------------------------------------

def extract(path: Path, customers: Optional[list[dict]] = None) -> ExtractedRFQ:
    customers = customers if customers is not None else load_customers()
    suffix = path.suffix.lower()
    if suffix in (".txt", ".eml"):
        result = extract_email(path, customers)
    elif suffix == ".pdf":
        result = extract_pdf(path, customers)
    elif suffix == ".xlsx":
        result = extract_xlsx(path, customers)
    elif suffix in (".png", ".jpg", ".jpeg"):
        result = extract_image_stub(path)
    else:
        raise ValueError(f"unsupported RFQ format: {path.name}")
    _flag_duplicates(result.lines)
    return result


def _flag_duplicates(lines: list[RawLine]) -> None:
    seen: dict[str, int] = {}
    for i, line in enumerate(lines):
        if line.is_stub:
            continue
        key = re.sub(r"\s+", " ", (line.part_number or "") + "|" + line.description.lower()).strip()
        if key in seen:
            line.add_flag("possible_duplicate")
            line.notes.append(f"Looks like a repeat of line {seen[key] + 1}.")
        else:
            seen[key] = i
