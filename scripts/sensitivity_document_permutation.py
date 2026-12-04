#!/usr/bin/env python3
"""
Sensitivity analysis: the primary comparisons and the query-translation comparisons with a
sign-flip permutation test at the level of gold documents instead of questions. Each permutation
flips the sign of all question differences of a document together, so questions from one
document are not treated as independent. Holm is applied as in analyze_attribution.
Makes no API call.

Usage:
    python scripts/sensitivity_document_permutation.py
"""

import json
import os
import sys

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import analyze_attribution as main_analysis  # noqa: E402

RUNS = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
CLAIMS = os.path.join(ROOT, "experiments", "synthetic_corpus", "claim_support")
OUTPUT = os.path.join(ROOT, "experiments", "open_corpus_private", "results", "sensitivity_document_permutation.json")
MODELS = {
    "gpt-4o-mini": ("run_20261109T113501Z.json", "run_20261109T120655Z.json", "run_20261109T135954Z.json", "support_20261109T125046Z.json"),
    "haiku": ("run_20261109T145055Z_anthropic-claude-haiku-5-5.json", "run_20261109T153356Z_anthropic-claude-haiku-5-5.json",
              "run_20261109T154259Z_anthropic-claude-haiku-5-5.json", "support_20261109T175412Z.json"),
    "gemma": ("run_20261109T170742Z_google-gemma-4-31b-it.json", "run_20261109T164118Z_google-gemma-4-31b-it.json",
              "run_20261109T165208Z_google-gemma-4-31b-it.json", "support_20261109T180725Z.json"),
}


def document_permutation_p(diffs, documents):
    diffs = np.asarray(diffs, dtype=float)
    if not np.any(diffs):
        return 1.0
    names = sorted(set(documents))
    position = {name: n for n, name in enumerate(names)}
    sums = np.bincount([position[d] for d in documents], weights=diffs, minlength=len(names))
    rng = np.random.default_rng(main_analysis.SEED)
    signs = rng.choice((-1.0, 1.0), size=(main_analysis.SAMPLES, len(names)))
    observed = abs(sums.sum())
    return float((1 + np.sum(np.abs(signs @ sums) >= observed - 1e-12)) / (main_analysis.SAMPLES + 1))


def with_holm(rows):
    for name, adjusted in zip(rows, main_analysis.holm([r["p_question"] for r in rows.values()])):
        rows[name]["holm_question"] = adjusted
    for name, adjusted in zip(rows, main_analysis.holm([r["p_document"] for r in rows.values()])):
        rows[name]["holm_document"] = adjusted
    return rows


def main():
    result = {}
    for model, (english_run, language_run, mitigation_run, claims) in MODELS.items():
        english = main_analysis.primary_records(os.path.join(RUNS, english_run))
        questions = sorted(main_analysis.table(english, "chunk"))
        gold = {r["question"]: r["gold"] for r in english}
        documents = [gold[q] for q in questions]
        primary = {}
        for first, second in main_analysis.PRIMARY:
            a, b = main_analysis.table(english, first), main_analysis.table(english, second)
            diffs = np.array([main_analysis.f1(a[q]) - main_analysis.f1(b[q]) for q in questions])
            primary[f"{first} vs {second}"] = {
                "mean_diff": float(diffs.mean()),
                "p_question": main_analysis.permutation_p(diffs),
                "p_document": document_permutation_p(diffs, documents),
            }
        baseline = main_analysis.primary_records(os.path.join(RUNS, language_run))
        mitigated = main_analysis.primary_records(os.path.join(RUNS, mitigation_run))
        translation = {}
        for language in main_analysis.LANGUAGES:
            before = main_analysis.table([r for r in baseline if r["language"] == language], "chunk")
            after = main_analysis.table([r for r in mitigated if r["language"] == language], "chunk")
            keys = sorted(after)
            diffs = np.array([main_analysis.f1(after[k]) - main_analysis.f1(before[k]) for k in keys])
            translation[language] = {
                "mean_diff": float(diffs.mean()),
                "p_question": main_analysis.permutation_p(diffs),
                "p_document": document_permutation_p(diffs, [after[k]["gold"] for k in keys]),
            }
        with open(os.path.join(CLAIMS, claims), encoding="utf-8") as handle:
            items = json.load(handle)["items"]
        by_method = {}
        for item in items:
            by_method.setdefault(item["method"], {})[item["question"]] = item
        claim_questions = sorted(by_method["chunk"])
        claim_documents = [by_method["chunk"][q]["gold"] for q in claim_questions]
        claim = {}
        for method in main_analysis.CLAIM_METHODS:
            diffs = np.array([float(by_method["chunk"][q]["fully_supported"]) - float(by_method[method][q]["fully_supported"]) for q in claim_questions])
            claim[f"fully_supported: chunk vs {method}"] = {
                "mean_diff": float(diffs.mean()),
                "p_question": main_analysis.permutation_p(diffs),
                "p_document": document_permutation_p(diffs, claim_documents),
            }
        result[model] = {"primary": with_holm(primary), "query_translation": with_holm(translation), "claim_support_unadjusted": claim}

    with open(OUTPUT, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)
    print(OUTPUT)
    for model, parts in result.items():
        for part in ("primary", "query_translation"):
            for name, row in parts[part].items():
                q, d = row["holm_question"] < 0.05, row["holm_document"] < 0.05
                flag = "" if q == d else "  <-- CHANGES"
                print(f"{model:12}{part:18}{name:32}{row['mean_diff']:+.3f}  Holm q {row['holm_question']:.4f}  Holm doc {row['holm_document']:.4f}{flag}")
        for name, row in parts["claim_support_unadjusted"].items():
            q, d = row["p_question"] < 0.05, row["p_document"] < 0.05
            flag = "" if q == d else "  <-- CHANGES"
            print(f"{model:12}{'claims':18}{name:32}{row['mean_diff']:+.3f}  p q {row['p_question']:.4f}  p doc {row['p_document']:.4f}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
