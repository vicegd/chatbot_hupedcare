#!/usr/bin/env python3
"""
Build the question bank for the open-access corpus.

For each document, a model writes answerable and near-miss questions in English. Then:
  - each document is checked against its own questions, in one call per document;
  - an answerable question is dropped if a passage from another document among those the
    assistant would retrieve also answers it, since citing that document would be correct
    but scored as wrong against a single gold source;
  - a near-miss question is dropped if any of the closest passages in the corpus answers it;
  - the remaining answerable questions are translated into the project languages.

Every completed stage is saved, so an interrupted run does not pay for it twice. An existing
bank is never overwritten. --dry-run makes no API call and needs no key.

Usage:
    python scripts/build_open_question_bank.py --dry-run
    python scripts/build_open_question_bank.py --docs 3 --max-usd 1     # pilot, separate files
    python scripts/build_open_question_bank.py --max-usd 15
"""

import argparse
import collections
import hashlib
import json
import os
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT, "src"))

import api_budget  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402
import test_h3_ragas as base  # noqa: E402

OPEN_CORPUS = os.path.join(ROOT, "experiments", "open_corpus")
CORPUS = os.path.join(OPEN_CORPUS, "corpus.txt")
QUESTION_MODEL = holdout.QUESTION_MODEL
ANSWERABLE_PER_SOURCE = 5
NEAR_MISS_PER_SOURCE = 2
SEARCH_K = 20
ATTEMPTS = 4
SEED = 20261109
# Kept low so that calls carrying whole documents stay under the 450k tokens-per-minute limit.
DOCUMENT_WORKERS = 2
OTHER_PASSAGES_WORKERS = 3
WIDE_SEARCH_WORKERS = 1
LANGUAGES = {"es": "Spanish", "pt": "Portuguese", "tr": "Turkish", "pl": "Polish"}
CHARS_PER_TOKEN = 4
EXPECTED_OTHER_PASSAGE_TOKENS = 1300     # up to 6 passages, some from the gold document
EXPECTED_SEARCH_TOKENS = 6000            # 20 passages
EXPECTED_TRANSLATION_TOKENS = (150, 200)
EXPECTED_KEPT_SHARE = 0.8
SELF_REFERENCE = re.compile(
    r"\b(?:the|this) (?:article|review|study|meta-analysis|document|authors?|paper|included|scoping|systematic)\b"
    r"|according to the",
    re.I,
)

GENERATE_PROMPT = (
    "Document:\n{text}\n\n"
    "Write {n} distinct questions a health-sciences student could ask that are fully answered by this "
    "document. Each must ask for a specific finding, figure, recommendation or method reported in this "
    "document, not general knowledge that a similar article on the topic would also give.\n"
    "Also write {m} near-miss questions on the same topic that sound answerable but whose answer is NOT "
    "stated anywhere in this document.\n"
    "Every question must stand on its own, as a student would ask it without having seen the document: "
    "name the clinical topic directly and do not refer to the document, its title or its authors, with "
    'phrases such as "this study", "the article", "the review", "the meta-analysis", "the included '
    'studies" or "according to the authors". Write in English. '
    'Return JSON: {{"answerable": ["..."], "near_miss": ["..."]}}.'
)
VERIFY_PROMPT = (
    "Text:\n{text}\n\nQuestions:\n{questions}\n\n"
    "For each of the {count} numbered questions, does the text above contain the information needed to "
    'answer it? Return JSON with one entry for every question: {{"verdicts": [{{"n": 1, "contains": true}}]}}.'
)
TRANSLATE_PROMPT = (
    "Translate this question into each language below, keeping medical terms accurate. Return JSON with "
    "exactly these keys, each holding the translation: {languages}.\n\nQuestion: {question}"
)


def ask_object(client, prompt, valid):
    raw = ""
    for _ in range(ATTEMPTS):
        raw = holdout.chat(client, QUESTION_MODEL, [{"role": "user", "content": prompt}], json_mode=True)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and valid(parsed):
            return parsed
    raise RuntimeError(f"No valid JSON reply after retries. Last reply: {raw[:300]}")


def strings(value):
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def stage(directory, name, compute):
    """Return a saved stage, or compute and save it."""
    path = os.path.join(directory, f"{name}.json")
    if os.path.exists(path):
        print(f"{name}: reusing saved stage", flush=True)
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    value = compute()
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=1, ensure_ascii=False)
    print(f"{name}: done, {api_budget.spent():.2f} USD so far", flush=True)
    return value


