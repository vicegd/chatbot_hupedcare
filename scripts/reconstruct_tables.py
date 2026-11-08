#!/usr/bin/env python3
"""
Rebuild the held-out evaluation tables from the released per-question records.

Reads experiments/public_release/results/records_*.json and needs no API key or
model call. Usage: python scripts/reconstruct_tables.py
"""

import glob
import json
import os
import statistics
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from test_h3_ragas import mcnemar_exact  # noqa: E402

RESULTS = os.path.join(SCRIPT_DIR, "..", "experiments", "public_release", "results")
CONDITIONS = ("none", "document", "labels_only", "chunk")
COUNTS = (
    ("Citation correctness", "citation_correct"),
    ("Gold-source citation", "gold_cited"),
    ("Default database label only", "default_db"),
    ("Named source not in corpus", "unresolved"),
    ("Retrieval hit@6", "hit"),
    ("Answerable question declined", "abstains"),
)


def main():
    path = sorted(glob.glob(os.path.join(RESULTS, "records_*.json")))[-1]
    with open(path, encoding="utf-8") as handle:
        records = json.load(handle)
    english = [r for r in records if r["set"] == "answerable" and r["language"] == "en"]
    near_miss = [r for r in records if r["set"] == "near_miss"]
    rows = {c: [r for r in english if r["condition"] == c] for c in CONDITIONS}

    print(os.path.basename(path), "\n\nTable: held-out evaluation")
    print(f"{'Measure':32}" + "".join(f"{c:>18}" for c in CONDITIONS))
    for label, field in COUNTS:
        cells = "".join(
            f"{sum(bool(r[field]) for r in rows[c]) / len(rows[c]) * 100:11.1f}% ({sum(bool(r[field]) for r in rows[c]):2d})"
            for c in CONDITIONS
        )
        print(f"{label:32}{cells}")
    print(f"{'Faithfulness (mean)':32}" + "".join(
        f"{statistics.fmean(r['faithfulness'] for r in rows[c] if r['faithfulness'] is not None):18.3f}"
        for c in CONDITIONS
    ))
    print(f"{'Near-miss question declined':32}" + "".join(
        f"{sum(r['abstains'] for r in near_miss if r['condition'] == c):18d}" for c in CONDITIONS
    ))

    index = {(r["condition"], r["question"]): r for r in english}
    questions = sorted({r["question"] for r in english})
    print("\nPrimary comparisons (citation correctness, exact McNemar)")
    for first, second in (("document", "none"), ("chunk", "document"), ("labels_only", "document")):
        only_first = sum(index[first, q]["citation_correct"] and not index[second, q]["citation_correct"] for q in questions)
        only_second = sum(index[second, q]["citation_correct"] and not index[first, q]["citation_correct"] for q in questions)
        print(f"{first} vs {second}: {only_first} vs {only_second}, p={mcnemar_exact(only_first, only_second):.2e}")

    print("\nTable: per-chunk condition by query language")
    for language in ("en", "es", "pt", "fr"):
        subset = [r for r in records if r["condition"] == "chunk" and r["set"] == "answerable" and r["language"] == language]
        print(f"{language}: gold {sum(r['gold_cited'] for r in subset) / len(subset) * 100:.1f}%  "
              f"hit {sum(r['hit'] for r in subset) / len(subset) * 100:.1f}%  "
              f"declined {sum(r['abstains'] for r in subset) / len(subset) * 100:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
