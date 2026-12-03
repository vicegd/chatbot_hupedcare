#!/usr/bin/env python3
"""
Both automated judges on the 60 items of the human rating (second amendment in
experiments/open_corpus_private/PREREGISTRATION.md).

Each judge answers the verification prompt for the sentence and passage that raters saw.
The first judge goes through eval_holdout_provenance.claim_supported, the second through
eval_second_judge.judge, so prompts, settings and provider pinning are those of the study.
Verdicts are saved to the rating folder, which git ignores. --dry-run makes no API call.

Usage:
    python scripts/eval_rating_judges.py --dry-run
    python scripts/eval_rating_judges.py --max-usd 0.10
"""

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import api_budget  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402
import eval_second_judge as second  # noqa: E402
import test_h3_ragas as base  # noqa: E402

RATING = os.path.join(ROOT, "experiments", "open_corpus_private", "rating")
CHARS_PER_TOKEN = 4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")

    with open(os.path.join(RATING, "items.json"), encoding="utf-8") as handle:
        items = json.load(handle)
    tokens = sum(len(base.VERIFY_PROMPT.format(context=i["passage"], claim=i["sentence"])) / CHARS_PER_TOKEN for i in items)
    for model in (holdout.JUDGE_MODEL, second.MODEL):
        full, _, output = api_budget.PRICES[model]
        print(f"{model}: {len(items)} verdicts, about {tokens:.0f} input tokens, {(tokens * full + len(items) * 3 * output) / 1e6:.4f} USD")
    if args.dry_run:
        return 0

    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(os.path.join(ROOT, ".env"))
    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    openai_client = OpenAI(base_url=config["ai"].get("base_url"), api_key=os.environ["MODEL_API_KEY"])
    router = OpenAI(base_url=second.OPENROUTER_URL, api_key=os.environ["OPENROUTER_API_KEY"], timeout=120)
    api_budget.install(args.max_usd)

    def first_verdict(item):
        return holdout.claim_supported(openai_client, item["sentence"], item["passage"])

    def second_verdict(item):
        return second.judge(router, second.MODEL, ("verify", item["sentence"], item["passage"]), args.max_usd)

    with ThreadPoolExecutor(max_workers=8) as pool:
        first = list(pool.map(first_verdict, items))
        later = list(pool.map(second_verdict, items))

    result = {
        "judges": [holdout.JUDGE_MODEL, second.MODEL],
        "verdicts": {str(i["id"]): {holdout.JUDGE_MODEL: a, second.MODEL: b} for i, a, b in zip(items, first, later)},
        "usage": holdout.usage, "spent_usd": api_budget.spent(),
    }
    path = os.path.join(RATING, "judges.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, ensure_ascii=False)
    print(f"{path}\nfirst judge yes {sum(first)}/60, second judge yes {sum(1 for v in later if v)}/60, unparsed {sum(v is None for v in later)}")
    print(f"spent {api_budget.spent():.4f} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
