#!/usr/bin/env python3
"""
Held-out provenance evaluation over the synthetic evaluation corpus.

Compares four conditions on a question bank that was not used during development:
  none         document-level index, with all provenance markers removed from context
  document     document-level index, as originally implemented (marker on first chunk)
  labels_only  same retrieved chunks as document, but every chunk shown with its marker
  chunk        production index, where every chunk carries its marker and it is embedded

Primary, prespecified analyses (exact McNemar, alpha 0.05, each tested once):
  P1  citation_correct: document vs none
  P2  citation_correct: chunk vs document
  P3  citation_correct: labels_only vs document (same retrieval, labels shown to the model)
Secondary: gold-source citation, retrieval hit@K, faithfulness non-inferiority
(margin 0.05), abstention on near-miss questions, and citation by query language.

Questions are generated once and cached. Generation, verification and judging use
models different from the answer model. Outputs may quote the corpus and are written
to a folder ignored by git. Nothing under data/ is read or modified.

Usage:
    python scripts/eval_holdout_provenance.py --questions-only
    python scripts/eval_holdout_provenance.py
"""

import argparse
import bisect
import collections
import json
import os
import statistics
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT, "src"))

import test_h3_ragas as base  # noqa: E402

PUBLIC = os.path.join(ROOT, "experiments", "public_release")
CORPUS = os.path.join(PUBLIC, "FICTIONAL_TEST_CORPUS_not_clinical_guidance.txt")
OUTPUT = os.path.join(PUBLIC, "results")
CHECKPOINTS = os.path.join(ROOT, "experiments", "synthetic_corpus", "h4_final")
QUESTION_BANK = os.path.join(PUBLIC, "questions.json")

QUESTION_MODEL = "gpt-4.1-2025-04-14"
JUDGE_MODEL = "gpt-4.1-mini-2025-04-14"
ANSWERABLE_PER_SOURCE = 4
ANSWERABLE_DATABASE = 8
NEAR_MISS_PER_SOURCE = 2
MAX_DEV_SIMILARITY = 0.90
LANGUAGES = {"es": "Spanish", "pt": "Portuguese", "fr": "French"}
MIN_SUPPORT = base.MIN_SUPPORT
MARGIN = base.NON_INFERIORITY_MARGIN
ALPHA = base.ALPHA
WORKERS = 16
CONDITIONS = ("none", "document", "labels_only", "chunk")

GENERATE_PROMPT = (
    "Document:\n{text}\n\n"
    "Write {n} distinct questions a health-sciences student could ask that are fully answered by "
    "this document, and {m} near-miss questions on the same topic that sound answerable but whose "
    "answer is NOT stated anywhere in this document. Do not mention the document's title or filename. "
    'Return JSON: {{"answerable": ["..."], "near_miss": ["..."]}}.'
)
CONTAINS_PROMPT = (
    "Text:\n{text}\n\nQuestion: {question}\n\n"
    "Does the text above contain the information needed to answer the question? "
    "Reply with exactly one word: YES or NO."
)
TRANSLATE_PROMPT = (
    "Translate this question into {language}, keeping medical terms accurate. "
    'Return JSON: {{"translation": "..."}}.\n\nQuestion: {question}'
)

usage = collections.defaultdict(lambda: collections.Counter())
usage_lock = threading.Lock()


def chat(client, model, messages, json_mode=False):
    kwargs = {"response_format": {"type": "json_object"}} if json_mode else {}
    for attempt in range(6):
        try:
            response = client.chat.completions.create(
                model=model, temperature=0, messages=messages, **kwargs
            )
            break
        except Exception:
            if attempt == 5:
                raise
            import time
            time.sleep(2 ** attempt)
    details = response.usage.prompt_tokens_details
    with usage_lock:
        usage[model]["input"] += response.usage.prompt_tokens
        usage[model]["cached"] += (details.cached_tokens or 0) if details else 0
        usage[model]["output"] += response.usage.completion_tokens
        usage[model]["calls"] += 1
    return response.choices[0].message.content


def ask_json(client, model, prompt, key):
    for _ in range(4):
        raw = chat(client, model, [{"role": "user", "content": prompt}], json_mode=True)
        try:
            return json.loads(raw)[key]
        except (json.JSONDecodeError, KeyError):
            continue
    raise RuntimeError(f"No valid '{key}' after retries")


