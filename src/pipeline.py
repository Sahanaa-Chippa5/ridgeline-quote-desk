"""End-to-end pipeline: extract -> match -> validate -> write outputs/<rfq_id>.json.

Produces draft line items for a human quote desk. It never prices, approves
or sends a quotation, and it never reads answer_key/.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from . import config
from .extractor import ExtractedRFQ, RawLine, extract, load_customers
from .matcher import Matcher, MatchResult
from .schema import LineItem, RFQOutput


@dataclass
class DocumentReport:
    rfq_id: str
    source: str
    ok: bool
    seconds: float
    output_path: Optional[Path] = None
    lines: int = 0
    matched: int = 0
    needs_review: int = 0
    methods: Counter = field(default_factory=Counter)
    error: Optional[str] = None


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 3)


def build_line(index: int, raw: RawLine, match: Optional[MatchResult], threshold: float) -> LineItem:
    flags = list(raw.flags)
    notes = list(raw.notes)
    part = method = None
    confidence = None
    if match is not None:
        part, method, confidence = match.ridgeline_part_number, match.match_method, _round(match.confidence)
        for f in match.flags:
            if f not in flags:
                flags.append(f)
        notes.extend(match.notes)
    if part is not None and confidence is not None and confidence < threshold and "low_confidence" not in flags:
        flags.append("low_confidence")
    if raw.quantity is None and not raw.is_stub and not {"missing_quantity", "quantity_unspecified"} & set(flags):
        flags.append("missing_quantity")

    needs_review = (
        raw.is_stub
        or part is None
        or raw.quantity is None
        or confidence is None
        or confidence < threshold
        or any(f in config.REVIEW_FLAGS for f in flags)
    )
    return LineItem(
        line=index,
        as_written=raw.as_written,
        quantity=raw.quantity,
        unit=raw.unit,
        ridgeline_part_number=part,
        match_method=method,
        confidence=confidence,
        needs_review=needs_review,
        flags=flags,
        note=" ".join(n if n.rstrip().endswith((".", "!", "?")) else n.rstrip() + "." for n in notes) if notes else None,
    )


def build_output(extracted: ExtractedRFQ, matcher: Matcher, threshold: float) -> RFQOutput:
    items = []
    for index, raw in enumerate(extracted.lines, start=1):
        match = None if raw.is_stub else matcher.match(raw.description, raw.part_number, raw.unit)
        if match is not None and match.ridgeline_part_number is not None:
            # guard: never emit an identifier that is not in the catalog
            if matcher.catalog.get(match.ridgeline_part_number) is None:
                raise RuntimeError(f"matcher returned unknown part {match.ridgeline_part_number}")
        items.append(build_line(index, raw, match, threshold))
    if not items:
        raise ValueError("no line items were extracted")
    return RFQOutput(
        rfq_id=extracted.rfq_id,
        customer_id=extracted.customer_id,
        customer_name=extracted.customer_name,
        lines=items,
        non_item_rows=extracted.non_item_rows,
    )


def write_output(output: RFQOutput, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{output.rfq_id}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(output.to_output(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def discover_rfqs(rfq_dir: Path) -> list[Path]:
    return sorted(
        p for p in rfq_dir.iterdir()
        if p.is_file() and p.suffix.lower() in config.SUPPORTED_EXTENSIONS and p.stem.startswith("rfq_")
    )


def process_document(path: Path, matcher: Matcher, customers: list[dict], threshold: float, out_dir: Path) -> DocumentReport:
    start = time.perf_counter()
    report = DocumentReport(rfq_id=path.stem, source=path.name, ok=False, seconds=0.0)
    try:
        extracted = extract(path, customers)
        output = build_output(extracted, matcher, threshold)
        # round-trip through the schema exactly as written to disk
        RFQOutput.model_validate(output.to_output())
        report.output_path = write_output(output, out_dir)
        report.ok = True
        report.lines = len(output.lines)
        report.matched = sum(1 for l in output.lines if l.ridgeline_part_number)
        report.needs_review = sum(1 for l in output.lines if l.needs_review)
        report.methods = Counter(l.match_method or "unmatched" for l in output.lines)
    except ValidationError as exc:
        report.error = f"schema validation failed: {exc.error_count()} error(s): {exc.errors()[0]['msg']}"
    except Exception as exc:  # explicit per-document failure; other documents continue
        report.error = f"{type(exc).__name__}: {exc}"
    if not report.ok:
        # never leave a previous run's output behind for a document that failed now
        stale = out_dir / f"{path.stem}.json"
        if stale.exists():
            stale.unlink()
            report.error += " (previous output removed)"
    report.seconds = time.perf_counter() - start
    return report


def run(
    rfq_dir: Path = config.RFQ_DIR,
    out_dir: Path = config.OUTPUT_DIR,
    threshold: Optional[float] = None,
    only: Optional[list[str]] = None,
) -> list[DocumentReport]:
    threshold = config.get_confidence_threshold() if threshold is None else threshold
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0 and 1")
    matcher = Matcher(threshold=threshold)
    customers = load_customers()
    paths = discover_rfqs(rfq_dir)
    if only:
        paths = [p for p in paths if p.stem in set(only)]
    return [process_document(p, matcher, customers, threshold, out_dir) for p in paths]


def format_report(reports: list[DocumentReport], threshold: float) -> str:
    header = f"{'RFQ':<26}{'Lines':>6}{'Matched':>9}{'Review':>8}{'Time (ms)':>11}  Methods"
    rows = [f"Confidence threshold: {threshold:.2f}", header, "-" * len(header)]
    for r in reports:
        if not r.ok:
            rows.append(f"{r.rfq_id:<26}  FAILED: {r.error}")
            continue
        methods = ", ".join(f"{k}={v}" for k, v in sorted(r.methods.items()))
        rows.append(f"{r.rfq_id:<26}{r.lines:>6}{r.matched:>9}{r.needs_review:>8}{r.seconds * 1000:>11.1f}  {methods}")
    ok = [r for r in reports if r.ok]
    rows.append("-" * len(header))
    rows.append(
        f"{'TOTAL':<26}{sum(r.lines for r in ok):>6}{sum(r.matched for r in ok):>9}"
        f"{sum(r.needs_review for r in ok):>8}{sum(r.seconds for r in reports) * 1000:>11.1f}"
        f"  {len(ok)}/{len(reports)} documents written"
    )
    return "\n".join(rows)
