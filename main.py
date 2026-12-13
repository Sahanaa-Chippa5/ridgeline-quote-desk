"""Ridgeline Quote Desk: turn incoming RFQs into reviewed draft line items.

Usage:
    python main.py                      # all RFQs in rfqs/, threshold 0.80
    python main.py --threshold 0.85
    python main.py --only rfq_01_email rfq_03_tricounty
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src import config
from src.pipeline import format_report, run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threshold", type=float, default=None,
                        help=f"review threshold 0-1 (default {config.DEFAULT_CONFIDENCE_THRESHOLD}, "
                             "or RIDGELINE_CONFIDENCE_THRESHOLD)")
    parser.add_argument("--rfq-dir", type=Path, default=config.RFQ_DIR)
    parser.add_argument("--out-dir", type=Path, default=config.OUTPUT_DIR)
    parser.add_argument("--only", nargs="*", help="RFQ ids (file stems) to process")
    args = parser.parse_args(argv)

    threshold = config.get_confidence_threshold() if args.threshold is None else args.threshold
    if not 0.0 <= threshold <= 1.0:
        parser.error("--threshold must be between 0 and 1")

    reports = run(args.rfq_dir, args.out_dir, threshold, args.only)
    print(format_report(reports, threshold))
    failed = [r for r in reports if not r.ok]
    if not reports:
        print("No RFQ files found.", file=sys.stderr)
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
