#!/usr/bin/env python3
"""
Claim-level support of the sources cited in a saved attribution run.

Gold-source F1 shows whether the right document was named. This script asks whether that
source supports what the answer says: a judge model checks each claim of an answer against
the passages of the cited sources among those retrieved. Answers without claims or without
a citation score 0, as in the primary outcome.

top_chunk writes no answer, so it is scored on the unlabelled answer of the ablation method
(the same answer the model wrote without any labels). That analysis is exploratory.

A control tests claims from another question against each passage set, to measure how
often the judge accepts claims those passages cannot support.

Reads a run_*.json from eval_attribution_methods. Output goes to a folder ignored by git.
--dry-run makes no API call.

Usage:
    python scripts/eval_claim_support.py --run RUN.json --dry-run
    python scripts/eval_claim_support.py --run RUN.json --max-usd 4
"""

import argparse
import json
import os
import random
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT, "src"))

import api_budget  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402
import test_h3_ragas as base  # noqa: E402

CORPUS = os.path.join(ROOT, "experiments", "open_corpus", "corpus.txt")
OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "claim_support")
ANALYSED = ("document", "labels_only", "chunk", "clean_prompt", "ablation")
EXPLORATORY = "top_chunk"
QUESTIONS = 100
SEED = 20261109
WORKERS = 8
CONTROL_CLAIMS = 3
ASSUMED_CLAIMS = 6
CHARS_PER_TOKEN = 4
PROMPT_TOKENS = 60


