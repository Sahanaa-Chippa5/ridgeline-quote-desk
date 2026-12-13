"""Project configuration: paths, thresholds and shared constants.

Everything here is deterministic and local. The confidence threshold can be
overridden with the RIDGELINE_CONFIDENCE_THRESHOLD environment variable or
the --threshold flag of main.py.
"""

from __future__ import annotations

import os
from pathlib import Path

# --------------------------------------------------------------------------
# Paths (all relative to the repository root, resolved with pathlib)
# --------------------------------------------------------------------------
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
RFQ_DIR: Path = PROJECT_ROOT / "rfqs"
OUTPUT_DIR: Path = PROJECT_ROOT / "outputs"
PRODUCTS_CSV: Path = PROJECT_ROOT / "products.csv"
CUSTOMERS_CSV: Path = PROJECT_ROOT / "customers.csv"
CROSS_REFERENCE_CSV: Path = PROJECT_ROOT / "cross_reference.csv"
# The answer key path is deliberately not defined here: only evaluation/evaluate.py knows it.
EVALUATION_DIR: Path = PROJECT_ROOT / "evaluation"

# --------------------------------------------------------------------------
# Thresholds
# --------------------------------------------------------------------------
# 0.80 was the initial value; evaluation/evaluate.py measured 0.70/0.80/0.90 on the
# three labelled RFQs, found no difference in errors or review load, and the tie
# rule (prefer the stricter threshold) selected 0.90. See evaluation/results.json.
DEFAULT_CONFIDENCE_THRESHOLD: float = 0.90


def get_confidence_threshold() -> float:
    """Threshold below which a matched line is sent to human review."""
    raw = os.getenv("RIDGELINE_CONFIDENCE_THRESHOLD")
    if raw is None or not raw.strip():
        return DEFAULT_CONFIDENCE_THRESHOLD
    value = float(raw)
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"RIDGELINE_CONFIDENCE_THRESHOLD must be between 0 and 1, got {value}")
    return value


# Description matching (heuristic scores, not calibrated probabilities)
FUZZY_MIN_SCORE: float = 0.45          # combined score below this -> no candidate
AMBIGUITY_GAP: float = 0.05            # top-2 gap below this -> ambiguous, no match
CLOSE_ALTERNATIVE_GAP: float = 0.12    # top-2 gap below this -> flagged, confidence reduced
MAX_DESCRIPTION_CONFIDENCE: float = 0.95

# Fixed confidences for deterministic identifier matches
CONF_RIDGELINE_EXACT: float = 0.99
CONF_CROSS_REFERENCE: float = 0.97
CONF_CROSS_REFERENCE_NOTED: float = 0.85   # cross-reference row carries a caution note
CONF_REPLACEMENT: float = 0.75             # discontinued item mapped to documented replacement
CONF_SPEC_CONFLICT: float = 0.50           # identifier match contradicts the written description

# --------------------------------------------------------------------------
# Output contract constants (mirrors check_submission.py)
# --------------------------------------------------------------------------
MATCH_METHODS: tuple[str, ...] = ("ridgeline_part_number", "cross_reference", "description", "llm")
STUB_FLAG: str = "stub"
STUB_ALLOWED_RFQ: str = "rfq_04_handwritten"
SUPPORTED_EXTENSIONS: tuple[str, ...] = (".txt", ".eml", ".pdf", ".xlsx", ".png", ".jpg", ".jpeg")

# Flags that always force needs_review=true
REVIEW_FLAGS: frozenset[str] = frozenset({
    "stub",
    "missing_quantity",
    "quantity_unspecified",
    "unit_ambiguous",
    "references_previous_row",
    "references_order_history",
    "discontinued_replacement",
    "cross_reference_note",
    "ambiguous_cross_reference",
    "unknown_competitor_part",
    "unknown_ridgeline_part",
    "cross_reference_spec_conflict",
    "ambiguous_match",
    "close_alternative",
    "no_catalog_match",
    "low_confidence",
    "possible_duplicate",
    "unit_mismatch",
})
# Informational flags (kept on the line, do not force review on their own):
#   revised_in_thread - an explicit later instruction in the email thread was applied
