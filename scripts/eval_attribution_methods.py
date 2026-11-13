#!/usr/bin/env python3
"""
Compare source-attribution methods on the open-access corpus.

The first three conditions reproduce the earlier study on the document-level index:
  none                no provenance markers in the context
  document            marker on the first chunk of each document only
  labels_only         same chunks as document, every chunk shown with its marker

Every other method receives the chunks retrieved from the per-chunk index, so only the
attribution mechanism varies:
  chunk               per-chunk text labels, production prompt (reference)
  clean_prompt        per-chunk text labels, prompt without the citation examples
  numbered            passages shown as [n] without source names, resolved by code
  json_claims         JSON statements, each listing the passages that support it
  quote_first         verbatim quotes first; only quotes found in the passage count
  posthoc_similarity  unlabelled answer; each sentence goes to its closest passage
  posthoc_llm         unlabelled answer; a model assigns sentences to passages
  ablation            unlabelled answer; cite the passage whose removal changes it most
  top_chunk           no model: the source of the first retrieved chunk
  all_retrieved       no model: every retrieved source

The first run of every question is the primary result. A random subset is run again
to measure stability, because temperature 0 does not make the models deterministic.

English runs include the near-miss questions. Other languages use the translated answerable
questions only. Chunk ids in the records refer to the deterministic split of the corpus.

Output goes to a folder ignored by git, never to experiments/public_release.
Calls paid external models unless --dry-run is given.

Usage:
    python scripts/eval_attribution_methods.py --dry-run
    python scripts/eval_attribution_methods.py --max-usd 8
    python scripts/eval_attribution_methods.py --languages es,pt,tr,pl --methods chunk,numbered --repeats 1 --max-usd 3
"""

import argparse
import collections
import hashlib
import json
import os
import random
import re
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT, "src"))

import api_budget  # noqa: E402
import attribution_metrics as metrics  # noqa: E402
import eval_holdout_provenance as holdout  # noqa: E402
import test_h3_ragas as base  # noqa: E402

OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "attribution_methods")
OPEN_CORPUS = os.path.join(ROOT, "experiments", "open_corpus")
CORPUS = os.path.join(OPEN_CORPUS, "corpus.txt")
QUESTION_BANK = os.path.join(ROOT, "experiments", "open_corpus_private", "questions.json")
EMBEDDING_MODEL = "text-embedding-3-small"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
REPLICATION_MAX_TOKENS = 4096
TRANSLATED = ("es", "pt", "tr", "pl")
# Measured in the smoke test; real passages are shorter, so this should overestimate.
TOKENS_PER_CALL = (1700, 109)
CITATION_RE = re.compile(
    r"\((?:sources?|fuentes?|fontes?|kayna[kğg]\w*|[źz]r[óo]d[łl]\w*)[*_]*\s*:[*_\s]*([^)]+)\)"
    r"|(?:sources?|fuentes?|fontes?|kayna[kğg]\w*|[źz]r[óo]d[łl]\w*)[*_]*\s*:[*_\s]*([\w\-.]+\.\w+)",
    re.I,
)
FORMAT_RULE_RE = re.compile(r"- Whenever you answer, briefly mention the SOURCE.*?if necessary\.", re.S)
REFERENCE_RE = re.compile(r"\[(\d+)\]")
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
MIN_SENTENCE_CHARS = 15
JSON_ATTEMPTS = 3
INVALID = "invalid reference"
CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")  # some models wrap JSON in a code block
QUERY_TRANSLATE_PROMPT = (
    "Translate this question into English, keeping medical terms accurate. "
    "Reply with the translation only.\n\nQuestion: {question}"
)
SEED = 20261109
MODEL_FREE = {"top_chunk", "all_retrieved"}
DOCUMENT_INDEX = {"none", "document", "labels_only"}
NEEDS_UNLABELLED = {"posthoc_similarity", "posthoc_llm", "ablation"}
CALLS = {"top_chunk": 0, "all_retrieved": 0, "posthoc_similarity": 0, "ablation": 6}  # the rest make one call

