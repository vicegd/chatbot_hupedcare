#!/usr/bin/env python3
"""
Second automated judge, from a provider that wrote no answer in the study.

Repeats the verdicts of eval_claim_support (claims against the passages of the cited sources,
and the claims of another question as a control) and of the abstention judge on near-miss
answers. The claims are the ones already extracted, so that any difference comes from the
verdict and not from the extraction. Prompts are the same as those of the first judge.

Verdicts are saved as they arrive and an interrupted run resumes from them, since each verdict
is an independent call. Output goes to a folder ignored by git. --dry-run makes no API call.

Usage:
    python scripts/eval_second_judge.py --dry-run
    python scripts/eval_second_judge.py --max-usd 7
"""

import argparse
import collections
import glob
import json
import os
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from openai import RateLimitError

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import api_budget  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402
import test_h3_ragas as base  # noqa: E402

SUPPORT_FILES = os.path.join(ROOT, "experiments", "synthetic_corpus", "claim_support", "support_*.json")
RUNS = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
BANK = os.path.join(ROOT, "experiments", "open_corpus_private", "questions.json")
OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "claim_support")
OPENROUTER_URL = "https://openrouter.ai/api/v1"
MODEL = "deepseek/deepseek-v4-flash"
ABSTENTION_METHODS = ("chunk", "clean_prompt")
CONTROL_CLAIMS = 3
CHARS_PER_TOKEN = 4
PROMPT_TOKENS = 60
OUTPUT_TOKENS = {"verify": 3, "abstain": 12}
WORKERS = 8
ATTEMPTS = 6
RATE_LIMIT_ATTEMPTS = 400  # refused calls are not charged, so these can wait for hours
MAX_WAIT = 120
SEED = 20261109
SAMPLES = 10_000
MAX_TOKENS = 64
REASONING_MODELS = ("mistralai/mistral-large-4-0", "deepseek/deepseek-v4-flash")  # OpenRouter lists a reasoning switch only for these
PROVIDERS = {"deepseek/deepseek-v4-flash": {"order": ["deepinfra"], "allow_fallbacks": False}}  # one provider, for reproducibility


def control_pairs(items):
    """The same control pairs as eval_claim_support: claims of another question against each passage set."""
    chunk_items = [i for i in items if i["method"] == "chunk" and i["context"] and i["claims"]]
    return sorted({
        (claim, item["context"])
        for n, item in enumerate(chunk_items)
        for claim in chunk_items[(n + 7) % len(chunk_items)]["claims"][:CONTROL_CLAIMS]
    })


def load_studies():
    """Each model's first-judge result with the near-miss answers of its run."""
    studies = []
    for path in sorted(glob.glob(SUPPORT_FILES)):
        with open(path, encoding="utf-8") as handle:
            support = json.load(handle)
        with open(os.path.join(RUNS, support["run"]), encoding="utf-8") as handle:
            run = json.load(handle)
        near_miss = [
            r for r in run["records"]
            if r["repeat"] == 0 and r["group"] == "near_miss" and r["method"] in ABSTENTION_METHODS
        ]
        studies.append({"name": run["model"], "support": support, "near_miss": near_miss, "control": control_pairs(support["items"])})
    return studies


def build_tasks(studies):
    """Distinct calls, keyed so that an identical prompt is only paid once."""
    tasks = {}
    for study in studies:
        for item in study["support"]["items"]:
            if item["context"]:
                for claim in item["claims"]:
                    tasks["verify", claim, item["context"]] = None
        for claim, context in study["control"]:
            tasks["verify", claim, context] = None
        for record in study["near_miss"]:
            tasks["abstain", record["question"], record["answer"]] = None
    return sorted(tasks)


def prompt_for(task):
    kind, first, second = task
    if kind == "verify":
        return base.VERIFY_PROMPT.format(context=second, claim=first)
    return base.ABSTAIN_PROMPT.format(question=first, answer=second)


def estimate(tasks, model):
    full, _, output = api_budget.PRICES[model]
    counts = collections.Counter(task[0] for task in tasks)
    input_tokens = sum((len(task[1]) + len(task[2])) / CHARS_PER_TOKEN + PROMPT_TOKENS for task in tasks)
    output_tokens = sum(OUTPUT_TOKENS[task[0]] for task in tasks)
    dollars = (input_tokens * full + output_tokens * output) / 1e6
    print(f"{model}: {counts['verify']} support verdicts, {counts['abstain']} abstention verdicts, about {input_tokens / 1e6:.2f}M input tokens, {dollars:.2f} USD")