def passages_by_id(corpus, config):
    """The deterministic split used by the evaluator, without provenance markers."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    from utils.vector_processor import attach_chunk_provenance

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=config["embeddings"]["max_chunk_size"],
        chunk_overlap=config["embeddings"]["chunk_overlap"],
        separators=["\n--- SOURCE: ", "\n[DB | ", "\n\n", "\n", " ", ""],
    )
    return attach_chunk_provenance(corpus, splitter.split_text(corpus))


def select_items(records, labelled, questions):
    """One item per sampled question and method, with the passages of its cited sources."""
    primary = {
        (r["method"], r["question"]): r for r in records
        if r["repeat"] == 0 and r["group"] == "answerable" and r["language"] == "en"
    }
    ordered = [r["question"] for r in records if r["method"] == "chunk" and r["repeat"] == 0 and r["group"] == "answerable" and r["language"] == "en"]
    sampled = [ordered[i] for i in sorted(random.Random(SEED).sample(range(len(ordered)), questions))]

    items = []
    for question in sampled:
        for method in ANALYSED + (EXPLORATORY,):
            record = primary[method, question]
            written = primary["ablation", question] if method == EXPLORATORY else record
            chosen = [
                base.strip_provenance(labelled[i])
                for i, source in zip(record["chunk_ids"], record["sources"]) if source in record["cited"]
            ]
            items.append({
                "method": method, "question": question, "gold": record["gold"], "answer": written["answer"],
                "abstains": bool(written.get("abstains")), "cited": record["cited"],
                "context": "\n\n".join(chosen),
            })
    return items


def estimate(items):
    full, _, output = api_budget.PRICES[holdout.JUDGE_MODEL]
    answers = {(i["question"], i["answer"]) for i in items if i["answer"]}
    extraction = sum(len(a) / CHARS_PER_TOKEN + PROMPT_TOKENS for _, a in answers)
    judged = [i for i in items if i["context"] and not i["abstains"]]
    verification = sum(ASSUMED_CLAIMS * (len(i["context"]) / CHARS_PER_TOKEN + PROMPT_TOKENS + 30) for i in judged)
    control = [i for i in judged if i["method"] == "chunk"]
    verification += sum(CONTROL_CLAIMS * (len(i["context"]) / CHARS_PER_TOKEN + PROMPT_TOKENS + 30) for i in control)
    output_tokens = len(answers) * 120 + (len(judged) * ASSUMED_CLAIMS + len(control) * CONTROL_CLAIMS) * 2
    dollars = ((extraction + verification) * full + output_tokens * output) / 1e6
    print(f"{len(items)} items, {len(answers)} distinct answers, about {(extraction + verification) / 1e6:.2f}M input tokens, {dollars:.2f} USD")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--corpus", default=CORPUS)
    parser.add_argument("--questions", type=int, default=QUESTIONS)
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")

    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    with open(args.corpus, encoding="utf-8") as handle:
        labelled = passages_by_id(handle.read(), config)
    with open(args.run, encoding="utf-8") as handle:
        records = json.load(handle)["records"]
    items = select_items(records, labelled, args.questions)
    estimate(items)
    if args.dry_run:
        return 0

    load_dotenv(os.path.join(ROOT, ".env"))
    client = OpenAI(base_url=config["ai"].get("base_url"), api_key=os.environ["MODEL_API_KEY"])
    api_budget.install(args.max_usd)

    def extract(key):
        claims = holdout.ask_json(client, holdout.JUDGE_MODEL, base.EXTRACT_PROMPT.format(answer=key[1]), "claims")
        return [c for c in claims if isinstance(c, str) and c.strip()]

    def supported(key):
        return holdout.claim_supported(client, key[0], key[1])

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        answers = sorted({(i["question"], i["answer"]) for i in items if i["answer"] and not i["abstains"]})
        claims = dict(zip(answers, pool.map(extract, answers)))
        for item in items:
            item["claims"] = claims.get((item["question"], item["answer"]), [])

        chunk_items = [i for i in items if i["method"] == "chunk" and i["context"] and i["claims"]]
        control = sorted({
            (claim, item["context"])
            for n, item in enumerate(chunk_items)
            for claim in chunk_items[(n + 7) % len(chunk_items)]["claims"][:CONTROL_CLAIMS]
        })
        tasks = sorted({(c, i["context"]) for i in items if i["context"] for c in i["claims"]} | set(control))
        verdicts = dict(zip(tasks, pool.map(supported, tasks)))

    for item in items:
        checks = [verdicts[claim, item["context"]] for claim in item["claims"]] if item["context"] else []
        item["verdicts"] = checks
        item["support"] = sum(checks) / len(checks) if checks else 0.0
        item["fully_supported"] = bool(checks) and item["support"] >= base.MIN_SUPPORT

    summary = {}
    for method in ANALYSED + (EXPLORATORY,):
        subset = [i for i in items if i["method"] == method]
        checks = [value for i in subset for value in i["verdicts"]]
        summary[method] = {
            "n": len(subset), "support": statistics.fmean(i["support"] for i in subset),
            "fully_supported": statistics.fmean(i["fully_supported"] for i in subset),
            "claims": len(checks), "claims_supported": statistics.fmean(checks) if checks else None,
            "no_citation": sum(not i["cited"] for i in subset), "no_claims": sum(not i["claims"] for i in subset),
        }
    accepted = sum(verdicts[key] for key in control)
    result = {
        "run": os.path.basename(args.run), "judge": holdout.JUDGE_MODEL, "summary": summary,
        "negative_control": {"foreign_claims": len(control), "accepted": accepted, "accept_rate": accepted / len(control) if control else None},
        "usage": holdout.usage, "spent_usd": api_budget.spent(), "items": items,
    }
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    os.makedirs(OUTPUT, exist_ok=True)
    path = os.path.join(OUTPUT, f"support_{stamp}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, ensure_ascii=False)

    print(f"{path}\n\n{'Method':16}{'N':>5}{'Support':>9}{'Full':>7}{'Claims':>8}{'Sup.claims':>12}{'NoCite':>8}{'NoClaims':>10}")
    for method, row in summary.items():
        share = f"{row['claims_supported']:.3f}" if row["claims_supported"] is not None else "-"
        print(f"{method:16}{row['n']:5d}{row['support']:9.3f}{row['fully_supported']:7.3f}{row['claims']:8d}{share:>12}{row['no_citation']:8d}{row['no_claims']:10d}")
    print(f"\nnegative control: {result['negative_control']}")
    print(f"spent {api_budget.spent():.2f} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
