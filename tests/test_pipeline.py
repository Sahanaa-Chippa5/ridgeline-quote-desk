"""Focused tests on synthetic data. They never read answer_key/.

The catalog fixtures are tiny synthetic CSVs written to a temp folder, so the
tests do not depend on (or memorise) the real dataset.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from src import config, pipeline
from src.extractor import (
    RawLine,
    _map_header,
    _rows_to_lines,
    build_free_text_line,
    extract,
    identify_customer,
    parse_quantity,
)
from src.matcher import Catalog, Matcher
from src.schema import LineItem, RFQOutput, validate_output

ROOT = Path(__file__).resolve().parent.parent

PRODUCTS = """part_number,description,category,unit,list_price,status,replaced_by,primary_warehouse
RL900001,"Deep groove ball bearing 6204-2RS, rubber sealed both sides",Bearings,EA,1.00,active,,DAL
RL900002,"Deep groove ball bearing 6204-ZZ, metal shielded both sides",Bearings,EA,1.00,active,,DAL
RL900003,"Deep groove ball bearing 6205-2RS, rubber sealed both sides",Bearings,EA,1.00,active,,DAL
RL900010,"Hex cap screw 3/8-16 x 1 in, grade 5, zinc plated, box of 100",Fasteners,BX,1.00,active,,DAL
RL900011,"Hex cap screw 3/8-16 x 1 in, grade 8, yellow zinc, box of 100",Fasteners,BX,1.00,active,,DAL
RL900020,"Ball valve 1/2 in, lead-free brass, full port, NPT, 600 WOG",Valves,EA,1.00,active,,DAL
RL900021,"Ball valve 3/4 in, lead-free brass, full port, NPT, 600 WOG",Valves,EA,1.00,active,,DAL
RL900022,"Ball valve 3/4 in, 316 stainless steel, full port, NPT, 1000 WOG",Valves,EA,1.00,active,,DAL
RL900030,"Lithium complex grease, NLGI #2, 14 oz cartridge, case of 10",Lubrication,CS,1.00,active,,DAL
RL900031,"Food-grade H1 grease, NLGI #2, 14 oz cartridge, case of 10",Lubrication,CS,1.00,active,,DAL
RL900040,"Hydraulic fitting, JIC -08 (1/2 in) male to 1/2 in NPT male, 90 deg elbow, steel",Hydraulics,EA,1.00,discontinued,RL900041,PHX
RL900041,"Hydraulic fitting, JIC -08 (1/2 in) male to 1/2 in NPT male, 90 deg elbow, forged steel, Gen 2",Hydraulics,EA,1.00,active,,PHX
RL900050,"Cut-resistant gloves, ANSI A4, nitrile palm coating, size M",Safety,PR,1.00,active,,DAL
RL900051,"Disposable nitrile gloves, 5 mil, powder-free, size M, box of 100",Safety,BX,1.00,active,,DAL
"""
XREF = """competitor,competitor_part_number,ridgeline_part_number,notes,last_verified
Apex,APX-100,RL900001,,2025-01-01
Apex,APX-1000,RL900002,,2025-01-01
Apex,APX-JIC,RL900040,,2025-01-01
North,NF-DUP,RL900020,,2025-01-01
North,NF-DUP,RL900021,dup?,2025-01-01
North,NF-NOTE,RL900003,close sub,2025-01-01
North,NF-GHOST,RL999999,,2025-01-01
"""
CUSTOMERS = [
    {"customer_id": "C1", "name": "Acme Widget Works", "region": "x", "pricing_tier": "x"},
    {"customer_id": "C2", "name": "Blue River Foods", "region": "x", "pricing_tier": "x"},
]


@pytest.fixture(scope="module")
def matcher(tmp_path_factory) -> Matcher:
    folder = tmp_path_factory.mktemp("catalog")
    (folder / "products.csv").write_text(PRODUCTS, encoding="utf-8")
    (folder / "xref.csv").write_text(XREF, encoding="utf-8")
    return Matcher(Catalog(folder / "products.csv", folder / "xref.csv"), threshold=0.80)


def line_dict(**overrides) -> dict:
    base = {
        "line": 1, "as_written": "10 ea widget", "quantity": 10, "unit": "EA",
        "ridgeline_part_number": "RL900001", "match_method": "description",
        "confidence": 0.9, "needs_review": False, "flags": [],
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------
# Exact and cross-reference matches
# --------------------------------------------------------------------------

def test_exact_ridgeline_part_number(matcher):
    r = matcher.match("RL900003", None, None)
    assert (r.ridgeline_part_number, r.match_method) == ("RL900003", "ridgeline_part_number")
    assert r.confidence == config.CONF_RIDGELINE_EXACT


def test_unknown_ridgeline_part_is_not_emitted(matcher):
    r = matcher.match("RL123456", None, None)
    assert r.ridgeline_part_number is None
    assert "unknown_ridgeline_part" in r.flags


def test_cross_reference_exact_token(matcher):
    r = matcher.match("ball bearing", "APX-100", "EA")
    assert (r.ridgeline_part_number, r.match_method) == ("RL900001", "cross_reference")


@pytest.mark.parametrize("token", ["APX-10", "APX-1000X", "XAPX-100"])
def test_cross_reference_no_substring_collision(matcher, token):
    r = matcher.match("", token, None)
    assert r.ridgeline_part_number is None


def test_cross_reference_longer_code_is_its_own_match(matcher):
    assert matcher.match("", "APX-1000", None).ridgeline_part_number == "RL900002"


def test_ambiguous_cross_reference_not_auto_picked(matcher):
    r = matcher.match("", "NF-DUP", None)
    assert r.ridgeline_part_number is None
    assert "ambiguous_cross_reference" in r.flags


def test_cross_reference_note_forces_review_flag(matcher):
    r = matcher.match("", "NF-NOTE", None)
    assert r.ridgeline_part_number == "RL900003"
    assert "cross_reference_note" in r.flags
    assert r.confidence == config.CONF_CROSS_REFERENCE_NOTED


def test_cross_reference_to_missing_catalog_part(matcher):
    r = matcher.match("", "NF-GHOST", None)
    assert r.ridgeline_part_number is None
    assert "unknown_ridgeline_part" in r.flags


def test_discontinued_part_mapped_to_replacement_and_flagged(matcher):
    r = matcher.match("JIC -08 90 elbow", "APX-JIC", "EA")
    assert r.ridgeline_part_number == "RL900041"
    assert "discontinued_replacement" in r.flags
    assert r.confidence <= config.CONF_REPLACEMENT


# --------------------------------------------------------------------------
# Description matching, specs, ambiguity, unknown products
# --------------------------------------------------------------------------

def test_description_match_uses_specs(matcher):
    r = matcher.match("6204-2RS bearings", None, "EA")
    assert (r.ridgeline_part_number, r.match_method) == ("RL900001", "description")
    assert 0 < r.confidence <= config.MAX_DESCRIPTION_CONFIDENCE


def test_incompatible_spec_is_rejected(matcher):
    # grade 9 does not exist; grade-5/grade-8 candidates must not be chosen
    r = matcher.match("3/8-16 x 1 hex bolts grade 9", None, "BX")
    assert r.ridgeline_part_number is None


def test_cross_reference_contradicting_description_is_flagged(matcher):
    r = matcher.match("6205 ball bearing sealed", "APX-100", "EA")  # APX-100 is a 6204
    assert "cross_reference_spec_conflict" in r.flags
    assert r.confidence == config.CONF_SPEC_CONFLICT


def test_ambiguous_description_returns_none(matcher):
    r = matcher.match("grease cartridges", None, "CS")  # food-grade or lithium?
    assert r.ridgeline_part_number is None
    assert "ambiguous_match" in r.flags


def test_unknown_product_returns_none(matcher):
    r = matcher.match("forklift tires 18x7-8", None, None)
    assert r.ridgeline_part_number is None
    assert "no_catalog_match" in r.flags


def test_unknown_competitor_part_is_flagged(matcher):
    r = matcher.match("", "NF-778812", None)
    assert r.ridgeline_part_number is None
    assert "unknown_competitor_part" in r.flags


def test_low_confidence_match_is_reviewed(matcher):
    # glove type not stated -> inferred from unit, confidence reduced
    raw = RawLine(as_written="nitrile gloves M, 4 boxes", description="nitrile gloves M", quantity=4, unit="BX")
    match = matcher.match(raw.description, None, raw.unit)
    item = pipeline.build_line(1, raw, match, threshold=0.95)
    assert match.ridgeline_part_number == "RL900051"
    assert item.confidence < 0.95
    assert item.needs_review is True
    assert "low_confidence" in item.flags


# --------------------------------------------------------------------------
# Quantity and unit extraction
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text, qty, unit", [
    ("20 ea 6204-2RS bearings", 20, "EA"),
    ("RL900001 x 3", 3, None),
    ("1/2-13 x 2\" grade 8 hex bolts, 2 boxes", 2, "BX"),
    ("6205 bearings sealed qty 24", 24, None),
    ("food grade grease - 3 cases", 3, "CS"),
    ("forklift tires 18x7-8 x4", 4, None),
])
def test_quantity_before_and_after(text, qty, unit):
    q, u, _, _ = parse_quantity(text)
    assert (q, u) == (qty, unit)


def test_ambiguous_quantity_kept_null_and_flagged():
    q, u, _, flags = parse_quantity("nitrile gloves L - a few boxes")
    assert q is None and u == "BX"
    assert "quantity_unspecified" in flags


def test_missing_quantity_flagged():
    q, _, _, flags = parse_quantity("o-rings 214 buna")
    assert q is None and "missing_quantity" in flags


def test_unit_ambiguity_from_remark():
    line = build_free_text_line("bolts 3/8 x 1 gr5 - 300 (we usually get boxes)")
    assert line.quantity == 300 and "unit_ambiguous" in line.flags


# --------------------------------------------------------------------------
# Customers
# --------------------------------------------------------------------------

def test_customer_by_name_and_domain():
    assert identify_customer("Purchasing, Acme Widget Works", CUSTOMERS) == ("C1", "Acme Widget Works")
    assert identify_customer("From: Jo <jo@blueriverfoods.example>", CUSTOMERS)[0] == "C2"


def test_unknown_customer_is_null():
    assert identify_customer("From: someone@unknown-co.example", CUSTOMERS) == (None, None)


# --------------------------------------------------------------------------
# Email chains and spreadsheets
# --------------------------------------------------------------------------

CHAIN = """From: Ann <ann@blueriverfoods.example>
Subject: FW: quote

