#!/usr/bin/env python3
"""
Exploratory analysis of per-chunk attribution by retrieval rank. Makes no API call.

Splits answerable questions by where retrieval placed the gold document (first, ranks 2 to 6,
or not retrieved) and reports chunk F1 in each language and model. Naming the first retrieved
source scores 1 or 0 by construction, so the split shows what the labels add beyond retrieval.
Also compares the alternative methods run in other languages with chunk, without correction.

Usage:
    python scripts/analyze_retrieval_rank.py --model NAME EN_RUN.json LANGUAGE_RUN.json [--model ...]
"""

import argparse
import json
import os
import sys

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import analyze_attribution as analysis  # noqa: E402

STRATA = ("first", "ranks_2_6", "not_retrieved")


def stratum(record):
    if record["gold"] not in record["sources"]:
        return "not_retrieved"
    return "first" if record["sources"][0] == record["gold"] else "ranks_2_6"


def by_rank(records):
    """Share of questions and chunk F1 in each stratum."""
    chunk = [r for r in records if r["method"] == "chunk"]
    groups = {name: [r for r in chunk if stratum(r) == name] for name in STRATA}
    return {
        name: {"n": len(rows), "share": len(rows) / len(chunk), "f1": float(np.mean([analysis.f1(r) for r in rows])) if rows else None}
        for name, rows in groups.items()
    }


def alternatives(records):
    """Paired F1 difference from chunk for every other method with a model, no correction."""
    reference = analysis.table(records, "chunk")
    keys = sorted(reference)
    documents = [reference[k]["gold"] for k in keys]
    rows = {}
    for method in sorted({r["method"] for r in records} - {"chunk", "top_chunk"}):
        current = analysis.table(records, method)
        rows[method] = analysis.compare([analysis.f1(current[k]) for k in keys], [analysis.f1(reference[k]) for k in keys], documents)
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="append", nargs=3, metavar=("NAME", "ENGLISH", "LANGUAGES"), required=True)
    parser.add_argument("--output", default="analysis_retrieval_rank.json", help="File name in the results folder")
    args = parser.parse_args()

    result = {}
    for name, english_path, languages_path in args.model:
        english = analysis.primary_records(english_path)
        translated = analysis.primary_records(languages_path)
        subsets = {"en": english, **{code: [r for r in translated if r["language"] == code] for code in analysis.LANGUAGES}}
        result[name] = {
            "by_rank": {code: by_rank(records) for code, records in subsets.items()},
            "alternatives_vs_chunk": {code: alternatives(subsets[code]) for code in analysis.LANGUAGES},
        }
    path = os.path.join(analysis.OUTPUT, args.output)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)

    print(path)
    for name, row in result.items():
        for code, strata in row["by_rank"].items():
            cells = "  ".join(f"{s}: n={v['n']} f1={v['f1'] if v['f1'] is None else round(v['f1'], 3)}" for s, v in strata.items())
            print(f"{name:12}{code:4}{cells}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