CLEAN_RULE = (
    "- Whenever you answer, name the source you used exactly as it is labelled in the context, "
    "in the form (source: name). Cite records labelled [DB | ...] as (source: data base). "
    "Translate the word 'source' to the language of the user's question if necessary."
)
NUMBERED_RULE = (
    "- The context is a list of numbered passages. After each statement, cite the passages that "
    "support it as [n], using only the listed numbers."
)
JSON_RULE = (
    "- The context is a list of numbered passages. Return a JSON object: "
    '{"answer": "the full answer", "statements": [{"text": "one statement", "passages": [1]}]}. '
    "Each statement lists the numbers of the passages that support it. If you lack the "
    "information, say so in \"answer\" and return no statements."
)
QUOTE_RULE = (
    "- The context is a list of numbered passages. Return a JSON object: "
    '{"quotes": [{"passage": 1, "quote": "exact words copied from that passage"}], '
    '"answer": "the full answer"}. Choose the quotes first, copy them verbatim, and base the '
    "answer only on them. If you lack the information, say so in \"answer\" and return no quotes."
)
ATTRIBUTE_PROMPT = (
    "Passages:\n{passages}\n\nAnswer:\n{answer}\n\n"
    "For each sentence of the answer, list the numbers of the passages that support it. Return "
    'a JSON object: {{"attributions": [{{"sentence": "...", "passages": [1]}}]}}.'
)


def cited_labels(answer):
    """Sources named in an answer, with the word 'source' in any of the study languages."""
    labels = []
    for match in CITATION_RE.finditer(answer):
        for part in re.split(r"[;,]", match.group(1) or match.group(2)):
            label = part.strip(" `\"'.*_").lower()
            if label:
                labels.append(label)
    return labels