def generate(client, name, text):
    parsed = ask_object(
        client,
        GENERATE_PROMPT.format(text=text, n=ANSWERABLE_PER_SOURCE, m=NEAR_MISS_PER_SOURCE),
        lambda p: strings(p.get("answerable")) and strings(p.get("near_miss")),
    )
    return {"source": name, "answerable": parsed["answerable"], "near_miss": parsed["near_miss"]}


def verify(client, document, text):
    """Keep answerable questions the document answers and near-misses it does not."""
    questions = document["answerable"] + document["near_miss"]
    listing = "\n".join(f"{n}. {question}" for n, question in enumerate(questions, 1))
    def by_number(parsed):
        entries = parsed.get("verdicts")
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            return {}
        return {e.get("n"): e.get("contains") for e in entries}

    expected = set(range(1, len(questions) + 1))
    parsed = ask_object(
        client, VERIFY_PROMPT.format(text=text, questions=listing, count=len(questions)),
        lambda p: set(by_number(p)) == expected and all(isinstance(v, bool) for v in by_number(p).values()),
    )
    verdicts = [by_number(parsed)[n] for n in sorted(expected)]
    split = len(document["answerable"])
    return {
        "source": document["source"],
        "answerable": [q for q, ok in zip(questions[:split], verdicts[:split]) if ok],
        "near_miss": [q for q, ok in zip(questions[split:], verdicts[split:]) if not ok],
    }


def distinct(pairs):
    """Drop repeated questions and those that refer to their own document; results are keyed by question text."""
    seen = set()
    kept = []
    for question, source in pairs:
        key = " ".join(question.lower().split())
        if key not in seen and not SELF_REFERENCE.search(question):
            seen.add(key)
            kept.append((question, source))
    return kept


def passages_from_others(ids, source, labelled, chunk_sources):
    return "\n\n".join(
        base.strip_provenance(labelled[i]) for i in ids if chunk_sources[i] != {source}
    )


def filter_questions(client, corpus, config, api_key, documents):
    answerable = distinct((q, d["source"]) for d in documents for q in d["answerable"])
    near_miss = distinct((q, d["source"]) for d in documents for q in d["near_miss"])
    top_k = config["embeddings"]["top_k"]
    wide = {**config, "embeddings": {**config["embeddings"], "top_k": SEARCH_K}}
    queries = [q for q, _ in answerable + near_miss]
    _, labelled, chunk_sources, retrieved = holdout.build_indexes(corpus, wide, api_key, queries)

    def answered_elsewhere(pair, k):
        question, source = pair
        text = passages_from_others(retrieved["chunk"][question][:k], source, labelled, chunk_sources)
        return bool(text) and holdout.yes(
            client, QUESTION_MODEL, holdout.CONTAINS_PROMPT.format(text=text, question=question)
        )

    with ThreadPoolExecutor(max_workers=OTHER_PASSAGES_WORKERS) as pool:
        single_source = list(pool.map(lambda p: not answered_elsewhere(p, top_k), answerable))
    with ThreadPoolExecutor(max_workers=WIDE_SEARCH_WORKERS) as pool:
        unanswered = list(pool.map(lambda p: not answered_elsewhere(p, SEARCH_K), near_miss))
    return {
        "distinct_answerable": len(answerable), "distinct_near_miss": len(near_miss),
        "answerable": [p for p, ok in zip(answerable, single_source) if ok],
        "near_miss": [p for p, ok in zip(near_miss, unanswered) if ok],
    }


def translate(client, question):
    parsed = ask_object(
        client,
        TRANSLATE_PROMPT.format(
            languages=", ".join(f'"{code}" ({name})' for code, name in LANGUAGES.items()), question=question,
        ),
        lambda p: all(isinstance(p.get(code), str) and p[code].strip() for code in LANGUAGES),
    )
    return {code: parsed[code].strip() for code in LANGUAGES}


