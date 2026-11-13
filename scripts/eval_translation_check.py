#!/usr/bin/env python3
"""
Automatic check of the machine-translated questions, by a model that did not translate them.

Compares each English question with its Spanish, Portuguese, Turkish and Polish translation, and
then repeats the language comparison without the translations marked as different in meaning.
It is a sensitivity analysis and does not replace a review by native speakers.

Verdicts are saved as they arrive and an interrupted run resumes from them. Output goes to a
folder ignored by git. --dry-run makes no API call.

Usage:
    python scripts/eval_translation_check.py --dry-run
    python scripts/eval_translation_check.py --max-usd 3
"""

import argparse
import collections
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from openai import RateLimitError

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import analyze_attribution as analysis  # noqa: E402
import api_budget  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402

BANK = os.path.join(ROOT, "experiments", "open_corpus_private", "questions.json")
RUNS = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "translation_check")
OPENROUTER_URL = "https://openrouter.ai/api/v1"
MODEL = "anthropic/claude-haiku-5.5"
LANGUAGES = {"es": "Spanish", "pt": "Portuguese", "tr": "Turkish", "pl": "Polish"}
ANSWER_RUNS = {
    "gpt-4o-mini": ("run_20261109T113501Z.json", "run_20261109T120655Z.json"),
    "haiku": ("run_20261109T145055Z_anthropic-claude-haiku-5-5.json", "run_20261109T153356Z_anthropic-claude-haiku-5-5.json"),
    "gemma": ("run_20261109T170742Z_google-gemma-4-31b-it.json", "run_20261109T164118Z_google-gemma-4-31b-it.json"),
}
PROMPT = (
    "You are checking a machine translation of a question about pediatric pain.\n\n"
    "English question: {english}\n\n{language} translation: {translation}\n\n"
    "same_meaning: \"yes\" if it says the same; \"minor\" if there is a small change that would not alter the answer; "
    "\"no\" if it asks something different or an important term is wrong.\n"
    "natural: \"yes\" if a native speaker with health training would ask it this way; \"odd\" if understandable but it "
    "sounds translated; \"no\" if hard to understand.\n\n"
    'Return only JSON: {{"same_meaning": "yes|minor|no", "natural": "yes|odd|no"}}.'
)
MEANING = ("yes", "minor", "no")
NATURAL = ("yes", "odd", "no")
CHARS_PER_TOKEN = 3  # conservative for Turkish and Polish
OUTPUT_TOKENS = 25
MAX_TOKENS = 64
WORKERS = 6
ATTEMPTS = 6
RATE_LIMIT_ATTEMPTS = 400
MAX_WAIT = 120


def load_tasks():
    with open(BANK, encoding="utf-8") as handle:
        bank = json.load(handle)
    return [(code, q["question"], q[code]) for q in bank["answerable"] for code in LANGUAGES]


def prompt_for(task):
    code, english, translation = task
    return PROMPT.format(english=english, language=LANGUAGES[code], translation=translation)


def estimate(tasks, model):
    full, _, output = api_budget.PRICES[model]
    input_tokens = sum(len(prompt_for(t)) / CHARS_PER_TOKEN for t in tasks)
    output_tokens = len(tasks) * OUTPUT_TOKENS
    print(f"{model}: {len(tasks)} verdicts, about {input_tokens / 1e6:.2f}M input and {output_tokens / 1e6:.2f}M output tokens, {(input_tokens * full + output_tokens * output) / 1e6:.2f} USD")


def parse(raw):
    text = (raw or "").strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if data.get("same_meaning") in MEANING and data.get("natural") in NATURAL:
        return {"same_meaning": data["same_meaning"], "natural": data["natural"]}
    return None


def judge(client, model, task, limit):
    limited = attempt = 0
    while attempt < ATTEMPTS:
        if api_budget.spent() >= limit:
            raise api_budget.BudgetExceeded(f"Spending limit of {limit} USD reached")
        try:
            response = client.chat.completions.create(
                model=model, max_tokens=MAX_TOKENS, messages=[{"role": "user", "content": prompt_for(task)}],
                extra_body={"reasoning": {"enabled": False}},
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
        verdict = parse(response.choices[0].message.content)
        if verdict:
            return verdict
        attempt += 1
    return None


def collect(client, model, tasks, limit, checkpoint):
    verdicts = {}
    if os.path.exists(checkpoint):
        with open(checkpoint, encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                verdicts[tuple(row["task"])] = row["verdict"]
    pending = [t for t in tasks if t not in verdicts]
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


def analyse(tasks, verdicts):
    """Counts per language, and the language comparison with and without flagged translations."""
    result = {"counts": {}, "unparsed": sum(v is None for v in verdicts.values()), "models": {}}
    by_translation = {(t[0], t[2]): verdicts[t] for t in tasks if verdicts[t]}
    for code in LANGUAGES:
        rows = [v for (c, _), v in by_translation.items() if c == code]
        result["counts"][code] = {
            "n": len(rows),
            "same_meaning": dict(collections.Counter(r["same_meaning"] for r in rows)),
            "natural": dict(collections.Counter(r["natural"] for r in rows)),
        }
    with open(BANK, encoding="utf-8") as handle:
        bank = json.load(handle)
    for name, (english_file, language_file) in ANSWER_RUNS.items():
        english = analysis.table(analysis.primary_records(os.path.join(RUNS, english_file)), "chunk")
        translated = [r for r in analysis.primary_records(os.path.join(RUNS, language_file)) if r["method"] == "chunk"]
        rows = {}
        for code in LANGUAGES:
            to_english = {q[code]: q["question"] for q in bank["answerable"]}
            subset = [r for r in translated if r["language"] == code and (code, r["question"]) in by_translation]
            flagged = [r for r in subset if by_translation[code, r["question"]]["same_meaning"] == "no"]
            kept = [r for r in subset if by_translation[code, r["question"]]["same_meaning"] != "no"]

            def gap(records):
                return analysis.compare([analysis.f1(r) for r in records], [analysis.f1(english[to_english[r["question"]]]) for r in records], [r["gold"] for r in records])

            def first(records):
                return float(np.mean([r["sources"][0] == r["gold"] for r in records])) if records else None

            rows[code] = {
                "all": gap(subset), "without_flagged": gap(kept), "n_flagged": len(flagged),
                "gold_first_flagged": first(flagged), "gold_first_kept": first(kept),
            }
        result["models"][name] = rows
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")

    tasks = load_tasks()
    estimate(tasks, args.model)
    if args.dry_run:
        return 0

    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(os.path.join(ROOT, ".env"))
    client = OpenAI(base_url=OPENROUTER_URL, api_key=os.environ["OPENROUTER_API_KEY"], timeout=120)
    os.makedirs(OUTPUT, exist_ok=True)
    slug = args.model.replace("/", "-")
    verdicts = collect(client, args.model, tasks, args.max_usd, os.path.join(OUTPUT, f"check_{slug}.checkpoint.jsonl"))
    result = {"judge": args.model, "spent_usd": api_budget.spent(), "usage": holdout.usage, **analyse(tasks, verdicts)}
    path = os.path.join(OUTPUT, f"check_{slug}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, ensure_ascii=False)
    print(path)
    print(json.dumps(result["counts"], indent=1))
    for name, rows in result["models"].items():
        for code, row in rows.items():
            print(f"{name:12}{code:4} F1 minus English: all {row['all']['mean_diff']:+.3f}, without flagged {row['without_flagged']['mean_diff']:+.3f} (flagged {row['n_flagged']})")
    print(f"spent {api_budget.spent():.2f} USD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