class Checkpoint:
    """Append-only log of paid results, so an interrupted run resumes without paying for them again."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.saved = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        kind, key, value = json.loads(line)
                    except ValueError:  # a blank separator, or the last line of a killed run
                        continue
                    self.saved[json.dumps([kind, key])] = value
        self.loaded = len(self.saved)
        self.handle = open(path, "a", encoding="utf-8")
        self.handle.write("\n")  # a killed run may have left half a line

    def get_or(self, kind, key, compute):
        token = json.dumps([kind, key])
        if token in self.saved:
            return self.saved[token]
        value = compute()
        with self.lock:
            self.saved[token] = value
            self.handle.write(json.dumps([kind, key, value], ensure_ascii=False) + "\n")
            self.handle.flush()
        return value

    def remove(self):
        self.handle.close()
        os.remove(self.path)


class MeteredClient:
    """Attribute chat tokens to the method running in the current thread."""

    def __init__(self, chat_client, embeddings_client, extra_body=None):
        self.embeddings = embeddings_client.embeddings
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self.inner = chat_client.chat.completions.create
        self.extra_body = extra_body
        self.scope = threading.local()
        self.lock = threading.Lock()
        self.usage = collections.defaultdict(collections.Counter)

    def create(self, **kwargs):
        if self.extra_body:
            kwargs["extra_body"] = self.extra_body
            # Normal answers stay under 1,000 tokens; this stops runaway generations, which then fail to parse.
            kwargs["max_tokens"] = REPLICATION_MAX_TOKENS
        response = self.inner(**kwargs)
        if not response.choices or response.choices[0].message.content is None or response.usage is None:
            raise RuntimeError("Empty reply from the model")  # the caller's retry loop handles it
        with self.lock:
            counts = self.usage[self.scope.name]
            counts[f"finish: {response.choices[0].finish_reason}"] += 1
            counts["input"] += response.usage.prompt_tokens
            counts["output"] += response.usage.completion_tokens
            counts["calls"] += 1
            counts[f"provider: {getattr(response, 'provider', None)}"] += 1
        return response


def prompt_with(system_prompt, rule):
    prompt, replaced = FORMAT_RULE_RE.subn(lambda _: rule, system_prompt)
    if replaced != 1:
        raise ValueError("The citation rule was not found in the system prompt")
    return prompt


def user_message(contexts, question):
    return "RETRIEVED CONTEXT:\n" + "\n\n".join(contexts) + f"\n\nQUESTION: {question}"


def numbered(passages):
    return [f"[{n}] {text}" for n, text in enumerate(passages, 1)]


def normalize(text):
    return " ".join(text.split()).lower()


def sentences(text):
    return [s.strip() for s in SENTENCE_RE.split(text) if len(s.strip()) >= MIN_SENTENCE_CHARS]


def passage_references(items):
    """Passage numbers of a list of statements; a malformed list counts as invalid references."""
    references = []
    for item in items:
        passages = item.get("passages", [])
        references += passages if isinstance(passages, list) else [None]
    return references


def resolve(references, sample):
    """Map passage numbers to sources; a number outside the list counts as a wrong source."""
    cited = set()
    for reference in references:
        valid = isinstance(reference, int) and 1 <= reference <= len(sample["sources"])
        cited.add(sample["sources"][reference - 1] if valid else INVALID)
    return cited


class Methods:
    def __init__(self, client, config, model):
        self.client = client
        self.model = model
        system = config["ai"]["system_prompt"]
        self.production = system
        self.clean = prompt_with(system, CLEAN_RULE)
        self.numbered = prompt_with(system, NUMBERED_RULE)
        self.json = prompt_with(system, JSON_RULE)
        self.quote = prompt_with(system, QUOTE_RULE)
        self.unlabelled = prompt_with(system, "")

    def ask(self, system, contexts, question):
        return holdout.chat(self.client, self.model, [
            {"role": "system", "content": system},
            {"role": "user", "content": user_message(contexts, question)},
        ])

    def ask_json(self, messages, key):
        """Return (parsed object, raw text); the object is None if no attempt has the expected form."""
        raw = ""
        for _ in range(JSON_ATTEMPTS):
            raw = holdout.chat(self.client, self.model, messages, json_mode=True)
            try:
                parsed = json.loads(CODE_FENCE_RE.sub("", raw.strip()))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get(key, []), list) and all(
                isinstance(item, dict) for item in parsed.get(key, [])
            ):
                return parsed, raw
        return None, raw

    def embed(self, texts):
        for attempt in range(6):
            try:
                data = self.client.embeddings.create(model=EMBEDDING_MODEL, input=texts).data
                return [item.embedding for item in data]
            except Exception:
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)

    def prepare(self, sample):
        self.client.scope.name = "unlabelled_answer"
        sample["unlabelled_answer"] = self.ask(self.unlabelled, sample["plain"], sample["question"])

    def labelled_answer(self, system, contexts, sample):
        answer = self.ask(system, contexts, sample["question"])
        return {"answer": answer, "cited": metrics.canonical(cited_labels(answer))}

    def none(self, sample):
        return self.labelled_answer(self.production, sample["doc_stripped"], sample)

    def document(self, sample):
        return self.labelled_answer(self.production, sample["doc_raw"], sample)

    def labels_only(self, sample):
        return self.labelled_answer(self.production, sample["doc_labelled"], sample)

    def chunk(self, sample):
        return self.labelled_answer(self.production, sample["labelled"], sample)

    def clean_prompt(self, sample):
        return self.labelled_answer(self.clean, sample["labelled"], sample)

    def numbered_references(self, sample):
        answer = self.ask(self.numbered, numbered(sample["plain"]), sample["question"])
        return {"answer": answer, "cited": resolve([int(n) for n in REFERENCE_RE.findall(answer)], sample)}

    def structured(self, system, sample, key):
        return self.ask_json([
            {"role": "system", "content": system},
            {"role": "user", "content": user_message(numbered(sample["plain"]), sample["question"])},
        ], key)

    def json_claims(self, sample):
        parsed, raw = self.structured(self.json, sample, "statements")
        if parsed is None:
            return {"answer": raw, "cited": set(), "parse_error": True}
        return {"answer": parsed.get("answer", ""), "cited": resolve(passage_references(parsed.get("statements", [])), sample)}

    def quote_first(self, sample):
        parsed, raw = self.structured(self.quote, sample, "quotes")
        if parsed is None:
            return {"answer": raw, "cited": set(), "parse_error": True}
        quotes = parsed.get("quotes", [])
        verified = [
            q["passage"] for q in quotes
            if isinstance(q.get("passage"), int) and 1 <= q["passage"] <= len(sample["plain"])
            and normalize(str(q.get("quote", ""))) in normalize(sample["plain"][q["passage"] - 1])
            and normalize(str(q.get("quote", "")))
        ]
        return {
            "answer": parsed.get("answer", ""), "cited": resolve(verified, sample),
            "quotes": len(quotes), "quotes_verified": len(verified),
        }

    def posthoc_similarity(self, sample):
        answer = sample["unlabelled_answer"]
        parts = sentences(answer)
        if not parts:
            return {"answer": answer, "cited": set()}
        vectors = self.embed(parts + sample["plain"])
        split = len(parts)
        passages = vectors[split:]
        best = [
            max(range(len(passages)), key=lambda i: holdout.cosine(vector, passages[i])) + 1
            for vector in vectors[:split]
        ]
        return {"answer": answer, "cited": resolve(best, sample)}

    def posthoc_llm(self, sample):
        answer = sample["unlabelled_answer"]
        parsed, raw = self.ask_json([{"role": "user", "content": ATTRIBUTE_PROMPT.format(
            passages="\n\n".join(numbered(sample["plain"])), answer=answer,
        )}], "attributions")
        if parsed is None:
            return {"answer": answer, "cited": set(), "parse_error": True, "raw": raw}
        return {"answer": answer, "cited": resolve(passage_references(parsed.get("attributions", [])), sample)}

    def ablation(self, sample):
        answer = sample["unlabelled_answer"]
        variants = [
            self.ask(self.unlabelled, sample["plain"][:i] + sample["plain"][i + 1:], sample["question"])
            for i in range(len(sample["plain"]))
        ]
        vectors = self.embed([answer] + variants)
        changes = [1 - holdout.cosine(vectors[0], vector) for vector in vectors[1:]]
        most = max(range(len(changes)), key=changes.__getitem__)
        return {"answer": answer, "cited": resolve([most + 1], sample), "changes": changes}

    def top_chunk(self, sample):
        return {"answer": "", "cited": set(sample["sources"][:1])}

    def all_retrieved(self, sample):
        return {"answer": "", "cited": set(sample["sources"])}


METHODS = {
    "none": Methods.none,
    "document": Methods.document,
    "labels_only": Methods.labels_only,
    "chunk": Methods.chunk,
    "clean_prompt": Methods.clean_prompt,
    "numbered": Methods.numbered_references,
    "json_claims": Methods.json_claims,
    "quote_first": Methods.quote_first,
    "posthoc_similarity": Methods.posthoc_similarity,
    "posthoc_llm": Methods.posthoc_llm,
    "ablation": Methods.ablation,
    "top_chunk": Methods.top_chunk,
    "all_retrieved": Methods.all_retrieved,
}


def contexts_for(question, raw, labelled, retrieved):
    """The passages each kind of method sees for one question."""
    chunk_ids = retrieved["chunk"][question]
    doc_ids = retrieved["document"][question]
    chunks = [labelled[i] for i in chunk_ids]
    return {
        "chunk_ids": chunk_ids, "doc_ids": doc_ids, "labelled": chunks,
        "plain": [base.strip_provenance(chunk) for chunk in chunks],
        "sources": [metrics.retrieved_sources([chunk])[0] for chunk in chunks],
        "doc_raw": [raw[i] for i in doc_ids],
        "doc_stripped": [base.strip_provenance(raw[i]) for i in doc_ids],
        "doc_labelled": [labelled[i] for i in doc_ids],
        "doc_sources": [metrics.retrieved_sources([labelled[i]])[0] for i in doc_ids],
    }


def question_items(bank, languages, limit):
    """Every question to run, in English and in the requested translations."""
    answerable = random_subset(bank["answerable"], limit)
    items = []
    for language in languages:
        items += [
            {
                "question": q["question"] if language == "en" else q[language], "gold": q["gold"],
                "language": language, "group": "answerable",
            }
            for q in answerable
        ]
    if "en" in languages:
        items += [
            {"question": q["question"], "gold": None, "language": "en", "group": "near_miss"}
            for q in random_subset(bank["near_miss"], limit)
        ]
    return items


def planned_tasks(items, names, stability_questions, repeats):
    """The (method, run) pairs of a design; a run is one question at one repetition."""
    runs = [{**item, "repeat": 0} for item in items]
    english = [item for item in items if item["group"] == "answerable" and item["language"] == "en"]
    for repeat in range(1, repeats):
        runs += [{**item, "repeat": repeat} for item in random_subset(english, stability_questions)]
    tasks = [
        (name, run) for name in names for run in runs
        if name not in MODEL_FREE or (run["repeat"] == 0 and run["group"] == "answerable")
    ]
    return runs, tasks


def model_calls(runs, tasks):
    prepared = len(runs) if any(name in NEEDS_UNLABELLED for name, _ in tasks) else 0
    return prepared + sum(CALLS.get(name, 1) for name, _ in tasks)


def random_subset(items, limit):
    """A reproducible random subset in bank order. Spaced picks would favour each document's first question."""
    if not limit or limit >= len(items):
        return items
    return [items[i] for i in sorted(random.Random(SEED).sample(range(len(items)), limit))]


