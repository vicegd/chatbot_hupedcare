#!/usr/bin/env python3
"""
Deterministic attribution metrics that penalize over-citation.

Gold-source recall alone is maximized by citing everything that was retrieved, so
it is reported together with precision over the distinct sources an answer names.
Two trivial baselines that involve no model show what a citing method has to beat.

Reads experiments/public_release/results/records_*.json and needs no API key or
model call. Usage: python scripts/attribution_metrics.py
"""

import glob
import json
import os
import re
import statistics
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from test_h3_ragas import DB_LABELS  # noqa: E402

RESULTS = os.path.join(SCRIPT_DIR, "..", "experiments", "public_release", "results")
CONDITIONS = ("none", "document", "labels_only", "chunk")
DATABASE = "data base"
MARKER_RE = re.compile(r"--- SOURCE: (.+?) ---|(\[DB \|)")


def canonical(labels):
    """Distinct cited sources, with every database alias collapsed into one."""
    return {DATABASE if label in DB_LABELS else label for label in labels}


def retrieved_sources(contexts):
    """Sources named by the markers in the contexts, in order of first appearance."""
    ordered = {}
    for context in contexts:
        for match in MARKER_RE.finditer(context):
            ordered.setdefault(DATABASE if match.group(2) else match.group(1).strip().lower())
    return list(ordered)


def score(cited, gold):
    """Recall, precision and F1 of a set of cited sources against one gold source."""
    if gold not in cited:
        return {"recall": 0.0, "precision": 0.0, "f1": 0.0}
    precision = 1 / len(cited)
    return {"recall": 1.0, "precision": precision, "f1": 2 * precision / (precision + 1)}


def summarize(sets, golds):
    scores = [score(cited, gold) for cited, gold in zip(sets, golds)]
    return {
        "sources": statistics.fmean(len(cited) for cited in sets),
        **{key: statistics.fmean(s[key] for s in scores) for key in ("recall", "precision", "f1")},
    }


def report(records):
    english = [r for r in records if r["set"] == "answerable" and r["language"] == "en"]
    rows = {}
    for condition in CONDITIONS:
        subset = [r for r in english if r["condition"] == condition]
        rows[condition] = summarize([canonical(r["labels"]) for r in subset], [r["gold"] for r in subset])

    chunk = [r for r in english if r["condition"] == "chunk"]
    golds = [r["gold"] for r in chunk]
    retrieved = [retrieved_sources(r["contexts"]) for r in chunk]
    rows["baseline: all retrieved"] = summarize([set(sources) for sources in retrieved], golds)
    rows["baseline: top chunk"] = summarize([set(sources[:1]) for sources in retrieved], golds)
    return rows


def main():
    path = sorted(glob.glob(os.path.join(RESULTS, "records_*.json")))[-1]
    with open(path, encoding="utf-8") as handle:
        rows = report(json.load(handle))
    print(os.path.basename(path), "(86 answerable questions, English)\n")
    print(f"{'Method':26}{'Sources':>9}{'Recall':>9}{'Precision':>11}{'F1':>8}")
    for name, row in rows.items():
        print(f"{name:26}{row['sources']:9.2f}{row['recall']:9.3f}{row['precision']:11.3f}{row['f1']:8.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