def yes(client, model, prompt):
    return chat(client, model, [{"role": "user", "content": prompt}]).strip().upper().startswith("YES")


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b)) / (sum(x * x for x in a) * sum(y * y for y in b)) ** 0.5


def build_question_bank(client, corpus, sources, db_text):
    documents = [(name, text, ANSWERABLE_PER_SOURCE, NEAR_MISS_PER_SOURCE) for name, text in sources.items()]
    documents.append(("data base", db_text, ANSWERABLE_DATABASE, NEAR_MISS_PER_SOURCE))

    def generate(document):
        name, text, n, m = document
        prompt = GENERATE_PROMPT.format(text=text, n=n, m=m)
        raw = chat(client, QUESTION_MODEL, [{"role": "user", "content": prompt}], json_mode=True)
        parsed = json.loads(raw)
        return name, text, parsed.get("answerable", []), parsed.get("near_miss", [])

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        generated = list(pool.map(generate, documents))
        answerable = [(q, name, text) for name, text, qs, _ in generated for q in qs]
        near_miss = [(q, name) for name, _, _, qs in generated for q in qs]

        # An answerable question must be answered by its gold source.
        kept_answerable = [
            item for item, ok in zip(answerable, pool.map(
                lambda item: yes(client, QUESTION_MODEL, CONTAINS_PROMPT.format(text=item[2], question=item[0])),
                answerable,
            )) if ok
        ]
        # A near-miss question must not be answered anywhere in the corpus.
        kept_near_miss = [
            item for item, covered in zip(near_miss, pool.map(
                lambda item: yes(client, QUESTION_MODEL, CONTAINS_PROMPT.format(text=corpus, question=item[0])),
                near_miss,
            )) if not covered
        ]

    embeddings = client.embeddings.create(
        model="text-embedding-3-small",
        input=base.ANSWERABLE + [q for q, _, _ in kept_answerable],
    ).data
    dev, candidates = embeddings[:len(base.ANSWERABLE)], embeddings[len(base.ANSWERABLE):]
    held_out = [
        item for item, vector in zip(kept_answerable, candidates)
        if max(cosine(vector.embedding, d.embedding) for d in dev) <= MAX_DEV_SIMILARITY
    ]

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        translated = {}
        for code, language in LANGUAGES.items():
            translated[code] = list(pool.map(
                lambda item: ask_json(
                    client, QUESTION_MODEL,
                    TRANSLATE_PROMPT.format(language=language, question=item[0]), "translation",
                ),
                held_out,
            ))

    bank = {
        "answerable": [
            {"question": q, "gold": name, **{code: translated[code][i] for code in LANGUAGES}}
            for i, (q, name, _) in enumerate(held_out)
        ],
        "near_miss": [{"question": q, "topic_source": name} for q, name in kept_near_miss],
        "funnel": {
            "generated_answerable": len(answerable), "verified_answerable": len(kept_answerable),
            "after_development_overlap_filter": len(held_out),
            "generated_near_miss": len(near_miss), "verified_near_miss": len(kept_near_miss),
        },
    }
    os.makedirs(OUTPUT, exist_ok=True)
    with open(QUESTION_BANK, "w", encoding="utf-8") as handle:
        json.dump(bank, handle, indent=1, ensure_ascii=False)
    return bank


def chunk_spans(corpus, raw_chunks):
    spans = []
    cursor = 0
    for chunk in raw_chunks:
        start = corpus.find(chunk, cursor)
        spans.append((start, start + len(chunk)))
        if start != -1:
            cursor = start + 1
    return spans


def source_map(corpus):
    from utils.vector_processor import _PROVENANCE_MARKER_RE
    markers = list(_PROVENANCE_MARKER_RE.finditer(corpus))
    positions = [m.start() for m in markers]
    names = []
    for marker in markers:
        text = marker.group(0)
        names.append("data base" if text.startswith("[DB") else text[len("--- SOURCE: "):-len(" ---")].strip().lower())

    def covering(start, end):
        first = max(bisect.bisect_right(positions, start) - 1, 0)
        last = bisect.bisect_left(positions, end)
        return set(names[first:last])

    return covering