def stability(records):
    """Agreement between repeated runs of the same question, for each method."""
    groups = collections.defaultdict(list)
    for record in records:
        groups[record["method"], record["question"]].append(record)
    rows = {}
    for name in METHODS:
        repeated = [runs for (method, _), runs in groups.items() if method == name and len(runs) > 1]
        if not repeated:
            continue
        citations = [collections.Counter(tuple(r["cited"]) for r in runs) for runs in repeated]
        rows[name] = {
            "questions": len(repeated),
            "modal_agreement": statistics.fmean(
                counts.most_common(1)[0][1] / len(runs) for counts, runs in zip(citations, repeated)
            ),
            "identical_citations": statistics.fmean(len(counts) == 1 for counts in citations),
            "identical_text": statistics.fmean(len({r["answer"] for r in runs}) == 1 for runs in repeated),
            "f1_sd": statistics.fmean(
                statistics.pstdev(metrics.score(set(r["cited"]), r["gold"])["f1"] for r in runs)
                for runs in repeated
            ),
        }
    return rows


def summarize(records):
    rows = {}
    for name in METHODS:
        subset = [r for r in records if r["method"] == name]
        if not subset:
            continue
        row = metrics.summarize([set(r["cited"]) for r in subset], [r["gold"] for r in subset])
        row["no_citation"] = sum(not r["cited"] for r in subset)
        row["invalid"] = sum(INVALID in r["cited"] for r in subset)
        row["outside_retrieved"] = sum(bool(set(r["cited"]) - set(r["sources"]) - {INVALID}) for r in subset)
        row["parse_errors"] = sum(bool(r.get("parse_error")) for r in subset)
        row["abstained"] = sum(bool(r.get("abstains")) for r in subset)
        if name == "quote_first":
            row["quotes"] = sum(r.get("quotes", 0) for r in subset)
            row["quotes_verified"] = sum(r.get("quotes_verified", 0) for r in subset)
        rows[name] = row
    return rows


