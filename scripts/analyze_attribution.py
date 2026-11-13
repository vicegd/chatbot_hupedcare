#!/usr/bin/env python3
"""
Preregistered analysis of the open-corpus attribution runs. Makes no API call.

Reads the English and language runs, the claim-support result and the question bank, and
writes the comparisons of experiments/open_corpus_private/PREREGISTRATION.md. Paired differences use
a sign-flip permutation test and a bootstrap that resamples gold documents, since questions
from one document are not independent.

Usage:
    python scripts/analyze_attribution.py --english RUN.json --languages RUN.json --claims SUPPORT.json
"""

import argparse
import collections
import json
import os
import sys

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import attribution_metrics as metrics  # noqa: E402
import test_h3_ragas as base  # noqa: E402

BANK = os.path.join(ROOT, "experiments", "open_corpus_private", "questions.json")
OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
SEED = 20261109
SAMPLES = 10_000
ALTERNATIVES = ("clean_prompt", "numbered", "json_claims", "quote_first", "posthoc_similarity", "posthoc_llm", "ablation")
PRIMARY = [
    ("document", "none"), ("labels_only", "document"), ("chunk", "document"), ("chunk", "labels_only"),
    ("chunk", "top_chunk"), *((method, "chunk") for method in ALTERNATIVES),
]
LANGUAGES = ("es", "pt", "tr", "pl")
CLAIM_METHODS = ("document", "labels_only", "clean_prompt", "ablation", "top_chunk")


def f1(record):
    return metrics.score(set(record["cited"]), record["gold"])["f1"]


def recall(record):
    return record["gold"] in record["cited"]


def permutation_p(diffs):
    if not np.any(diffs):
        return 1.0
    rng = np.random.default_rng(SEED)
    signs = rng.choice((-1.0, 1.0), size=(SAMPLES, len(diffs)))
    return float((1 + np.sum(np.abs((signs * diffs).mean(axis=1)) >= abs(diffs.mean()) - 1e-12)) / (SAMPLES + 1))


def document_bootstrap(diffs, documents):
    """95% interval of the mean difference, resampling gold documents."""
    names = sorted(set(documents))
    position = {name: n for n, name in enumerate(names)}
    groups = np.array([position[d] for d in documents])
    sums = np.bincount(groups, weights=diffs, minlength=len(names))
    counts = np.bincount(groups, minlength=len(names))
    picks = np.random.default_rng(SEED).integers(0, len(names), size=(SAMPLES, len(names)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def compare(first, second, documents):
    diffs = np.asarray(first, dtype=float) - np.asarray(second, dtype=float)
    return {
        "n": len(diffs), "first": float(np.mean(first)), "second": float(np.mean(second)),
        "mean_diff": float(diffs.mean()), "ci95": document_bootstrap(diffs, documents), "p": permutation_p(diffs),
    }


def holm(pvalues):
    order = np.argsort(pvalues)
    adjusted = [0.0] * len(pvalues)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[index]))
        adjusted[index] = running
    return adjusted


def primary_records(path):
    with open(path, encoding="utf-8") as handle:
        run = json.load(handle)
    return [r for r in run["records"] if r["repeat"] == 0 and r["group"] == "answerable"]


def table(records, method):
    return {r["question"]: r for r in records if r["method"] == method}


def english_analysis(records):
    questions = sorted(table(records, "chunk"))
    gold = {r["question"]: r["gold"] for r in records}
    documents = [gold[q] for q in questions]
    rows = {}
    for first, second in PRIMARY:
        a, b = table(records, first), table(records, second)
        row = compare([f1(a[q]) for q in questions], [f1(b[q]) for q in questions], documents)
        only_first = sum(recall(a[q]) and not recall(b[q]) for q in questions)
        only_second = sum(recall(b[q]) and not recall(a[q]) for q in questions)
        row.update(only_first=only_first, only_second=only_second, mcnemar_p=base.mcnemar_exact(only_first, only_second))
        rows[f"{first} vs {second}"] = row
    for name, adjusted in zip(rows, holm([row["p"] for row in rows.values()])):
        rows[name]["holm_p"] = adjusted
    return rows


def language_analysis(english, translated, bank):
    """F1 of each method in each language, paired with the same question in English."""
    english_tables = {m: table(english, m) for m in sorted({r["method"] for r in translated})}
    rows = {}
    for language in LANGUAGES:
        subset = [r for r in translated if r["language"] == language]
        to_english = {q[language]: q["question"] for q in bank["answerable"]}
        for method in sorted({r["method"] for r in subset}):
            current = table(subset, method)
            keys = sorted(current)
            documents = [current[k]["gold"] for k in keys]
            rows[f"{language} {method}"] = compare(
                [f1(current[k]) for k in keys], [f1(english_tables[method][to_english[k]]) for k in keys], documents,
            )
    return rows


def top_chunk_by_language(english, translated):
    """Exploratory: chunk against naming the first retrieved source, on identical passages."""
    rows = {}
    for language, subset in (("en", english), *((code, [r for r in translated if r["language"] == code]) for code in LANGUAGES)):
        chunk = [r for r in subset if r["method"] == "chunk"]
        rows[language] = {
            **compare(
                [f1(r) for r in chunk],
                [float(r["sources"][0] == r["gold"]) for r in chunk],
                [r["gold"] for r in chunk],
            ),
            "first_retrieved_is_gold": float(np.mean([r["sources"][0] == r["gold"] for r in chunk])),
            "gold_in_top6": float(np.mean([r["gold"] in r["sources"] for r in chunk])),
        }
    return rows


