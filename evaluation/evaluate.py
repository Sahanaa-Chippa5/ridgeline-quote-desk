"""Independent evaluator: compares outputs/ with answer_key/ for the labelled RFQs.

This is the ONLY code in the repository that reads answer_key/. The pipeline
never imports this module.

Usage:
    python evaluation/evaluate.py [--thresholds 0.70 0.80 0.90] [--outputs outputs]

Line alignment
    Expected and predicted lines are paired by text similarity of `as_written`
    (RapidFuzz, max of token_set_ratio and partial_ratio, ties broken by line
    position), one-to-one, greedily from the best pair down. Pairs scoring
    below ALIGN_MIN_SCORE are not paired. Unpaired expected lines are
    "missing"; unpaired predicted lines are "extra".

Metric definitions
    extraction_accuracy
        correct labelled fields / (3 x (expected lines + extra predicted lines)).
        The 3 fields are: item identity (the expected line was found),
        quantity (numerically equal, both null counts as equal), unit
        (case-insensitive equal, both null counts as equal). A missing
        expected line scores 0/3; an extra predicted line adds 3 to the
        denominator and 0 to the numerator.
    Candidate matching (every proposed part number, threshold ignored)
        correct match       predicted == expected, both non-null
        incorrect match     predicted non-null and != expected (incl. expected null,
                            and part numbers on extra predicted lines)
        missed match        expected non-null, predicted null (incl. missing lines)
        correct abstention  expected null, predicted null
        precision = correct / (correct + incorrect)
        recall    = correct / (number of expected non-null part numbers)
    Threshold-qualified matching (auto-accepted lines at threshold T)
        A line is auto-accepted when it has a part number, confidence >= T,
        a quantity, and no flag that forces review (config.REVIEW_FLAGS other
        than "low_confidence", which is itself threshold-dependent).
        qualified precision = correct accepted / accepted
        qualified recall    = correct accepted / expected non-null
        review coverage     = lines not auto-accepted / predicted lines
        incorrect high-confidence matches = accepted lines whose part is wrong
        error catch rate    = wrong candidate lines (incorrect or missed) sent to
                              review / wrong candidate lines
    Zero denominators
        A ratio whose denominator is 0 is undefined. It is reported as null in
        additional_metrics and listed in "undefined_metrics". The four
        top-level numbers required by check_submission.py must be numbers, so
        an undefined top-level value is written as 0.0 and still listed as
        undefined.

Threshold recommendation
    Among the evaluated thresholds, pick those with the fewest incorrect
    high-confidence matches; among those, the lowest review coverage; ties go
    to the higher threshold (safer). Based on 3 labelled RFQs only.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from rapidfuzz import fuzz

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src import config  # noqa: E402  (shared constants only; no matching code)

ANSWER_KEY_DIR = ROOT / "answer_key"
DEFAULT_OUTPUT_DIR = ROOT / "outputs"
RESULTS_PATH = ROOT / "evaluation" / "results.json"
DEFAULT_THRESHOLDS = (0.70, 0.80, 0.90)
ALIGN_MIN_SCORE = 50.0
FORCING_FLAGS = config.REVIEW_FLAGS - {"low_confidence"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def ratio(num: float, den: float) -> Optional[float]:
    return None if den == 0 else round(num / den, 4)


def _norm(text: Optional[str]) -> str:
    return " ".join(str(text or "").lower().split())


def _qty_equal(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 1e-9


def _unit_equal(a, b) -> bool:
    return _norm(a).upper() == _norm(b).upper()


def _part(line: Optional[dict], key: str) -> Optional[str]:
    if not line:
        return None
    value = line.get(key)
    return str(value).strip().upper() if value else None


def align(expected: list[dict], predicted: list[dict]) -> tuple[list[tuple[int, int, float]], list[int], list[int]]:
    """Greedy one-to-one alignment on as_written similarity."""
    candidates = []
    for i, e in enumerate(expected):
        for j, p in enumerate(predicted):
            a, b = _norm(e.get("as_written")), _norm(p.get("as_written"))
            score = max(fuzz.token_set_ratio(a, b), fuzz.partial_ratio(a, b))
            candidates.append((score, -abs(i - j), i, j))
    candidates.sort(reverse=True)
    used_e, used_p, pairs = set(), set(), []
    for score, _, i, j in candidates:
        if score < ALIGN_MIN_SCORE or i in used_e or j in used_p:
            continue
        used_e.add(i)
        used_p.add(j)
        pairs.append((i, j, round(score, 1)))
    pairs.sort()
    missing = [i for i in range(len(expected)) if i not in used_e]
    extra = [j for j in range(len(predicted)) if j not in used_p]
    return pairs, missing, extra


def auto_accepted(line: dict, threshold: float) -> bool:
    conf = line.get("confidence")
    return (
        line.get("ridgeline_part_number") is not None
        and conf is not None
        and conf >= threshold
        and line.get("quantity") is not None
        and not (set(line.get("flags") or []) & FORCING_FLAGS)
    )


# --------------------------------------------------------------------------
# evaluation
# --------------------------------------------------------------------------

def evaluate_document(expected_doc: dict, predicted_doc: dict, thresholds) -> dict:
    exp_lines = expected_doc.get("lines", [])
    pred_lines = predicted_doc.get("lines", [])
    pairs, missing, extra = align(exp_lines, pred_lines)

    rows = []  # one row per expected line plus one per extra predicted line
    for i, j, score in pairs:
        rows.append({"expected": exp_lines[i], "predicted": pred_lines[j], "align_score": score})
    for i in missing:
        rows.append({"expected": exp_lines[i], "predicted": None, "align_score": None})
    for j in extra:
        rows.append({"expected": None, "predicted": pred_lines[j], "align_score": None})

    ext_correct = 0
    method_agree = method_total = 0
    cand = {"correct_match": 0, "incorrect_match": 0, "missed_match": 0, "correct_abstention": 0}
    per_t = {t: {"accepted": 0, "accepted_correct": 0, "reviewed": 0, "wrong_total": 0, "wrong_reviewed": 0}
             for t in thresholds}
    details = []

    for row in rows:
        e, p = row["expected"], row["predicted"]
        exp_part, pred_part = _part(e, "expected_part_number"), _part(p, "ridgeline_part_number")
        fields = {"identity": False, "quantity": False, "unit": False}
        if e is not None and p is not None:
            fields = {
                "identity": True,
                "quantity": _qty_equal(e.get("quantity"), p.get("quantity")),
                "unit": _unit_equal(e.get("unit"), p.get("unit")),
            }
            method_total += 1
            method_agree += int((e.get("match_method") or None) == (p.get("match_method") or None))
        ext_correct += sum(fields.values())

        if pred_part and exp_part and pred_part == exp_part:
            outcome = "correct_match"
        elif pred_part:
            outcome = "incorrect_match"
        elif exp_part:
            outcome = "missed_match"
        else:
            outcome = "correct_abstention"
        cand[outcome] += 1

        for t in thresholds:
            stats = per_t[t]
            if p is None:  # a missing line is an error nobody gets to review
                if outcome != "correct_abstention":
                    stats["wrong_total"] += 1
                continue
            accepted = auto_accepted(p, t)
            stats["accepted"] += int(accepted)
            stats["accepted_correct"] += int(accepted and outcome == "correct_match")
            stats["reviewed"] += int(not accepted)
            if outcome in ("incorrect_match", "missed_match"):
                stats["wrong_total"] += 1
                stats["wrong_reviewed"] += int(not accepted)

        details.append({
            "expected_line": e.get("line") if e else None,
            "predicted_line": p.get("line") if p else None,
            "align_score": row["align_score"],
            "fields": fields,
            "expected_part": exp_part,
            "predicted_part": pred_part,
            "confidence": p.get("confidence") if p else None,
            "outcome": outcome,
        })

    return {
        "rfq_id": expected_doc.get("rfq_id"),
        "expected_lines": len(exp_lines),
        "predicted_lines": len(pred_lines),
        "missing_lines": len(missing),
        "extra_lines": len(extra),
        "extraction_correct_fields": ext_correct,
        "extraction_total_fields": 3 * (len(exp_lines) + len(extra)),
        "customer_id_correct": (expected_doc.get("customer_id") or None) == (predicted_doc.get("customer_id") or None),
        "match_method_agree": method_agree,
        "match_method_total": method_total,
        "candidate": cand,
        "expected_with_part": sum(1 for l in exp_lines if _part(l, "expected_part_number")),
        "per_threshold": per_t,
        "details": details,
    }


def summarize(docs: list[dict], thresholds) -> dict:
    total = lambda key: sum(d[key] for d in docs)  # noqa: E731
    cand = {k: sum(d["candidate"][k] for d in docs) for k in docs[0]["candidate"]} if docs else {}
    expected_with_part = total("expected_with_part") if docs else 0
    predicted_lines = total("predicted_lines") if docs else 0

    summary = {
        "documents": len(docs),
        "expected_lines": total("expected_lines") if docs else 0,
        "predicted_lines": predicted_lines,
        "missing_lines": total("missing_lines") if docs else 0,
        "extra_lines": total("extra_lines") if docs else 0,
        "extraction_accuracy": ratio(total("extraction_correct_fields"), total("extraction_total_fields")) if docs else None,
        "customer_id_accuracy": ratio(sum(d["customer_id_correct"] for d in docs), len(docs)),
        "match_method_agreement": ratio(total("match_method_agree"), total("match_method_total")) if docs else None,
        "candidate_counts": cand,
        "expected_with_part": expected_with_part,
        "candidate_precision": ratio(cand.get("correct_match", 0), cand.get("correct_match", 0) + cand.get("incorrect_match", 0)),
        "candidate_recall": ratio(cand.get("correct_match", 0), expected_with_part),
        "thresholds": {},
    }
    for t in thresholds:
        agg = {k: sum(d["per_threshold"][t][k] for d in docs) for k in ("accepted", "accepted_correct", "reviewed", "wrong_total", "wrong_reviewed")}
        summary["thresholds"][f"{t:.2f}"] = {
            "auto_accepted": agg["accepted"],
            "auto_accepted_correct": agg["accepted_correct"],
            "incorrect_high_confidence_matches": agg["accepted"] - agg["accepted_correct"],
            "sent_to_review": agg["reviewed"],
            "qualified_precision": ratio(agg["accepted_correct"], agg["accepted"]),
            "qualified_recall": ratio(agg["accepted_correct"], expected_with_part),
            "review_coverage": ratio(agg["reviewed"], predicted_lines),
            "error_catch_rate": ratio(agg["wrong_reviewed"], agg["wrong_total"]),
        }
    return summary


def recommend(summary: dict) -> tuple[float, str]:
    rows = [(float(t), m) for t, m in summary["thresholds"].items()]
    fewest = min(m["incorrect_high_confidence_matches"] for _, m in rows)
    safe = [(t, m) for t, m in rows if m["incorrect_high_confidence_matches"] == fewest]
    lowest_review = min((m["review_coverage"] if m["review_coverage"] is not None else 1.0) for _, m in safe)
    best = [t for t, m in safe if (m["review_coverage"] if m["review_coverage"] is not None else 1.0) == lowest_review]
    choice = max(best)
    reason = (
        f"{choice:.2f}: fewest incorrect auto-accepted matches ({fewest}) among {', '.join(t for t in summary['thresholds'])}, "
        f"then lowest review coverage ({lowest_review}); ties go to the higher threshold."
    )
    return choice, reason


def collect_undefined(obj, prefix="") -> list[str]:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "details":
                continue
            out += collect_undefined(v, f"{prefix}{k}.")
    elif obj is None:
        out.append(prefix.rstrip("."))
    return out


def run(output_dir: Path, thresholds) -> dict:
    keys = sorted(ANSWER_KEY_DIR.glob("*.json"))
    if not keys:
        raise SystemExit(f"no answer key files in {ANSWER_KEY_DIR}")
    docs, problems = [], []
    for key_path in keys:
        pred_path = output_dir / key_path.name
        expected = json.loads(key_path.read_text(encoding="utf-8"))
        if pred_path.exists():
            predicted = json.loads(pred_path.read_text(encoding="utf-8"))
        else:
            problems.append(f"{pred_path.name} missing; scored as empty output")
            predicted = {"rfq_id": key_path.stem, "customer_id": None, "lines": []}
        docs.append(evaluate_document(expected, predicted, thresholds))

    summary = summarize(docs, thresholds)
    threshold, reason = recommend(summary)
    chosen = summary["thresholds"][f"{threshold:.2f}"]
    undefined = sorted(set(collect_undefined(summary)))

    top = {
        "threshold": threshold,
        "extraction_accuracy": summary["extraction_accuracy"],
        "match_precision": summary["candidate_precision"],
        "match_recall": summary["candidate_recall"],
    }
    for k, v in list(top.items()):
        if v is None:
            undefined.append(k)
            top[k] = 0.0

    return {
        **top,
        "additional_metrics": {
            "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "labelled_rfqs": [d["rfq_id"] for d in docs],
            "top_level_note": (
                "match_precision and match_recall are candidate-level (every proposed part number). "
                "Threshold-qualified (auto-accept) metrics are under thresholds."
            ),
            "selected_threshold": {"value": threshold, "reason": reason, "metrics": chosen},
            "pipeline_threshold_matches_selected": abs(config.get_confidence_threshold() - threshold) < 1e-9,
            **{k: v for k, v in summary.items() if k not in ("thresholds",)},
            "thresholds": summary["thresholds"],
            "per_document": [
                {k: v for k, v in d.items() if k != "per_threshold"} for d in docs
            ],
            "undefined_metrics": sorted(set(undefined)),
            "problems": problems,
            "definitions": "See the module docstring of evaluation/evaluate.py.",
        },
    }


def print_report(results: dict) -> None:
    am = results["additional_metrics"]
    print(f"Labelled RFQs: {', '.join(am['labelled_rfqs'])}")
    print(f"Lines: expected {am['expected_lines']}, predicted {am['predicted_lines']}, "
          f"missing {am['missing_lines']}, extra {am['extra_lines']}")
    print(f"Extraction accuracy (identity+quantity+unit): {results['extraction_accuracy']}")
    print(f"Customer id accuracy: {am['customer_id_accuracy']}   Match-method agreement: {am['match_method_agreement']}")
    c = am["candidate_counts"]
    print(f"Candidate matching: correct {c['correct_match']}, incorrect {c['incorrect_match']}, "
          f"missed {c['missed_match']}, correct abstentions {c['correct_abstention']}")
    print(f"Candidate precision {results['match_precision']}   recall {results['match_recall']}")
    print()
    header = f"{'Threshold':>9} {'Auto-acc':>9} {'Correct':>8} {'Wrong hi-conf':>14} {'Review':>7} {'Q-prec':>7} {'Q-recall':>9} {'Review cov':>11} {'Err caught':>11}"
    print(header)
    print("-" * len(header))
    fmt = lambda v: "n/a" if v is None else f"{v:.3f}"  # noqa: E731
    for t, m in am["thresholds"].items():
        print(f"{t:>9} {m['auto_accepted']:>9} {m['auto_accepted_correct']:>8} {m['incorrect_high_confidence_matches']:>14} "
              f"{m['sent_to_review']:>7} {fmt(m['qualified_precision']):>7} {fmt(m['qualified_recall']):>9} "
              f"{fmt(m['review_coverage']):>11} {fmt(m['error_catch_rate']):>11}")
    print()
    print(f"Recommended threshold: {am['selected_threshold']['reason']}")
    if not am["pipeline_threshold_matches_selected"]:
        print(f"NOTE: pipeline threshold is {config.get_confidence_threshold():.2f}, not the recommended value.")
    for d in am["per_document"]:
        wrong = [x for x in d["details"] if x["outcome"] in ("incorrect_match", "missed_match") or not all(x["fields"].values())]
        for x in wrong:
            print(f"  {d['rfq_id']} exp#{x['expected_line']} pred#{x['predicted_line']}: {x['outcome']}, fields={x['fields']}")
    if am["undefined_metrics"]:
        print(f"Undefined (zero denominator): {am['undefined_metrics']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate outputs/ against answer_key/.")
    parser.add_argument("--outputs", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--thresholds", type=float, nargs="+", default=list(DEFAULT_THRESHOLDS))
    parser.add_argument("--results", type=Path, default=RESULTS_PATH)
    args = parser.parse_args(argv)
    thresholds = tuple(round(t, 2) for t in args.thresholds)
    results = run(args.outputs, thresholds)
    args.results.parent.mkdir(parents=True, exist_ok=True)
    args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print_report(results)
    print(f"\nWrote {args.results.relative_to(ROOT) if args.results.is_relative_to(ROOT) else args.results}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