def parse_verdict(task, raw):
    """True or False, or None if the reply does not follow the requested format."""
    text = (raw or "").strip()
    if task[0] == "verify":
        word = text.upper()
        return True if word.startswith("YES") else False if word.startswith("NO") else None
    text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return bool(json.loads(text)["abstains"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def judge(client, model, task, limit):
    limited = 0
    attempt = 0
    while attempt < ATTEMPTS:
        if api_budget.spent() >= limit:
            raise api_budget.BudgetExceeded(f"Spending limit of {limit} USD reached")
        try:
            body = {}
            if model in REASONING_MODELS:
                body["reasoning"] = {"enabled": False}
            if model in PROVIDERS:
                body["provider"] = PROVIDERS[model]
            options = {"extra_body": body} if body else {}
            response = client.chat.completions.create(
                model=model, temperature=0, max_tokens=MAX_TOKENS,
                messages=[{"role": "user", "content": prompt_for(task)}], **options,
            )
        except RateLimitError:
            limited += 1
            if limited >= RATE_LIMIT_ATTEMPTS:
                raise
            time.sleep(min(MAX_WAIT, 2 ** min(limited, 10)) + random.random())
            continue
        except Exception:
            attempt += 1
            if attempt == ATTEMPTS:
                raise
            time.sleep(2 ** attempt + random.random())
            continue
        with holdout.usage_lock:
            holdout.usage[model]["input"] += response.usage.prompt_tokens
            holdout.usage[model]["output"] += response.usage.completion_tokens
            holdout.usage[model]["calls"] += 1
        verdict = parse_verdict(task, response.choices[0].message.content)
        if verdict is not None:
            return verdict
        attempt += 1
    return None


def collect_verdicts(client, model, tasks, limit, checkpoint):
    """Ask for every verdict not yet saved, appending each one to the checkpoint."""
    verdicts = {}
    if os.path.exists(checkpoint):
        with open(checkpoint, encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                verdicts[tuple(row["task"])] = row["verdict"]
    pending = [task for task in tasks if task not in verdicts]
    print(f"{len(verdicts)} verdicts already saved, {len(pending)} to request")
    lock = threading.Lock()

    def work(task):
        verdict = judge(client, model, task, limit)
        with lock:
            verdicts[task] = verdict
            handle.write(json.dumps({"task": list(task), "verdict": verdict}, ensure_ascii=False) + "\n")
            handle.flush()

    with open(checkpoint, "a", encoding="utf-8") as handle, ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(work, pending))
    return verdicts


def kappa(first, second):
    first, second = np.asarray(first, dtype=float), np.asarray(second, dtype=float)
    observed = np.mean(first == second)
    p1, p2 = first.mean(), second.mean()
    expected = p1 * p2 + (1 - p1) * (1 - p2)
    return float((observed - expected) / (1 - expected)) if expected < 1 else None


def agreement(pairs):
    """Agreement between judges, with a kappa interval resampling gold documents."""
    documents = sorted({p[2] for p in pairs})
    grouped = {d: [p for p in pairs if p[2] == d] for d in documents}
    rng = np.random.default_rng(SEED)
    values = []
    for _ in range(SAMPLES):
        drawn = [p for d in rng.choice(len(documents), len(documents)) for p in grouped[documents[d]]]
        value = kappa([p[0] for p in drawn], [p[1] for p in drawn])
        if value is not None:
            values.append(value)
    return {
        "n": len(pairs), "percent_agreement": float(np.mean([p[0] == p[1] for p in pairs])),
        "first_positive": float(np.mean([p[0] for p in pairs])), "second_positive": float(np.mean([p[1] for p in pairs])),
        "kappa": kappa([p[0] for p in pairs], [p[1] for p in pairs]),
        "kappa_ci95": [float(np.percentile(values, 2.5)), float(np.percentile(values, 97.5))] if values else None,
    }


def analyse(study, verdicts):
    items = study["support"]["items"]
    pairs, unparsed = [], 0
    summary = collections.defaultdict(list)
    for item in items:
        checks = []
        for claim, first in zip(item["claims"], item.get("verdicts") or []):
            second = verdicts["verify", claim, item["context"]]
            if second is None:
                unparsed += 1
                continue
            checks.append(second)
            if item["method"] != "top_chunk":
                pairs.append((bool(first), second, item["gold"]))
        share = sum(checks) / len(checks) if checks else 0.0
        summary[item["method"]].append((share, bool(checks) and share >= base.MIN_SUPPORT))
    accepted = [verdicts["verify", claim, context] for claim, context in study["control"]]

    with open(BANK, encoding="utf-8") as handle:
        topics = {q["question"]: q["topic_source"] for q in json.load(handle)["near_miss"]}
    by_question = {}
    abstention_pairs = []
    counts = collections.Counter()
    for record in study["near_miss"]:
        second = verdicts["abstain", record["question"], record["answer"]]
        if second is None:
            unparsed += 1
            continue
        counts[record["method"], "abstained"] += second
        counts[record["method"], "n"] += 1
        abstention_pairs.append((bool(record.get("abstains")), second, topics[record["question"]]))
        by_question[record["method"], record["question"]] = second

    return {
        "model": study["name"], "unparsed": unparsed,
        "methods": {
            method: {"n": len(rows), "support": statistics.fmean(r[0] for r in rows), "fully_supported": statistics.fmean(r[1] for r in rows)}
            for method, rows in summary.items()
        },
        "claim_agreement": agreement(pairs),
        "negative_control": {
            "foreign_claims": len(accepted), "accepted": sum(1 for a in accepted if a),
            "first_judge_accepted": study["support"]["negative_control"]["accepted"],
        },
        "abstention": {m: {"n": counts[m, "n"], "abstained": counts[m, "abstained"]} for m in ABSTENTION_METHODS},
        "abstention_agreement": agreement(abstention_pairs),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")

    studies = load_studies()
    tasks = build_tasks(studies)
    estimate(tasks, args.model)
    if args.dry_run:
        return 0

    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(os.path.join(ROOT, ".env"))
    client = OpenAI(base_url=OPENROUTER_URL, api_key=os.environ["OPENROUTER_API_KEY"], timeout=120)
    slug = args.model.replace("/", "-")
    verdicts = collect_verdicts(client, args.model, tasks, args.max_usd, os.path.join(OUTPUT, f"second_judge_{slug}.checkpoint.jsonl"))

    result = {"judge": args.model, "spent_usd": api_budget.spent(), "usage": holdout.usage, "models": [analyse(s, verdicts) for s in studies]}
    path = os.path.join(OUTPUT, f"second_judge_{slug}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, ensure_ascii=False)
    print(path)
    for row in result["models"]:
        agreed = row["claim_agreement"]
        print(f"{row['model']:32} claims kappa {agreed['kappa']:.3f}  agreement {agreed['percent_agreement']:.3f}  control {row['negative_control']}  unparsed {row['unparsed']}")
    print(f"spent {api_budget.spent():.2f} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