def mitigation_analysis(baseline, mitigated):
    """Query translation against the earlier language run, for chunk, on the same questions."""
    rows = {}
    for language in LANGUAGES:
        before = table([r for r in baseline if r["language"] == language], "chunk")
        after = table([r for r in mitigated if r["language"] == language], "chunk")
        keys = sorted(after)
        row = compare([f1(after[k]) for k in keys], [f1(before[k]) for k in keys], [after[k]["gold"] for k in keys])
        for label, records in (("before", before), ("after", after)):
            row[f"first_retrieved_is_gold_{label}"] = float(np.mean([records[k]["sources"][0] == records[k]["gold"] for k in keys]))
            row[f"gold_in_top6_{label}"] = float(np.mean([records[k]["gold"] in records[k]["sources"] for k in keys]))
        rows[language] = row
    for name, adjusted in zip(rows, holm([row["p"] for row in rows.values()])):
        rows[name]["holm_p"] = adjusted
    return rows


def claim_analysis(path):
    with open(path, encoding="utf-8") as handle:
        result = json.load(handle)
    by_method = collections.defaultdict(dict)
    for item in result["items"]:
        by_method[item["method"]][item["question"]] = item
    questions = sorted(by_method["chunk"])
    documents = [by_method["chunk"][q]["gold"] for q in questions]
    rows = {}
    for field in ("support", "fully_supported"):
        for method in CLAIM_METHODS:
            rows[f"{field}: chunk vs {method}"] = compare(
                [float(by_method["chunk"][q][field]) for q in questions],
                [float(by_method[method][q][field]) for q in questions], documents,
            )
    return {"comparisons": rows, "negative_control": result["negative_control"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--english", required=True)
    parser.add_argument("--languages", required=True)
    parser.add_argument("--claims", required=True)
    parser.add_argument("--bank", default=BANK)
    parser.add_argument("--mitigation", help="Run with translated retrieval queries")
    parser.add_argument("--output", default="analysis.json", help="File name in the results folder")
    args = parser.parse_args()

    english = primary_records(args.english)
    translated = primary_records(args.languages)
    with open(args.bank, encoding="utf-8") as handle:
        bank = json.load(handle)
    result = {
        "primary": english_analysis(english),
        "languages_vs_english": language_analysis(english, translated, bank),
        "exploratory_chunk_vs_first_source": top_chunk_by_language(english, translated),
        "claim_support": claim_analysis(args.claims),
    }
    if args.mitigation:
        result["query_translation"] = mitigation_analysis(translated, primary_records(args.mitigation))
    path = os.path.join(OUTPUT, args.output)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)

    print(f"{path}\n\nPrimary comparisons, English F1 (first minus second)")
    for name, row in result["primary"].items():
        print(
            f"{name:34}{row['first']:7.3f}{row['second']:7.3f}{row['mean_diff']:8.3f}  "
            f"[{row['ci95'][0]:.3f}, {row['ci95'][1]:.3f}]  p={row['p']:.4f}  Holm={row['holm_p']:.4f}  "
            f"McNemar {row['only_first']}:{row['only_second']} p={row['mcnemar_p']:.4f}"
        )
    print("\nLanguage minus English, F1")
    for name, row in result["languages_vs_english"].items():
        print(f"{name:22}{row['first']:7.3f}{row['mean_diff']:8.3f}  [{row['ci95'][0]:.3f}, {row['ci95'][1]:.3f}]  p={row['p']:.4f}")
    print("\nExploratory: chunk minus first retrieved source")
    for name, row in result["exploratory_chunk_vs_first_source"].items():
        print(f"{name:6}{row['first']:7.3f}{row['second']:7.3f}{row['mean_diff']:8.3f}  [{row['ci95'][0]:.3f}, {row['ci95'][1]:.3f}]  p={row['p']:.4f}  top6={row['gold_in_top6']:.3f}")
    if args.mitigation:
        print("\nQuery translation: chunk F1, after minus before")
        for name, row in result["query_translation"].items():
            print(
                f"{name:6}{row['first']:7.3f}{row['second']:7.3f}{row['mean_diff']:8.3f}  [{row['ci95'][0]:.3f}, {row['ci95'][1]:.3f}]  "
                f"Holm={row['holm_p']:.4f}  top1 {row['first_retrieved_is_gold_before']:.3f}->{row['first_retrieved_is_gold_after']:.3f}  "
                f"top6 {row['gold_in_top6_before']:.3f}->{row['gold_in_top6_after']:.3f}"
            )
    print("\nClaim support (secondary): chunk minus method")
    for name, row in result["claim_support"]["comparisons"].items():
        print(f"{name:38}{row['first']:7.3f}{row['second']:7.3f}{row['mean_diff']:8.3f}  [{row['ci95'][0]:.3f}, {row['ci95'][1]:.3f}]  p={row['p']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