Please quote per Bob's changes.

---------- Forwarded message ----------
From: Bob <bob@blueriverfoods.example>

Ann - make the motor 5HP not 3. And bump the gaskets to 40.

---------- Original message ----------
From: Ann <ann@blueriverfoods.example>

- 3 HP TEFC motor - qty 2
- 2" flange gaskets 150# - qty 20
> - 2" flange gaskets 150# - qty 20
"""


def test_forwarded_chain_revisions_and_duplicates(tmp_path):
    path = tmp_path / "rfq_77_chain.txt"
    path.write_text(CHAIN, encoding="utf-8")
    result = extract(path, CUSTOMERS)
    assert result.customer_id == "C2"
    assert len(result.lines) == 2  # quoted duplicate removed
    motor, gasket = result.lines
    assert "5 HP" in motor.description and motor.as_written.startswith("3 HP")  # original text kept
    assert gasket.quantity == 40
    assert all("revised_in_thread" in l.flags for l in result.lines)


def test_spreadsheet_reference_row_and_instruction_row():
    header = ["Item #", "Desc.", "Qty", "UOM", "Notes"]
    rows = [
        ["NF-1", "1\" brass ball valve FP", 10, "EA", None],
        [None, "same as above but 1/2\"", 5, "EA", None],
        [None, None, None, None, None],
        [None, "Deliver to Plant 2. Dock closes 2pm.", None, None, None],
    ]
    lines, non_items = _rows_to_lines(rows, _map_header(header))
    assert len(lines) == 2
    assert lines[1].part_number is None  # part number of the referenced row not reused
    assert lines[1].description.startswith("1/2\"")
    assert "references_previous_row" in lines[1].flags
    assert non_items == ["Deliver to Plant 2. Dock closes 2pm."]


# --------------------------------------------------------------------------
# Schema validation and serialisation
# --------------------------------------------------------------------------

def test_schema_accepts_valid_output():
    out = validate_output({"rfq_id": "rfq_x", "customer_id": None, "lines": [line_dict()]})
    assert out.to_output()["lines"][0]["quantity"] == 10
    assert isinstance(out.to_output()["lines"][0]["quantity"], int)


@pytest.mark.parametrize("field, value", [
    ("confidence", 1.2), ("confidence", -0.1), ("match_method", "guess"),
    ("line", 2), ("quantity", 0), ("as_written", " "), ("flags", "stub"),
])
def test_schema_rejects_invalid_values(field, value):
    with pytest.raises(ValidationError):
        validate_output({"rfq_id": "rfq_x", "customer_id": None, "lines": [line_dict(**{field: value})]})


def test_schema_rejects_unmatched_line_without_review():
    bad = line_dict(ridgeline_part_number=None, match_method=None, confidence=None, needs_review=False)
    with pytest.raises(ValidationError):
        LineItem.model_validate(bad)


def test_schema_rejects_extra_fields():
    with pytest.raises(ValidationError):
        validate_output({"rfq_id": "rfq_x", "customer_id": None, "lines": [line_dict(expected_part_number="RL1")]})


# --------------------------------------------------------------------------
# Handwritten stub
# --------------------------------------------------------------------------

def test_handwritten_stub_is_single_reviewed_line(tmp_path, matcher):
    img = tmp_path / f"{config.STUB_ALLOWED_RFQ}.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    output = pipeline.build_output(extract(img, CUSTOMERS), matcher, 0.8)
    data = output.to_output()
    assert len(data["lines"]) == 1
    stub = data["lines"][0]
    assert stub["flags"] == [config.STUB_FLAG]
    assert stub["needs_review"] is True and stub["note"].strip()
    assert stub["ridgeline_part_number"] is None


def test_other_images_are_not_stubbed(tmp_path):
    img = tmp_path / "rfq_01_email.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    with pytest.raises(ValueError):
        extract(img, CUSTOMERS)


def test_schema_rejects_stub_on_other_rfq():
    stub = line_dict(ridgeline_part_number=None, match_method=None, confidence=None,
                     needs_review=True, flags=["stub"], note="photo")
    with pytest.raises(ValidationError):
        RFQOutput.model_validate({"rfq_id": "rfq_01_email", "customer_id": None, "lines": [stub]})


# --------------------------------------------------------------------------
# Isolation, threshold consistency
# --------------------------------------------------------------------------

def test_pipeline_code_never_references_answer_key():
    for path in [*(ROOT / "src").glob("*.py"), ROOT / "main.py"]:
        text = path.read_text(encoding="utf-8")
        # code access means the path constant or a quoted path literal; prose in docstrings is fine
        assert not re.search(r"ANSWER_KEY_DIR|[\"']answer_key", text), path.name


def test_threshold_env_override(monkeypatch):
    monkeypatch.setenv("RIDGELINE_CONFIDENCE_THRESHOLD", "0.9")
    assert config.get_confidence_threshold() == 0.9
    monkeypatch.setenv("RIDGELINE_CONFIDENCE_THRESHOLD", "1.5")
    with pytest.raises(ValueError):
        config.get_confidence_threshold()


# --------------------------------------------------------------------------
# Regression tests for defects found in code review
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected_spec_word", [
    ("food-grade grease cartridges", "FOOD-GRADE"),
    ("cut-resistant gloves size M", "CUT-RESISTANT"),
    ("lead-free brass ball valve 3/4", "LEAD-FREE"),
])
def test_regression_hyphenated_words_are_not_competitor_parts(matcher, text, expected_spec_word):
    r = matcher.match(text, None, None)
    assert "unknown_competitor_part" not in r.flags
    assert not any(expected_spec_word in n for n in r.notes)


def test_regression_food_grade_grease_matches(matcher):
    assert matcher.match("food-grade grease cartridges", None, "CS").ridgeline_part_number == "RL900031"


def test_regression_trailing_size_is_extracted(matcher):
    assert matcher.match("lead free brass ball valve 3/4", None, "EA").ridgeline_part_number == "RL900021"


@pytest.mark.parametrize("text", ["hex cap screw 1/2-13", "o-ring AS568-214", "hex cap screw 1/2-13 x 2"])
def test_regression_spec_numbers_are_not_quantities(text):
    q, _, desc, flags = parse_quantity(text)
    assert q is None and "missing_quantity" in flags
    assert desc == text


def test_regression_spreadsheet_product_row_without_quantity_is_kept():
    header = ["Item #", "Desc.", "Qty", "UOM", "Notes"]
    rows = [[None, "3/8 hex nuts grade 8", None, None, None],
            [None, "Please call before delivery", None, None, None]]
    lines, non_items = _rows_to_lines(rows, _map_header(header))
    assert [l.description for l in lines] == ["3/8 hex nuts grade 8"]
    assert "missing_quantity" in lines[0].flags
    assert non_items == ["Please call before delivery"]


def test_regression_failed_document_removes_stale_output(tmp_path):
    rfqs, out = tmp_path / "rfqs", tmp_path / "out"
    rfqs.mkdir()
    out.mkdir()
    (out / "rfq_09_bad.json").write_text('{"stale": true}', encoding="utf-8")
    (rfqs / "rfq_09_bad.txt").write_text("From: x@y.example\n\n", encoding="utf-8")
    reports = pipeline.run(rfqs, out, 0.8)
    assert reports[0].ok is False
    assert not (out / "rfq_09_bad.json").exists()


# --------------------------------------------------------------------------
# End to end on the real (unlabelled-safe) inputs: format only, no answers
# --------------------------------------------------------------------------

def test_end_to_end_outputs_are_valid(tmp_path):
    reports = pipeline.run(config.RFQ_DIR, tmp_path, config.get_confidence_threshold())
    assert reports and all(r.ok for r in reports), [r.error for r in reports if not r.ok]
    for r in reports:
        data = json.loads(r.output_path.read_text(encoding="utf-8"))
        validate_output(data)
        assert data["rfq_id"] == r.rfq_id
