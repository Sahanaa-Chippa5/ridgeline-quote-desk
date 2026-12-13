"""Product matching: identifiers first, specification-aware description matching last.

Order of evidence
  1. Exact competitor cross-reference (whole-token match, no substrings)
  2. Exact Ridgeline catalog part number (RL + 6 digits, must exist)
  3. Description matching: product family + hard specification filters
     (size, grade, thread, seal, micron, HP, ...), RapidFuzz similarity,
     unit compatibility, and the gap between the top two candidates.

Confidence values are heuristics on a 0-1 scale, not calibrated probabilities.
A match is returned only when it is reliable; otherwise ridgeline_part_number
is None and the line is flagged for review. Every returned part exists in
products.csv.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd
from rapidfuzz import fuzz

from . import config


# --------------------------------------------------------------------------
# Result type
# --------------------------------------------------------------------------

@dataclass
class MatchResult:
    ridgeline_part_number: Optional[str] = None
    match_method: Optional[str] = None
    confidence: Optional[float] = None
    flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add_flag(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags.append(flag)


# --------------------------------------------------------------------------
# Normalisation and specification extraction
# --------------------------------------------------------------------------

SYNONYMS = [
    (r"\bhyd\.?(?=\s|$)", "hydraulic"),
    (r"\bss\b", "stainless"),
    (r"\bfp\b", "full port"),
    (r"\bgr\.?\s*(\d)\b", r"grade \1"),
    (r"\bbolts?\b", "cap screw"),
    (r"\bv[\s-]?belts?\b", "v-belt"),
    (r"\bo[\s-]?rings?\b", "o-ring"),
    (r"\bbuna(?:-n)?\b", "buna-n"),
    (r"(\d)\s*#(?=\s|$)", r"\1 lb"),
    (r"\blarge\b", "size l"),
    (r"\bmedium\b", "size m"),
    (r"\bsmall\b", "size s"),
    (r"\bthk\b", "thick"),
    (r"\bgal\b", "gallon"),
]
STOPWORDS = {"the", "a", "an", "of", "and", "for", "with", "in", "to", "x", "per", "if", "available", "same", "as", "spec", "line"}


def normalize(text: str) -> str:
    """Lower-case and expand abbreviations while keeping specs like 1/2-13, 6204-2RS, -08."""
    t = text.lower()
    t = t.replace("”", '"').replace("″", '"').replace("''", '"')
    t = re.sub(r"(\d)\s+(\d/\d)", r"\1-\2", t)  # "1 1/2" -> "1-1/2"
    for pattern, repl in SYNONYMS:
        t = re.sub(pattern, repl, t)
    t = re.sub(r"[,;()]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _tokens(text: str) -> list[str]:
    out = []
    for tok in re.findall(r"[a-z0-9/#.\-\"]+", text):
        tok = tok.strip(".-\"")
        if not tok or tok in STOPWORDS:
            continue
        if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss") and tok.isalpha():
            tok = tok[:-1]
        out.append(tok)
    return out


FAMILY_RULES: list[tuple[str, re.Pattern]] = [
    ("oring", re.compile(r"o-ring")),
    ("pillow_block", re.compile(r"pillow block")),
    ("flange_bearing", re.compile(r"flange bearing")),
    ("ball_bearing", re.compile(r"\bbearing|\b6[0-9]{3}-?(?:2rs|zz)\b")),
    ("vbelt", re.compile(r"v-belt")),
    ("chain_link", re.compile(r"connecting link")),
    ("chain", re.compile(r"roller chain")),
    ("hex_screw", re.compile(r"cap screw|hex screw")),
    ("hex_nut", re.compile(r"\bnuts?\b")),
    ("washer", re.compile(r"washer")),
    ("hyd_fitting", re.compile(r"\bjic\b|hydraulic fitting")),
    ("hyd_filter", re.compile(r"return (?:filter )?element|\bmicron\b")),
    ("air_filter", re.compile(r"pleated|\bmerv\b|air filter")),
    ("motor", re.compile(r"\bmotor")),
    ("ball_valve", re.compile(r"ball valve")),
    ("check_valve", re.compile(r"check valve")),
    ("solenoid_valve", re.compile(r"solenoid")),
    ("gasket", re.compile(r"gasket")),
    ("glove_cut", re.compile(r"cut[\s-]resistant")),
    ("glove_disposable", re.compile(r"disposable")),
    ("glove", re.compile(r"\bgloves?\b")),
    ("grease", re.compile(r"\bgrease\b")),
    ("hyd_oil", re.compile(r"hydraulic oil|\baw\s?\d{2}\b")),
    ("gear_oil", re.compile(r"gear oil")),
]
# a query family that may match several catalog families
FAMILY_COMPATIBLE = {"glove": {"glove_cut", "glove_disposable"}}

SIZE_RE = r"(\d+-\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"


def detect_family(norm: str) -> Optional[str]:
    for family, pattern in FAMILY_RULES:
        if pattern.search(norm):
            return family
    return None


def extract_specs(norm: str, family: Optional[str]) -> dict[str, str]:
    """Family-specific specification values; a mismatch on any shared key rejects a candidate."""
    s: dict[str, str] = {}
    if family == "ball_bearing":
        m = re.search(r"\b(6[0-9]{3})(?:-?(2rs|rs|zz))?\b", norm)
        if m:
            s["bearing"] = m.group(1)
            if m.group(2):
                s["seal"] = "zz" if m.group(2) == "zz" else "2rs"
        if "seal" not in s:
            if re.search(r"\bsealed\b", norm):
                s["seal"] = "2rs"
            elif re.search(r"\bshield", norm):
                s["seal"] = "zz"
    elif family == "vbelt":
        m = re.search(r"\b([ab])\s?-?(\d{2})\b", norm)
        if m:
            s["belt"] = m.group(1) + m.group(2)
    elif family in ("chain", "chain_link"):
        m = re.search(r"#\s?(\d{2})", norm)
        if m:
            s["chain"] = m.group(1)
    elif family == "hex_screw":
        m = re.search(r"\b(\d+/\d+)(?:-(\d{2}))?\s*x\s*" + SIZE_RE, norm)
        if m:
            s["dia"] = m.group(1)
            if m.group(2):
                s["pitch"] = m.group(2)
            s["length"] = m.group(3)
        m = re.search(r"grade\s*(\d)", norm)
        if m:
            s["grade"] = m.group(1)
    elif family in ("hex_nut", "washer"):
        m = re.search(r"\b(\d+/\d+)\b", norm)
        if m:
            s["dia"] = m.group(1)
    elif family == "hyd_fitting":
        m = re.search(r"jic\s*-\s?0?(\d{1,2})\b", norm)
        if m:
            s["jic"] = m.group(1).zfill(2)
        if re.search(r"\btee\b", norm):
            s["shape"] = "tee"
        elif re.search(r"\b90\b|elbow", norm):
            s["shape"] = "elbow90"
        elif "straight" in norm:
            s["shape"] = "straight"
    elif family == "hyd_filter":
        m = re.search(r"(\d+)\s*micron", norm)
        if m:
            s["micron"] = m.group(1)
        if "cellulose" in norm:
            s["media"] = "cellulose"
        elif "glass" in norm:
            s["media"] = "glass"
    elif family == "air_filter":
        m = re.search(r"(\d+)\s*x\s*(\d+)\s*x\s*(\d+)", norm)
        if m:
            s["dims"] = "x".join(m.groups())
        m = re.search(r"merv\s*(\d+)", norm)
        if m:
            s["merv"] = m.group(1)
    elif family == "motor":
        m = re.search(r"(\d+(?:\.\d+)?)\s*hp\b", norm)
        if m:
            s["hp"] = m.group(1)
        m = re.search(r"(\d{3,4})\s*rpm", norm)
        if m:
            s["rpm"] = m.group(1)
    elif family in ("ball_valve", "check_valve", "gasket", "pillow_block", "flange_bearing"):
        m = re.search(SIZE_RE + r"\s*(?:\"|in\b|inch)", norm) or re.search(r"(?:^|\s)" + SIZE_RE + r"(?=\s|$)", norm)
        if m:
            s["size"] = m.group(1)
        if family == "ball_valve":
            if "brass" in norm:
                s["material"] = "brass"
            elif "stainless" in norm or "316" in norm:
                s["material"] = "stainless"
        if family == "gasket":
            m = re.search(r"(\d{3})\s*lb", norm)
            if m:
                s["class"] = m.group(1)
            m = re.search(r"(1/\d+)\s*(?:in\s*)?thick", norm)
            if m:
                s["thickness"] = m.group(1)
    elif family in ("glove", "glove_cut", "glove_disposable"):
        m = re.search(r"size\s*(xl|s|m|l)\b", norm) or re.search(r"\b(xl|s|m|l)\b", norm)
        if m:
            s["size"] = m.group(1)
    elif family == "oring":
        m = re.search(r"(?:as568-?)?\b(\d{3})\b", norm)
        if m:
            s["dash"] = m.group(1)
    elif family == "grease":
        if re.search(r"food[\s-]grade|\bh1\b", norm):
            s["food_grade"] = "yes"
        elif re.search(r"\blithium\b", norm):
            s["food_grade"] = "no"
        # silence about food grade is not evidence either way
    elif family == "hyd_oil":
        m = re.search(r"aw\s?(\d{2})", norm)
        if m:
            s["viscosity"] = m.group(1)
    return s


# --------------------------------------------------------------------------
# Catalog
# --------------------------------------------------------------------------

@dataclass
class Product:
    part_number: str
    description: str
    unit: str
    status: str
    replaced_by: Optional[str]
    norm: str
    family: Optional[str]
    specs: dict[str, str]


CAUTION_NOTES = re.compile(r"\S")  # any non-empty cross-reference note is surfaced for review


class Catalog:
    def __init__(
        self,
        products_csv: Path = config.PRODUCTS_CSV,
        cross_reference_csv: Path = config.CROSS_REFERENCE_CSV,
    ) -> None:
        pdf = pd.read_csv(products_csv, dtype=str, keep_default_na=False)
        self.products: dict[str, Product] = {}
        for row in pdf.to_dict("records"):
            norm = normalize(row["description"])
            family = detect_family(norm)
            self.products[row["part_number"].strip().upper()] = Product(
                part_number=row["part_number"].strip().upper(),
                description=row["description"],
                unit=row["unit"].strip().upper(),
                status=row["status"].strip().lower(),
                replaced_by=row["replaced_by"].strip().upper() or None,
                norm=norm,
                family=family,
                specs=extract_specs(norm, family),
            )
        # Spec keys that actually distinguish products within a family; a key with a
        # single value across the family (e.g. every gasket is 1/16 in thick) is not
        # counted against a request that leaves it out.
        values: dict[str, dict[str, set]] = {}
        for p in self.products.values():
            for k, v in p.specs.items():
                values.setdefault(p.family or "", {}).setdefault(k, set()).add(v)
        self.variable_keys: dict[str, set[str]] = {
            fam: {k for k, vals in keys.items() if len(vals) > 1} for fam, keys in values.items()
        }
        xdf = pd.read_csv(cross_reference_csv, dtype=str, keep_default_na=False)
        self.xref: dict[str, list[dict]] = {}
        for row in xdf.to_dict("records"):
            key = row["competitor_part_number"].strip().upper()
            self.xref.setdefault(key, []).append(row)

    def get(self, part: Optional[str]) -> Optional[Product]:
        return self.products.get(part.upper()) if part else None


# --------------------------------------------------------------------------
# Matcher
# --------------------------------------------------------------------------

RL_PART = re.compile(r"(?<![A-Z0-9])RL\d{6}(?![A-Z0-9])", re.IGNORECASE)
# A competitor-style identifier must contain a digit, so words like FOOD-GRADE,
# CUT-RESISTANT or LEAD-FREE are never treated as part numbers.
COMPETITOR_LIKE = re.compile(r"(?<![A-Z0-9-])(?:[A-Z]{2,4}-(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]*|MRD\d{4,})(?![A-Z0-9-])")
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*[A-Za-z0-9]")


class Matcher:
    def __init__(self, catalog: Optional[Catalog] = None, threshold: Optional[float] = None) -> None:
        self.catalog = catalog or Catalog()
        self.threshold = config.get_confidence_threshold() if threshold is None else threshold

    # ---- public ---------------------------------------------------------
    def match(self, description: str, part_number: Optional[str] = None, unit: Optional[str] = None) -> MatchResult:
        text = " ".join(x for x in (part_number, description) if x)

        # 1. competitor cross-reference, whole tokens only
        for token in self._candidate_tokens(text):
            if token in self.catalog.xref:
                return self._from_cross_reference(token, description, unit)

        # 2. exact Ridgeline part number
        rl = RL_PART.search(text)
        if rl:
            return self._from_ridgeline(rl.group(0).upper(), description, unit)

        # 3. description fallback; note any unknown competitor-style identifier
        result_flags: list[str] = []
        notes: list[str] = []
        unknown = [t for t in COMPETITOR_LIKE.findall(text.upper()) if t not in self.catalog.xref]
        if unknown:
            result_flags.append("unknown_competitor_part")
            notes.append(f"Competitor part {', '.join(unknown)} is not in cross_reference.csv.")
        desc_only = description
        for t in unknown:
            desc_only = re.sub(re.escape(t), " ", desc_only, flags=re.IGNORECASE)
        result = self._from_description(desc_only, unit)
        for f in result_flags:
            result.add_flag(f)
        result.notes = notes + result.notes
        return result

    # ---- identifier matches --------------------------------------------
    @staticmethod
    def _candidate_tokens(text: str) -> list[str]:
        return [t.upper() for t in TOKEN.findall(text)]

    def _from_cross_reference(self, token: str, description: str, unit: Optional[str]) -> MatchResult:
        rows = self.catalog.xref[token]
        targets = sorted({r["ridgeline_part_number"].strip().upper() for r in rows})
        res = MatchResult()
        if len(targets) > 1:
            res.add_flag("ambiguous_cross_reference")
            res.notes.append(f"{token} maps to several Ridgeline parts ({', '.join(targets)}); not chosen automatically.")
            # use the written description only to choose between the listed targets
            choice = self._choose_among(targets, description, unit)
            if choice is None:
                return res
            res.ridgeline_part_number, res.match_method = choice, "cross_reference"
            res.confidence = 0.6
            res.notes.append(f"Description points to {choice} among the cross-reference targets.")
            return res

        target = targets[0]
        product = self.catalog.get(target)
        if product is None:
            res.add_flag("unknown_ridgeline_part")
            res.notes.append(f"Cross-reference {token} -> {target}, but {target} is not in the catalog.")
            return res
        note_text = "; ".join(r["notes"].strip() for r in rows if r["notes"].strip())
        res.ridgeline_part_number, res.match_method = target, "cross_reference"
        res.confidence = config.CONF_CROSS_REFERENCE
        res.notes.append(f"Cross-reference {token} -> {target}.")
        if note_text:
            res.add_flag("cross_reference_note")
            res.confidence = config.CONF_CROSS_REFERENCE_NOTED
            res.notes.append(f"Cross-reference note: \"{note_text}\".")
        self._check_consistency(res, product, description)
        self._apply_replacement(res)
        return res

    def _from_ridgeline(self, part: str, description: str, unit: Optional[str]) -> MatchResult:
        res = MatchResult()
        product = self.catalog.get(part)
        if product is None:
            res.add_flag("unknown_ridgeline_part")
            res.notes.append(f"{part} is not in the Ridgeline catalog.")
            return res
        res.ridgeline_part_number, res.match_method = part, "ridgeline_part_number"
        res.confidence = config.CONF_RIDGELINE_EXACT
        self._check_consistency(res, product, RL_PART.sub(" ", description))
        self._apply_replacement(res)
        return res

    def _check_consistency(self, res: MatchResult, product: Product, description: str) -> None:
        """Flag an identifier match whose written description contradicts the catalog specs."""
        norm = normalize(description)
        family = detect_family(norm)
        if not family or not self._family_ok(family, product.family):
            return
        query = extract_specs(norm, family)
        conflicts = [k for k in query if k in product.specs and query[k] != product.specs[k]]
        if conflicts:
            res.add_flag("cross_reference_spec_conflict")
            res.confidence = min(res.confidence or 1.0, config.CONF_SPEC_CONFLICT)
            res.notes.append(
                "Written description disagrees with the matched product on "
                + ", ".join(f"{k} ({query[k]} vs {product.specs[k]})" for k in conflicts) + "."
            )

    def _apply_replacement(self, res: MatchResult) -> None:
        product = self.catalog.get(res.ridgeline_part_number)
        seen = set()
        while product and product.status == "discontinued" and product.replaced_by and product.part_number not in seen:
            seen.add(product.part_number)
            replacement = self.catalog.get(product.replaced_by)
            if replacement is None:
                res.add_flag("unknown_ridgeline_part")
                res.notes.append(f"{product.part_number} is discontinued; replacement {product.replaced_by} is not in the catalog.")
                res.ridgeline_part_number, res.match_method, res.confidence = None, None, None
                return
            res.add_flag("discontinued_replacement")
            res.notes.append(
                f"{product.part_number} is discontinued; recommending documented replacement "
                f"{replacement.part_number} ({replacement.description}). Confirm with the customer."
            )
            res.ridgeline_part_number = replacement.part_number
            res.confidence = min(res.confidence or 1.0, config.CONF_REPLACEMENT)
            product = replacement
        if product and product.status == "discontinued":
            res.add_flag("discontinued_replacement")
            res.notes.append(f"{product.part_number} is discontinued with no documented replacement.")
            res.ridgeline_part_number, res.match_method, res.confidence = None, None, None

    # ---- description match ---------------------------------------------
    @staticmethod
    def _family_ok(query_family: str, product_family: Optional[str]) -> bool:
        if product_family is None:
            return False
        return query_family == product_family or product_family in FAMILY_COMPATIBLE.get(query_family, set())

    def _score(self, norm: str, family: str, specs: dict[str, str], unit: Optional[str], product: Product):
        if not self._family_ok(family, product.family):
            return None
        for key, value in specs.items():
            if key in product.specs and product.specs[key] != value:
                return None  # hard specification conflict
        relevant = [k for k in product.specs if k in self.catalog.variable_keys.get(product.family or "", set())]
        matched = sum(1 for k in relevant if specs.get(k) == product.specs[k])
        coverage = matched / len(relevant) if relevant else 0.5
        fz = fuzz.token_set_ratio(" ".join(_tokens(norm)), " ".join(_tokens(product.norm))) / 100.0
        if unit is None:
            unit_score = 0.5
        elif unit == product.unit:
            unit_score = 1.0
        else:
            unit_score = 0.0
        score = 0.55 * coverage + 0.30 * fz + 0.15 * unit_score
        return score, coverage, fz, unit_score

    def _ranked(self, description: str, unit: Optional[str], restrict: Optional[list[str]] = None):
        norm = normalize(description)
        family = detect_family(norm)
        if family is None:
            return norm, None, {}, []
        specs = extract_specs(norm, family)
        pool = [self.catalog.products[p] for p in restrict] if restrict else self.catalog.products.values()
        ranked = []
        for product in pool:
            scored = self._score(norm, family, specs, unit, product)
            if scored is not None:
                ranked.append((scored[0], product, scored))
        ranked.sort(key=lambda r: (-r[0], r[1].part_number))
        return norm, family, specs, ranked

    def _choose_among(self, targets: list[str], description: str, unit: Optional[str]) -> Optional[str]:
        _, family, _, ranked = self._ranked(description, unit, [t for t in targets if t in self.catalog.products])
        if not ranked or family is None:
            return None
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < config.CLOSE_ALTERNATIVE_GAP:
            return None
        return ranked[0][1].part_number

    def _from_description(self, description: str, unit: Optional[str]) -> MatchResult:
        res = MatchResult()
        norm, family, specs, ranked = self._ranked(description, unit)
        if family is None:
            res.add_flag("no_catalog_match")
            res.notes.append("No catalog product family recognised in the request.")
            return res
        compatible = ranked
        ranked = [r for r in ranked if r[0] >= config.FUZZY_MIN_SCORE]
        if not ranked and len(compatible) > 1:
            alts = ", ".join(f"{r[1].part_number} ({r[1].description})" for r in compatible[:3])
            res.add_flag("ambiguous_match")
            res.notes.append(
                f"Request is too unspecific to pick one of {len(compatible)} {family} items, e.g. {alts}."
            )
            return res
        if not ranked:
            res.add_flag("no_catalog_match")
            res.notes.append(
                f"No catalog item satisfies the written specs ({', '.join(f'{k}={v}' for k, v in specs.items()) or 'none'})."
            )
            return res

        best_score, best, (_, coverage, fz, unit_score) = ranked[0]
        gap = best_score - ranked[1][0] if len(ranked) > 1 else 1.0
        if gap < config.AMBIGUITY_GAP:
            alts = ", ".join(f"{r[1].part_number} ({r[0]:.2f})" for r in ranked[:3])
            res.add_flag("ambiguous_match")
            res.notes.append(f"Several catalog items fit equally well: {alts}. Not chosen automatically.")
            return res

        confidence = min(best_score, config.MAX_DESCRIPTION_CONFIDENCE)
        if gap < config.CLOSE_ALTERNATIVE_GAP:
            confidence *= 0.9
            res.add_flag("close_alternative")
            res.notes.append(f"Runner-up {ranked[1][1].part_number} scored {ranked[1][0]:.2f} (gap {gap:.2f}).")
        if unit_score == 0.0:
            res.add_flag("unit_mismatch")
            res.notes.append(f"Requested unit {unit} differs from catalog unit {best.unit}.")
        if family != best.family:
            confidence *= 0.85
            res.notes.append(
                f"Request does not say which {family} type; {best.family} chosen from specs/unit ({unit or 'none'})."
            )
        if family == "ball_bearing" and re.search(r"\bsealed\b", norm) and not re.search(r"2rs|zz", norm):
            res.notes.append("\"sealed\" interpreted as 2RS (rubber sealed both sides).")
        missing = [k for k in best.specs if k not in specs]
        if missing:
            res.notes.append(
                "Assumed from catalog (not written): " + ", ".join(f"{k}={best.specs[k]}" for k in missing) + "."
            )
        res.ridgeline_part_number, res.match_method = best.part_number, "description"
        res.confidence = round(confidence, 3)
        res.notes.append(
            f"Description match to \"{best.description}\" (spec coverage {coverage:.2f}, fuzzy {fz:.2f})."
        )
        self._apply_replacement(res)
        return res
