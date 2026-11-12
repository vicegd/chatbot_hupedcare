#!/usr/bin/env python3
"""
Breakdown of answerable English answers by outcome, per condition. Makes no API call.

Gold-source F1 scores every failure as 0. This separates the outcomes into mutually
exclusive categories, so that formatting failures of structured methods are not read as
wrong attributions. Exploratory, added after the results were seen.

Usage:
    python scripts/analyze_failure_types.py RUN.json [RUN.json ...] --output OUT.json
"""

import argparse
import collections
import gzip
import json

CATEGORIES = ("gold_only", "gold_and_other", "wrong_source", "no_citation", "invalid", "parse_error")


def category(record):
    cited = set(record["cited"])
    if record["gold"] in cited:
        return "gold_only" if len(cited) == 1 else "gold_and_other"
    if record.get("parse_error"):
        return "parse_error"
    if not cited:
        return "no_citation"
    if cited & set(record["sources"]):
        return "wrong_source"
    return "invalid"  # only names that are not among the retrieved sources


def load(path):
    """Read a run, gzip-compressed or not (some released .json.gz files are plain JSON)."""
    with open(path, "rb") as handle:
        compressed = handle.read(2) == b"\x1f\x8b"
    with (gzip.open(path, "rt", encoding="utf-8") if compressed else open(path, encoding="utf-8")) as handle:
        return json.load(handle)


def breakdown(run):
    records = [
        r for r in run["records"]
        if r["repeat"] == 0 and r["group"] == "answerable" and r["language"] == "en"
    ]
    rows = {}
    for record in records:
        rows.setdefault(record["method"], collections.Counter())[category(record)] += 1
    return {method: {name: counts[name] for name in CATEGORIES} for method, counts in rows.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("runs", nargs="+")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    result = {}
    for path in args.runs:
        run = load(path)
        result[run["model"]] = breakdown(run)
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)

    for model, rows in result.items():
        print(f"\n{model}\n{'method':20}" + "".join(f"{name:>16}" for name in CATEGORIES))
        for method, counts in rows.items():
            print(f"{method:20}" + "".join(f"{counts[name]:16d}" for name in CATEGORIES))


if __name__ == "__main__":
    main()
