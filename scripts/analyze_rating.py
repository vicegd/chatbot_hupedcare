#!/usr/bin/env python3
"""
Analysis of the human rating, as fixed by the amendments in
experiments/open_corpus_private/PREREGISTRATION.md. Makes no API call.

Answers are reduced to supported (yes) or not supported (partially or no). An item is agreed
only when all raters give the same verdict; a missing answer leaves it not agreed. Agreement
between raters is Fleiss' kappa, with a 95% bootstrap interval resampling items. Each judge's
sensitivity and specificity are computed on the agreed non-control items: weighted by the
inverse of each stratum's sampling fraction (random and doubted strata, which have a sampling
frame), and unweighted on the random stratum. Near-topic pairs have no sampling frame and are
counted separately.

Usage:
    python scripts/analyze_rating.py
"""

import collections
import json
import math
import os

import numpy as np

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
RATING = os.path.join(ROOT, "experiments", "open_corpus_private", "rating")
SEED = 20261109
SAMPLES = 10_000
# Items whose form has two boxes marked that reduce to the same binary verdict.
SAME_CLASS = {"form_rater2.docx": {"57": "no"}}


def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(centre - half, 3), round(centre + half, 3)]


def fleiss(rows):
    """Fleiss' kappa for binary ratings; rows are lists of booleans, one per rater."""
    rows = np.asarray(rows, dtype=float)
    n = rows.shape[1]
    positive = rows.sum(axis=1)
    agreement = ((positive * (positive - 1) + (n - positive) * (n - positive - 1)) / (n * (n - 1))).mean()
    p = positive.sum() / rows.size
    expected = p * p + (1 - p) * (1 - p)
    return float((agreement - expected) / (1 - expected)) if expected < 1 else None


def cohen(a, b):
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    observed = np.mean(a == b)
    expected = a.mean() * b.mean() + (1 - a.mean()) * (1 - b.mean())
    return float((observed - expected) / (1 - expected)) if expected < 1 else None


def accuracy(pairs, weights=None):
    """Sensitivity and specificity of a judge against the human label."""
    weights = weights or [1.0] * len(pairs)
    out = {}
    for name, label in (("sensitivity", True), ("specificity", False)):
        chosen = [(judge, w) for (human, judge), w in zip(pairs, weights) if human == label]
        hits = sum(w for judge, w in chosen if judge == label)
        total = sum(w for _, w in chosen)
        out[name] = {"n": len(chosen), "correct": sum(1 for judge, _ in chosen if judge == label),
                     "value": round(hits / total, 3) if total else None}
        if weights == [1.0] * len(pairs):
            out[name]["wilson95"] = wilson(out[name]["correct"], len(chosen))
    return out


def main():
    with open(os.path.join(RATING, "key.json"), encoding="utf-8") as handle:
        key = json.load(handle)
    with open(os.path.join(RATING, "answers_all.json"), encoding="utf-8") as handle:
        forms = json.load(handle)
    with open(os.path.join(RATING, "judges.json"), encoding="utf-8") as handle:
        judges = json.load(handle)
    items = {str(i["id"]): i for i in key["items"]}
    raters = sorted(forms)
    answers = {r: {**forms[r]["answers"], **SAME_CLASS.get(r, {})} for r in raters}
    binary = {r: {i: a == "yes" for i, a in answers[r].items()} for r in raters}

    per_rater = {
        r: {s: collections.Counter(answers[r].get(i, "missing") for i, it in items.items() if it["stratum"] == s)
            for s in ("random", "doubted", "near_topic", "control")}
        for r in raters
    }
    complete = [i for i in items if all(i in binary[r] for r in raters)]
    rows = [[binary[r][i] for r in raters] for i in complete]
    rng = np.random.default_rng(SEED)
    draws = [fleiss([rows[j] for j in rng.integers(0, len(rows), len(rows))]) for _ in range(SAMPLES)]
    draws = [d for d in draws if d is not None]
    pairwise = {f"{a} vs {b}": round(cohen([binary[a][i] for i in complete], [binary[b][i] for i in complete]), 3)
                for n, a in enumerate(raters) for b in raters[n + 1:]}
    agreed = {i: rows[n][0] for n, i in enumerate(complete) if len(set(rows[n])) == 1}

    strata = collections.Counter(it["stratum"] for it in items.values())
    agreed_by_stratum = {s: {"items": strata[s], "agreed": sum(1 for i in agreed if items[i]["stratum"] == s),
                             "agreed_supported": sum(1 for i, v in agreed.items() if items[i]["stratum"] == s and v)}
                         for s in strata}

    per_method = collections.Counter((it["stratum"], it["method"]) for it in items.values())

    def weight(item):
        return key["pool_sizes"][item["stratum"]][item["method"]] / per_method[item["stratum"], item["method"]]

    result = {"raters": raters, "per_rater": per_rater, "complete_items": len(complete),
              "fleiss_kappa": round(fleiss(rows), 3),
              "fleiss_ci95": [round(float(np.percentile(draws, 2.5)), 3), round(float(np.percentile(draws, 97.5)), 3)],
              "all_agree_share": round(len(agreed) / len(complete), 3),
              "share_supported": round(float(np.mean(rows)), 3), "pairwise_cohen": pairwise,
              "agreed_by_stratum": agreed_by_stratum, "judges": {}}
    for model in judges["judges"]:
        verdict = {i: v[model] for i, v in judges["verdicts"].items()}
        framed = [i for i in agreed if items[i]["stratum"] in ("random", "doubted")]
        random_only = [i for i in agreed if items[i]["stratum"] == "random"]
        near = [i for i in agreed if items[i]["stratum"] == "near_topic"]
        result["judges"][model] = {
            "yes_all_items": sum(1 for v in verdict.values() if v),
            "controls_accepted": sum(1 for i, it in items.items() if it["stratum"] == "control" and verdict[i]),
            "weighted_random_doubted": accuracy([(agreed[i], verdict[i]) for i in framed], [weight(items[i]) for i in framed]),
            "unweighted_random_doubted": accuracy([(agreed[i], verdict[i]) for i in framed]),
            "unweighted_random": accuracy([(agreed[i], verdict[i]) for i in random_only]),
            "near_topic_agreed": [(agreed[i], verdict[i]) for i in near],
            "by_stratum_yes": {s: sum(1 for i, it in items.items() if it["stratum"] == s and verdict[i]) for s in strata},
        }
    path = os.path.join(RATING, "analysis.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