def estimate(selected):
    """Expected cost from the real document sizes; retrieval checks use assumed sizes."""
    full, _, output = api_budget.PRICES[QUESTION_MODEL]
    docs = len(selected)
    document_tokens = sum(len(text) for _, text in selected) / CHARS_PER_TOKEN
    answerable = docs * ANSWERABLE_PER_SOURCE
    near_miss = docs * NEAR_MISS_PER_SOURCE
    kept = answerable * EXPECTED_KEPT_SHARE
    rows = {
        "write questions": (document_tokens + 150 * docs, 500 * docs),
        "check against own document": (document_tokens + 300 * docs, 30 * docs),
        "check answered elsewhere": (answerable * EXPECTED_OTHER_PASSAGE_TOKENS, answerable * 3),
        "check near-miss in corpus": (near_miss * EXPECTED_SEARCH_TOKENS, near_miss * 3),
        "translate": (kept * EXPECTED_TRANSLATION_TOKENS[0], kept * EXPECTED_TRANSLATION_TOKENS[1]),
    }
    total = 0
    print(f"{docs} documents, up to {answerable} answerable and {near_miss} near-miss questions")
    for label, (tokens_in, tokens_out) in rows.items():
        dollars = (tokens_in * full + tokens_out * output) / 1e6
        total += dollars
        print(f"  {label:30}{tokens_in / 1e6:7.2f}M in {tokens_out / 1e6:6.2f}M out {dollars:7.2f} USD")
    print(f"  {'total, without caching':30}{'':26}{total:7.2f} USD")
    return total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", default=CORPUS)
    parser.add_argument("--docs", type=int, help="Pilot on this many randomly chosen documents")
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")

    with open(args.corpus, encoding="utf-8") as handle:
        corpus = handle.read()
    sources, _ = base.parse_corpus(corpus)
    selected = list(sources.items())
    if args.docs:
        selected = random.Random(SEED).sample(selected, args.docs)
    texts = dict(selected)

    estimate(selected)
    if args.dry_run:
        return 0

    suffix = "_pilot" if args.docs else ""
    out_dir = os.path.dirname(os.path.abspath(args.corpus))
    bank_path = os.path.join(out_dir, f"questions{suffix}.json")
    stages = os.path.join(out_dir, f"bank_stages{suffix}")
    if os.path.exists(bank_path):
        print(f"{bank_path} already exists and will not be overwritten", file=sys.stderr)
        return 2

    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(os.path.join(ROOT, ".env"))
    api_key = os.environ["MODEL_API_KEY"]
    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    client = OpenAI(base_url=config["ai"].get("base_url"), api_key=api_key)
    api_budget.install(args.max_usd)

    with ThreadPoolExecutor(max_workers=DOCUMENT_WORKERS) as pool:
        generated = stage(stages, "1_generated", lambda: list(pool.map(
            lambda item: generate(client, *item), selected,
        )))
        verified = stage(stages, "2_verified", lambda: list(pool.map(
            lambda document: verify(client, document, texts[document["source"]]), generated,
        )))
    filtered = stage(stages, "3_filtered", lambda: filter_questions(client, corpus, config, api_key, verified))
    with ThreadPoolExecutor(max_workers=holdout.WORKERS) as pool:
        translations = stage(stages, "4_translated", lambda: list(pool.map(
            lambda pair: translate(client, pair[0]), filtered["answerable"],
        )))

    bank = {
        "corpus_sha256": hashlib.sha256(corpus.encode()).hexdigest(),
        "models": {"questions": QUESTION_MODEL},
        "answerable": [
            {"question": question, "gold": source, **translated}
            for (question, source), translated in zip(filtered["answerable"], translations)
        ],
        "near_miss": [{"question": question, "topic_source": source} for question, source in filtered["near_miss"]],
        "funnel": {
            "documents": len(selected),
            "generated_answerable": sum(len(d["answerable"]) for d in generated),
            "supported_by_gold_document": sum(len(d["answerable"]) for d in verified),
            "distinct_answerable": filtered["distinct_answerable"],
            "single_source_answerable": len(filtered["answerable"]),
            "generated_near_miss": sum(len(d["near_miss"]) for d in generated),
            "absent_from_topic_document": sum(len(d["near_miss"]) for d in verified),
            "distinct_near_miss": filtered["distinct_near_miss"],
            "absent_from_closest_passages": len(filtered["near_miss"]),
        },
    }
    with open(bank_path, "w", encoding="utf-8") as handle:
        json.dump(bank, handle, indent=1, ensure_ascii=False)

    per_document = collections.Counter(item["gold"] for item in bank["answerable"])
    print(json.dumps(bank["funnel"], indent=1))
    print(f"documents with no question left: {len(selected) - len(per_document)}")
    print(f"spent {api_budget.spent():.2f} USD -> {bank_path}")
    print({model: dict(counts) for model, counts in holdout.usage.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