def build_indexes(corpus, config, api_key, queries):
    import chromadb
    from chromadb.utils import embedding_functions
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    from utils.vector_processor import attach_chunk_provenance

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=config["embeddings"]["max_chunk_size"],
        chunk_overlap=config["embeddings"]["chunk_overlap"],
        separators=["\n--- SOURCE: ", "\n[DB | ", "\n\n", "\n", " ", ""],
    )
    raw = splitter.split_text(corpus)
    labelled = attach_chunk_provenance(corpus, raw)
    covering = source_map(corpus)
    chunk_sources = [covering(*span) for span in chunk_spans(corpus, raw)]

    embedder = embedding_functions.OpenAIEmbeddingFunction(
        api_key=api_key, model_name=config["embeddings"]["embedding_model"]
    )
    client = chromadb.EphemeralClient()
    top_k = config["embeddings"]["top_k"]
    retrieved = {}
    for name, chunks in (("document", raw), ("chunk", labelled)):
        collection = client.create_collection(name=f"holdout_{name}", embedding_function=embedder)
        for i in range(0, len(chunks), 150):
            collection.add(documents=chunks[i:i + 150], ids=[str(j) for j in range(i, i + len(chunks[i:i + 150]))])
        results = collection.query(query_texts=queries, n_results=top_k)
        retrieved[name] = {
            query: [int(i) for i in ids] for query, ids in zip(queries, results["ids"])
        }
    return raw, labelled, chunk_sources, retrieved


def answer(client, config, sample):
    return chat(client, config["ai"]["model"], [
        {"role": "system", "content": config["ai"]["system_prompt"]},
        {"role": "user", "content": "RETRIEVED CONTEXT:\n" + "\n\n".join(sample["contexts"])
            + f"\n\nQUESTION: {sample['question']}"},
    ])


def claim_supported(client, claim, context):
    return yes(client, JUDGE_MODEL, base.VERIFY_PROMPT.format(context=context, claim=claim))


def support(client, claims, context):
    return sum(claim_supported(client, claim, context) for claim in claims) / len(claims)


def evaluate(client, sample, sources, db_text):
    response = sample["answer"]
    abstains = bool(ask_json(
        client, JUDGE_MODEL, base.ABSTAIN_PROMPT.format(question=sample["question"], answer=response), "abstains"
    ))
    labels = base.cited_labels(response)
    resolved = [l for l in labels if l in sources or l in base.DB_LABELS]
    gold = sample.get("gold")
    record = {
        **sample,
        "abstains": abstains,
        "labels": labels,
        "cited": bool(labels),
        "unresolved": any(l not in sources and l not in base.DB_LABELS for l in labels),
        "default_db": bool(labels) and all(l in base.DB_LABELS for l in labels),
        "gold_cited": bool(gold) and (
            any(l in base.DB_LABELS for l in labels) if gold == "data base" else gold in labels
        ),
        "faithfulness": None,
        "cited_support": None,
        "citation_correct": False,
        "claims": [],
    }
    if sample["set"] != "answerable" or sample["language"] != "en" or abstains:
        return record

    claims = ask_json(client, JUDGE_MODEL, base.EXTRACT_PROMPT.format(answer=response), "claims")
    claims = [c for c in claims if isinstance(c, str) and c.strip()]
    record["claims"] = claims
    if claims:
        record["faithfulness"] = support(client, claims, "\n\n".join(sample["contexts"]))
        if resolved:
            cited_text = "\n\n".join(
                db_text if l in base.DB_LABELS else sources[l] for l in sorted(set(resolved))
            )
            record["cited_support"] = support(client, claims, cited_text)
            record["citation_correct"] = record["cited_support"] >= MIN_SUPPORT
    return record


def pct(records, field):
    return statistics.fmean(float(r[field]) for r in records) if records else None


def avg(values):
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