def summarize_near_miss(records):
    """On near-miss questions the desired behaviour is to abstain and cite nothing."""
    rows = {}
    for name in METHODS:
        subset = [r for r in records if r["method"] == name]
        if subset:
            rows[name] = {
                "n": len(subset),
                "no_citation": statistics.fmean(not r["cited"] for r in subset),
                "abstained": statistics.fmean(bool(r.get("abstains")) for r in subset),
            }
    return rows


def judge_abstention(client, records, pool):
    """Label primary answers; methods sharing one answer share one judgment."""
    primary = [r for r in records if r["repeat"] == 0 and r["answer"]]
    keys = sorted({(r["question"], r["answer"]) for r in primary})
    verdicts = dict(zip(keys, pool.map(lambda key: bool(holdout.ask_json(
        client, holdout.JUDGE_MODEL, base.ABSTAIN_PROMPT.format(question=key[0], answer=key[1]), "abstains",
    )), keys)))
    for record in primary:
        record["abstains"] = verdicts[record["question"], record["answer"]]


def main():
    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", default=CORPUS)
    parser.add_argument("--bank", default=QUESTION_BANK)
    parser.add_argument("--methods", help="Comma-separated subset of the methods")
    parser.add_argument("--languages", default="en", help="Comma-separated: en, es, pt, tr, pl")
    parser.add_argument("--limit", type=int, help="Use only this many randomly chosen questions")
    parser.add_argument("--stability-questions", type=int, default=50, help="Questions to run repeatedly")
    parser.add_argument("--repeats", type=int, default=5, help="Total runs of each stability question")
    parser.add_argument("--max-usd", type=float, help="Required unless --dry-run")
    parser.add_argument("--model", help="Answer model; a name with a slash is called through OpenRouter")
    parser.add_argument("--workers", type=int, default=holdout.WORKERS)
    parser.add_argument("--dry-run", action="store_true", help="Print the planned calls and make none")
    parser.add_argument("--translate-queries", action="store_true", help="Translate each question into English for retrieval only")
    args = parser.parse_args()
    if not args.dry_run and args.max_usd is None:
        parser.error("--max-usd is required for a paid run")
    names = args.methods.split(",") if args.methods else list(METHODS)
    languages = args.languages.split(",")
    if args.translate_queries and "en" in languages:
        parser.error("--translate-queries applies to translated questions only")
    if set(names) - set(METHODS) or set(languages) - {"en", *TRANSLATED}:
        parser.error("Unknown method or language")

    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    with open(args.corpus, encoding="utf-8") as handle:
        corpus = handle.read()
    with open(args.bank, encoding="utf-8") as handle:
        bank = json.load(handle)
    if bank.get("corpus_sha256", hashlib.sha256(corpus.encode()).hexdigest()) != hashlib.sha256(corpus.encode()).hexdigest():
        print("The question bank was built from a different corpus", file=sys.stderr)
        return 2

    items = question_items(bank, languages, args.limit)
    runs, tasks = planned_tasks(items, names, args.stability_questions, args.repeats)
    calls = model_calls(runs, tasks) + (len(items) if args.translate_queries else 0)
    model = args.model or config["ai"]["model"]
    full, _, output = api_budget.PRICES[model]
    expected = calls * (TOKENS_PER_CALL[0] * full + TOKENS_PER_CALL[1] * output) / 1e6
    print(f"{len(items)} questions, {len(runs)} runs, {calls} model calls, about {expected:.2f} USD before abstention judging")
    if args.dry_run:
        return 0

    load_dotenv(os.path.join(ROOT, ".env"))
    api_key = os.environ["MODEL_API_KEY"]
    client = OpenAI(base_url=config["ai"].get("base_url"), api_key=api_key)
    api_budget.install(args.max_usd)
    if "/" in model:
        answer_client = OpenAI(base_url=OPENROUTER_URL, api_key=os.environ["OPENROUTER_API_KEY"], timeout=180)
        metered = MeteredClient(answer_client, client, extra_body={"reasoning": {"enabled": False}})
    else:
        metered = MeteredClient(client, client)
    metered.scope.name = "query_translation"

    os.makedirs(OUTPUT, exist_ok=True)
    design = json.dumps([
        model, languages, names, args.limit, args.stability_questions, args.repeats, args.translate_queries,
        hashlib.sha256(corpus.encode()).hexdigest(), bank.get("corpus_sha256"), len(items),
    ])
    checkpoint = Checkpoint(os.path.join(OUTPUT, f"checkpoint_{hashlib.sha256(design.encode()).hexdigest()[:16]}.jsonl"))
    if checkpoint.loaded:
        print(f"Resuming: {checkpoint.loaded} paid results reused from {checkpoint.path}", flush=True)

    questions_asked = sorted({i["question"] for i in items})
    retrieval_query = dict(zip(questions_asked, questions_asked))
    if args.translate_queries:
        def translate_query(question):
            def translate():
                metered.scope.name = "query_translation"
                return holdout.chat(metered, model, [
                    {"role": "user", "content": QUERY_TRANSLATE_PROMPT.format(question=question)},
                ]).strip()
            return checkpoint.get_or("translation", question, translate)

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            retrieval_query = dict(zip(questions_asked, pool.map(translate_query, questions_asked)))
    raw, labelled, _, retrieved = holdout.build_indexes(corpus, config, api_key, sorted(set(retrieval_query.values())))
    for run_item in runs:
        run_item["retrieval_query"] = retrieval_query[run_item["question"]]
        run_item.update(contexts_for(run_item["retrieval_query"], raw, labelled, retrieved))
    methods = Methods(metered, config, model)

    def run(task):
        name, sample = task
        metered.scope.name = name
        result = METHODS[name](methods, sample)
        from_document_index = name in DOCUMENT_INDEX
        return {
            "method": name, "repeat": sample["repeat"], "question": sample["question"], "gold": sample["gold"],
            "language": sample["language"], "group": sample["group"], "retrieval_query": sample["retrieval_query"],
            "sources": sample["doc_sources" if from_document_index else "sources"],
            "chunk_ids": sample["doc_ids" if from_document_index else "chunk_ids"],
            **result, "cited": sorted(result["cited"]),
        }

    def run_key(sample):
        return [sample["question"], sample["language"], sample["group"], sample["repeat"]]

    def prepare_saved(sample):
        def answer():
            methods.prepare(sample)
            return sample["unlabelled_answer"]
        sample["unlabelled_answer"] = checkpoint.get_or("unlabelled", run_key(sample), answer)

    def run_saved(task):
        return checkpoint.get_or("record", [task[0], *run_key(task[1])], lambda: run(task))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + re.sub(r"\W+", "-", model)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        if any(name in NEEDS_UNLABELLED for name, _ in tasks):
            list(pool.map(prepare_saved, runs))
        records = list(pool.map(run_saved, tasks))
        with open(os.path.join(OUTPUT, f"generations_{stamp}.json"), "w", encoding="utf-8") as handle:
            json.dump(records, handle, indent=1, ensure_ascii=False)
        judge_abstention(client, records, pool)

    primary = [r for r in records if r["repeat"] == 0]
    rows = {
        language: summarize([r for r in primary if r["language"] == language and r["group"] == "answerable"])
        for language in languages
    }
    near_miss = summarize_near_miss([r for r in primary if r["group"] == "near_miss"])
    stable = stability(records)
    path = os.path.join(OUTPUT, f"run_{stamp}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "corpus_sha256": hashlib.sha256(corpus.encode()).hexdigest(), "model": model,
                "summary": rows, "near_miss": near_miss, "stability": stable, "records": records,
                "usage": holdout.usage, "usage_by_method": metered.usage,
                "runs_by_method": collections.Counter(name for name, _ in tasks), "spent_usd": api_budget.spent(),
                "resumed_results": checkpoint.loaded,  # paid by an earlier process, so absent from spent_usd
            },
            handle, indent=1, ensure_ascii=False,
        )
    checkpoint.remove()

    print(f"{len(items)} questions -> {path}")
    for language, table in rows.items():
        print(f"\n[{language}] {'Method':20}{'Sources':>9}{'Recall':>8}{'Prec.':>8}{'F1':>8}{'NoCite':>8}{'Outside':>9}{'Invalid':>9}{'ParseErr':>10}")
        for name, row in table.items():
            print(
                f"     {name:20}{row['sources']:9.2f}{row['recall']:8.3f}{row['precision']:8.3f}{row['f1']:8.3f}"
                f"{row['no_citation']:8d}{row['outside_retrieved']:9d}{row['invalid']:9d}{row['parse_errors']:10d}"
            )
    if near_miss:
        print(f"\n{'Near-miss':20}{'N':>6}{'NoCite':>9}{'Abstain':>9}")
        for name, row in near_miss.items():
            print(f"{name:20}{row['n']:6d}{row['no_citation']:9.3f}{row['abstained']:9.3f}")
    if stable:
        print(f"\n{'Stability':20}{'Questions':>11}{'Modal':>8}{'SameCite':>10}{'SameText':>10}{'F1 SD':>8}")
        for name, row in stable.items():
            print(
                f"{name:20}{row['questions']:11d}{row['modal_agreement']:8.3f}{row['identical_citations']:10.3f}"
                f"{row['identical_text']:10.3f}{row['f1_sd']:8.3f}"
            )
    print(f"\nspent {api_budget.spent():.2f} USD")
    print({model: dict(counts) for model, counts in holdout.usage.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
