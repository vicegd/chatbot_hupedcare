#!/usr/bin/env python3
"""
Sample the 60 items of the human rating, as fixed by the second amendment in
experiments/open_corpus_private/PREREGISTRATION.md. Makes no API call.

Writes two files: items.json, with only what raters see, and key.json, with the stratum,
method, model and sampling fractions of each item, which raters must not see.

Usage:
    python scripts/build_rating_items.py --out experiments/open_corpus_private/rating
"""

import argparse
import glob
import json
import os
import random
import re
import sys

import yaml

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT, "src"))

import eval_claim_support as support  # noqa: E402
import test_h3_ragas as base  # noqa: E402

SEED = 20261109
RUNS = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
SUPPORT_FILES = os.path.join(ROOT, "experiments", "synthetic_corpus", "claim_support", "support_*.json")
ANALYSED = support.ANALYSED
RANDOM_PER_METHOD = 7
DOUBTED_PER_METHOD = 3
NEAR_TOPIC = 5
CONTROLS = 5
BLOCK = 30
MIN_WORDS, MAX_WORDS = 8, 60
NOT_A_CLAIM = re.compile(
    r"don.t have|do not have|not provide|not mention|not specif|not state|the context|the provided|retrieved|passage|source",
    re.I,
)
CITATION = re.compile(r"\(\s*sources?:[^)]*\)|\[\d+(?:\s*,\s*\d+)*\]", re.I)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def sentences(answer):
    """Sentences of an answer that state something, without citations or formatting."""
    found = []
    for line in CITATION.sub("", answer).replace("**", "").splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line).strip()
        for part in SENTENCE_END.split(line):
            part = " ".join(part.split()).replace(" .", ".").strip()
            if part.endswith(".") and MIN_WORDS <= len(part.split()) <= MAX_WORDS and not NOT_A_CLAIM.search(part):
                found.append(part)
    return found


def words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3}


def overlap(sentence, passage):
    wanted = words(sentence)
    return len(wanted & words(passage)) / len(wanted) if wanted else 0.0


def best(sentence, passages):
    return max(passages, key=lambda p: overlap(sentence, p))


def load(labelled):
    """For each model, the primary English answers with their cited and uncited passages."""
    answers = []
    doubted = []
    for path in sorted(glob.glob(SUPPORT_FILES)):
        with open(path, encoding="utf-8") as handle:
            judged = json.load(handle)
        with open(os.path.join(RUNS, judged["run"]), encoding="utf-8") as handle:
            run = json.load(handle)
        model = run["model"]
        records = {}
        for r in run["records"]:
            if r["repeat"] == 0 and r["group"] == "answerable" and r["language"] == "en" and r["method"] in ANALYSED:
                cited = [base.strip_provenance(labelled[i]) for i, s in zip(r["chunk_ids"], r["sources"]) if s in r["cited"]]
                other = [base.strip_provenance(labelled[i]) for i, s in zip(r["chunk_ids"], r["sources"]) if s not in r["cited"]]
                if cited and r["answer"] and not r.get("abstains"):
                    row = {"model": model, "method": r["method"], "question": r["question"], "gold": r["gold"], "cited": cited, "other": other, "sentences": sentences(r["answer"])}
                    records[r["method"], r["question"]] = row
                    answers.append(row)
        for item in judged["items"]:
            key = item["method"], item["question"]
            if item["method"] in ANALYSED and item.get("verdicts") and not all(item["verdicts"]) and key in records and records[key]["sentences"]:
                claim = item["claims"][item["verdicts"].index(False)]
                row = records[key]
                doubted.append({**row, "sentence": max(row["sentences"], key=lambda s: overlap(s, claim))})
    return answers, doubted


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    with open(support.CORPUS, encoding="utf-8") as handle:
        labelled = support.passages_by_id(handle.read(), config)
    answers, doubted = load(labelled)
    models = sorted({a["model"] for a in answers})
    rng = random.Random(SEED)

    flagged = {(d["model"], d["method"], d["question"], d["sentence"]) for d in doubted}
    pool = [
        {**a, "sentence": s} for a in answers for s in a["sentences"]
        if (a["model"], a["method"], a["question"], s) not in flagged
    ]
    rng.shuffle(pool)
    rng.shuffle(doubted)
    sizes = {
        "random": {m: sum(p["method"] == m for p in pool) for m in ANALYSED},
        "doubted": {m: sum(d["method"] == m for d in doubted) for m in ANALYSED},
    }

    used = set()
    items = []

    def take(candidates, model, method):
        for row in candidates:
            if row["model"] == model and row["method"] == method and row["question"] not in used:
                used.add(row["question"])
                return row
        raise RuntimeError(f"No candidate left for {model} {method}")

    def add(row, stratum, passage):
        items.append({"stratum": stratum, "model": row["model"], "method": row["method"], "question": row["question"], "gold": row["gold"], "sentence": row["sentence"], "passage": passage})

    for k, method in enumerate(ANALYSED):
        for j in range(DOUBTED_PER_METHOD):
            row = take(doubted, models[(k + j) % len(models)], method)
            add(row, "doubted", best(row["sentence"], row["cited"]))
        for j in range(RANDOM_PER_METHOD):
            row = take(pool, models[(k + j) % len(models)], method)
            add(row, "random", best(row["sentence"], row["cited"]))

    with_other = [p for p in pool if p["method"] == "chunk" and p["other"]]
    for j in range(NEAR_TOPIC):
        row = take(with_other, models[j % len(models)], "chunk")
        add(row, "near_topic", best(row["sentence"], row["other"]))
    for j in range(CONTROLS):
        row = take(pool, models[j % len(models)], "chunk")
        unrelated = next(a for a in rng.sample(answers, len(answers)) if a["gold"] != row["gold"] and a["question"] != row["question"])
        add(row, "control", rng.choice(unrelated["cited"]))

    rng.shuffle(items)
    for n, item in enumerate(items, 1):
        item["id"] = n
        item["block"] = 1 if n <= BLOCK else 2

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "items.json"), "w", encoding="utf-8") as handle:
        json.dump([{k: i[k] for k in ("id", "block", "sentence", "passage")} for i in items], handle, indent=1, ensure_ascii=False)
    with open(os.path.join(args.out, "key.json"), "w", encoding="utf-8") as handle:
        json.dump({"seed": SEED, "pool_sizes": sizes, "items": items}, handle, indent=1, ensure_ascii=False)
    print(len(items), "items; pools", sizes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