def paired(records, a, b, field):
    index = {(r["condition"], r["question"]): r for r in records}
    questions = sorted({r["question"] for r in records})
    pairs = [(index[a, q][field], index[b, q][field]) for q in questions]
    only_a = sum(1 for x, y in pairs if x and not y)
    only_b = sum(1 for x, y in pairs if y and not x)
    diffs = [float(x) - float(y) for x, y in pairs]
    return {
        "n": len(pairs), "first": pct_pairs(pairs, 0), "second": pct_pairs(pairs, 1),
        "only_first": only_a, "only_second": only_b,
        "p": base.mcnemar_exact(only_a, only_b),
        "mean_diff": statistics.fmean(diffs), "ci95": base.bootstrap_ci(diffs),
    }


def pct_pairs(pairs, position):
    return statistics.fmean(float(pair[position]) for pair in pairs)


def non_inferiority(records, a, b):
    index = {(r["condition"], r["question"]): r["faithfulness"] for r in records}
    questions = sorted({r["question"] for r in records})
    diffs = [
        index[a, q] - index[b, q] for q in questions
        if index[a, q] is not None and index[b, q] is not None
    ]
    ci = base.bootstrap_ci(diffs)
    return {"n": len(diffs), "mean_diff": statistics.fmean(diffs), "ci95": ci, "non_inferior": ci[0] > -MARGIN}


def negative_control(client, records, pool):
    rows = [r for r in records if r["condition"] == "chunk" and r["claims"]]
    tasks = [
        (claim, "\n\n".join(row["contexts"]))
        for i, row in enumerate(rows)
        for claim in rows[(i + 7) % len(rows)]["claims"][:3]
    ]
    accepted = sum(pool.map(lambda t: claim_supported(client, *t), tasks))
    return {"foreign_claims": len(tasks), "accepted": accepted, "accept_rate": accepted / len(tasks)}


def main():
    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    parser = argparse.ArgumentParser()
    parser.add_argument("--questions-only", action="store_true")
    parser.add_argument("--generations", help="Judge a saved generations_*.json instead of generating")
    args = parser.parse_args()

    load_dotenv(os.path.join(ROOT, ".env"))
    api_key = os.environ["MODEL_API_KEY"]
    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    with open(CORPUS, encoding="utf-8") as handle:
        corpus = handle.read()
    sources, db_text = base.parse_corpus(corpus)
    client = OpenAI(base_url=config["ai"].get("base_url"), api_key=api_key)

    if os.path.exists(QUESTION_BANK):
        with open(QUESTION_BANK, encoding="utf-8") as handle:
            bank = json.load(handle)
    else:
        bank = build_question_bank(client, corpus, sources, db_text)
    print(json.dumps(bank["funnel"]))
    print(dict(collections.Counter(q["gold"] for q in bank["answerable"]).most_common(3)))
    if args.questions_only:
        print({m: dict(c) for m, c in usage.items()})
        return 0

    queries = (
        [q["question"] for q in bank["answerable"]]
        + [q["question"] for q in bank["near_miss"]]
        + [q[code] for q in bank["answerable"] for code in LANGUAGES]
    )
    raw, labelled, chunk_sources, retrieved = build_indexes(corpus, config, api_key, queries)

    def sample(question, condition, group, language="en", gold=None):
        index = "chunk" if condition == "chunk" else "document"
        ids = retrieved[index][question]
        chunks = [labelled[i] if condition in ("chunk", "labels_only") else raw[i] for i in ids]
        if condition == "none":
            chunks = [base.strip_provenance(c) for c in chunks]
        return {
            "condition": condition, "set": group, "language": language, "question": question,
            "gold": gold, "contexts": chunks,
            "hit": bool(gold) and any(gold in chunk_sources[i] for i in ids),
        }

    samples = []
    for condition in CONDITIONS:
        samples += [sample(q["question"], condition, "answerable", gold=q["gold"]) for q in bank["answerable"]]
        samples += [sample(q["question"], condition, "near_miss") for q in bank["near_miss"]]
    for code in LANGUAGES:
        samples += [sample(q[code], "chunk", "answerable", language=code, gold=q["gold"]) for q in bank["answerable"]]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        if args.generations:
            with open(args.generations, encoding="utf-8") as handle:
                saved = json.load(handle)
            key = lambda s: (s["condition"], s["set"], s["language"], s["question"])  # noqa: E731
            if [key(s) for s in saved] != [key(s) for s in samples]:
                print("Saved generations do not match this design", file=sys.stderr)
                return 2
            samples = saved  # each answer is judged against the contexts it was generated from
        else:
            for s, text in zip(samples, pool.map(lambda s: answer(client, config, s), samples)):
                s["answer"] = text
            os.makedirs(CHECKPOINTS, exist_ok=True)
            with open(os.path.join(CHECKPOINTS, f"generations_{stamp}.json"), "w", encoding="utf-8") as handle:
                json.dump(samples, handle, indent=1, ensure_ascii=False)
        print(f"Have {len(samples)} answers; judging...", flush=True)
        records = list(pool.map(lambda s: evaluate(client, s, sources, db_text), samples))
        control = negative_control(client, records, pool)

    answerable = [r for r in records if r["set"] == "answerable" and r["language"] == "en"]
    near_miss = [r for r in records if r["set"] == "near_miss"]
    result = {
        "timestamp": stamp, "funnel": bank["funnel"], "chunks": len(raw),
        "models": {"answer": config["ai"]["model"], "judge": JUDGE_MODEL, "questions": QUESTION_MODEL},
        "by_condition": {
            c: {
                "n": len([r for r in answerable if r["condition"] == c]),
                "citation_correct": pct([r for r in answerable if r["condition"] == c], "citation_correct"),
                "gold_cited": pct([r for r in answerable if r["condition"] == c], "gold_cited"),
                "retrieval_hit": pct([r for r in answerable if r["condition"] == c], "hit"),
                "unresolved": pct([r for r in answerable if r["condition"] == c], "unresolved"),
                "default_db": pct([r for r in answerable if r["condition"] == c], "default_db"),
                "false_abstention": pct([r for r in answerable if r["condition"] == c], "abstains"),
                "faithfulness": avg([r["faithfulness"] for r in answerable if r["condition"] == c]),
                "near_miss_abstention": pct([r for r in near_miss if r["condition"] == c], "abstains"),
            } for c in CONDITIONS
        },
        "P1_document_vs_none": paired(answerable, "document", "none", "citation_correct"),
        "P2_chunk_vs_document": paired(answerable, "chunk", "document", "citation_correct"),
        "P3_labels_only_vs_document": paired(answerable, "labels_only", "document", "citation_correct"),
        "secondary": {
            "chunk_vs_none_citation_correct": paired(answerable, "chunk", "none", "citation_correct"),
            "gold_document_vs_none": paired(answerable, "document", "none", "gold_cited"),
            "gold_chunk_vs_document": paired(answerable, "chunk", "document", "gold_cited"),
            "gold_labels_only_vs_document": paired(answerable, "labels_only", "document", "gold_cited"),
            "chunk_vs_labels_only_citation_correct": paired(answerable, "chunk", "labels_only", "citation_correct"),
            "retrieval_chunk_vs_document": paired(answerable, "chunk", "document", "hit"),
            "faithfulness_labels_only_vs_none": non_inferiority(answerable, "labels_only", "none"),
            "faithfulness_chunk_vs_none": non_inferiority(answerable, "chunk", "none"),
        },
        "by_language_chunk": {
            lang: {
                "gold_cited": pct([r for r in records if r["condition"] == "chunk" and r["set"] == "answerable" and r["language"] == lang], "gold_cited"),
                "retrieval_hit": pct([r for r in records if r["condition"] == "chunk" and r["set"] == "answerable" and r["language"] == lang], "hit"),
                "false_abstention": pct([r for r in records if r["condition"] == "chunk" and r["set"] == "answerable" and r["language"] == lang], "abstains"),
            } for lang in ("en", *LANGUAGES)
        },
        "judge_negative_control": control,
        "usage": {m: dict(c) for m, c in usage.items()},
    }
    with open(os.path.join(OUTPUT, f"records_{stamp}.json"), "w", encoding="utf-8") as handle:
        json.dump(records, handle, indent=1, ensure_ascii=False)
    with open(os.path.join(OUTPUT, f"summary_{stamp}.json"), "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, default=list)
    print(json.dumps(result, indent=2, default=list))
    return 0


if __name__ == "__main__":
    sys.exit(main())
