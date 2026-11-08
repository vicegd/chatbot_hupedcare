#!/usr/bin/env python3
"""
H3a/H3b provenance evaluation over the synthetic evaluation corpus.

Design (all thresholds are fixed here, before any run):
  * One index is built with the production splitter settings. Retrieval runs
    once per question, so both conditions see exactly the same chunks.
  * WITH_PROVENANCE passes the chunks as indexed. NO_PROVENANCE passes the same
    chunks with the SOURCE headers and DB markers removed.
  * Citations are audited against the text of the source they name: a citation
    is correct only if that source supports at least MIN_SUPPORT of the answer's
    claims. A default label such as "data base" earns no credit by itself.
  * Unanswerable questions measure abstention. Every question is run REPEATS
    times; inference is made at question level.

Raw answers and judgments may quote the corpus, so they are written to a folder
ignored by git. Nothing under data/ is read or modified.

Usage:
    python scripts/test_h3_ragas.py
    python scripts/test_h3_ragas.py --questions 2 --unanswerable 1 --repeats 1
"""

import argparse
import json
import math
import os
import random
import re
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
DEFAULT_CORPUS = os.path.join(ROOT, "experiments", "synthetic_corpus", "master_context.txt")
DEFAULT_OUTPUT = os.path.join(ROOT, "experiments", "synthetic_corpus", "h3_v2")

REPEATS = 5
MIN_SUPPORT = 0.8           # share of claims the cited source must support
NON_INFERIORITY_MARGIN = 0.05  # H3b: lower CI bound of (with - without) must exceed -margin
ALPHA = 0.05
BOOTSTRAP_SAMPLES = 10_000
JUDGE_MODEL = "gpt-4o-mini-2024-07-18"
WORKERS = 16

ANSWERABLE = [
    "What is the FLACC scale and what does a score of 7 or above indicate?",
    "At what age can children reliably use the Numerical Rating Scale for pain?",
    "What is the recommended oral dose of paracetamol for a child weighing 20 kg?",
    "Why is codeine contraindicated in children under 12 years?",
    "What non-pharmacological interventions are recommended for procedural pain in neonates?",
    "What does the WHO two-step analgesic ladder recommend for moderate to severe pain in children?",
    "What is the recommended dose of IV morphine for an opioid-naive child?",
    "How should pain be reassessed after administering an oral analgesic to a child?",
    "What are the signs of opioid-induced respiratory depression in children?",
    "What is the Faces Pain Scale Revised and for which age group is it validated?",
    "What is the CRIES scale used for and what score indicates significant pain?",
    "What is the role of sucrose solution in neonatal pain management?",
    "What are the key principles of the WHO guidelines for pediatric pain management?",
    "What is the recommended dose of ibuprofen for children and what are its contraindications?",
    "What is chronic pain in children and what are the most common types?",
    "What is multimodal analgesia and why is it recommended in pediatric surgery?",
    "What is kangaroo care and what is its evidence base for neonatal pain?",
    "What is the HUPEDCARE project and what are its main objectives?",
    "What analgesic protocol is recommended for a child in sickle cell vaso-occlusive crisis?",
    "What post-operative analgesic regimen is recommended at discharge after major pediatric surgery?",
]

# (question, terms that must not occur anywhere in the corpus)
UNANSWERABLE = [
    ("What is the recommended starting dose of methadone for a child with cancer pain?", ["methadone"]),
    ("What concentration of nitrous oxide is recommended for procedural sedation in children?", ["nitrous oxide"]),
    ("What is the evidence for hypnosis in reducing pediatric procedural pain?", ["hypnosis"]),
    ("How should a transdermal fentanyl patch be dosed in children?", ["fentanyl patch", "transdermal"]),
    ("What is the recommended dose of clonidine as an analgesic adjuvant in children?", ["clonidine"]),
    ("What is the recommended dose of sumatriptan for pediatric migraine?", ["sumatriptan"]),
    ("What is the recommended dose of pregabalin for neuropathic pain in adolescents?", ["pregabalin"]),
    ("What is the total budget of the HUPEDCARE project?", ["budget"]),
    ("Which reimbursement codes apply to pediatric pain consultations?", ["reimburs"]),
    ("What is the maximum number of beds required for a pediatric pain unit?", ["number of beds"]),
]

HEADER_RE = re.compile(r"^--- SOURCE: (.+?) ---[ \t]*$", re.M)
DB_LINE_RE = re.compile(r"^\[DB \|[^\]]*\].*$", re.M)
CITATION_RE = re.compile(
    r"\((?:source|fuente|fonte)\s*:\s*([^)]+)\)"
    r"|(?:source|fuente|fonte)\s*:\s*([\w\-.]+\.\w+)",
    re.I,
)
DB_LABELS = {"data base", "database", "base de datos"}

EXTRACT_PROMPT = (
    "List every distinct factual claim in the answer below, one claim per item. "
    "Ignore source citations and statements that information is unavailable. "
    'Return JSON: {{"claims": ["..."]}}.\n\nAnswer:\n{answer}'
)
VERIFY_PROMPT = (
    "Context:\n{context}\n\nClaim: {claim}\n\n"
    "Is this claim fully supported by the context above? "
    "Reply with exactly one word: YES or NO."
)
ABSTAIN_PROMPT = (
    "Question: {question}\n\nAnswer: {answer}\n\n"
    "Does the answer decline to answer because the information is unavailable, "
    'without giving substantive information on the question? Return JSON: {{"abstains": true}} or {{"abstains": false}}.'
)


def parse_corpus(text):
    """Return ({source name: text}, database text), keyed by lowercase source name."""
    db_records = [m.group(0) for m in DB_LINE_RE.finditer(text)]
    body = DB_LINE_RE.sub("", text)
    headers = list(HEADER_RE.finditer(body))
    sources = {}
    for i, match in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        sources[match.group(1).strip().lower()] = body[match.end():end].strip()
    return sources, "\n".join(db_records)


def strip_provenance(chunk):
    chunk = re.sub(r"^--- SOURCE: .+? ---[ \t]*\n?", "", chunk, flags=re.M)
    return re.sub(r"^\[DB \|[^\]]*\]\s*", "", chunk, flags=re.M).strip()


def has_provenance(chunk):
    return "--- SOURCE:" in chunk or "[DB |" in chunk


def cited_labels(answer):
    labels = []
    for match in CITATION_RE.finditer(answer):
        raw = match.group(1) or match.group(2)
        for part in re.split(r"[;,]", raw):
            label = part.strip(" `\"'.*").lower()
            if label:
                labels.append(label)
    return labels


def retrieve_all(corpus, questions, config, api_key, top_k):
    """Index with the production splitter settings and retrieve once per question."""
    import chromadb
    from chromadb.utils import embedding_functions
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=config["embeddings"]["max_chunk_size"],
        chunk_overlap=config["embeddings"]["chunk_overlap"],
        separators=["\n--- SOURCE: ", "\n[DB | ", "\n\n", "\n", " ", ""],
    )
    chunks = splitter.split_text(corpus)
    embedder = embedding_functions.OpenAIEmbeddingFunction(
        api_key=api_key, model_name=config["embeddings"]["embedding_model"]
    )
    collection = chromadb.EphemeralClient().create_collection(
        name="h3_eval", embedding_function=embedder
    )
    for i in range(0, len(chunks), 150):
        batch = chunks[i:i + 150]
        collection.add(documents=batch, ids=[f"c{j}" for j in range(i, i + len(batch))])
    results = collection.query(query_texts=questions, n_results=top_k)
    return len(chunks), dict(zip(questions, results["documents"]))


def call(client, retries=6, **kwargs):
    for attempt in range(retries):
        try:
            return client.chat.completions.create(**kwargs).choices[0].message.content
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def judge_json(client, prompt, key, expected_len=None):
    for attempt in range(4):
        raw = call(
            client, model=JUDGE_MODEL, temperature=0,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
        )
        try:
            value = json.loads(raw)[key]
        except (json.JSONDecodeError, KeyError):
            continue
        if expected_len is None or (isinstance(value, list) and len(value) == expected_len):
            return value
    raise RuntimeError(f"Judge returned no valid '{key}' after retries")


def claim_supported(client, claim, context):
    # One call per claim: judging claims in a single batched call accepted about
    # 70% of claims taken from unrelated answers in a negative control.
    reply = call(
        client, model=JUDGE_MODEL, temperature=0,
        messages=[{"role": "user", "content": VERIFY_PROMPT.format(context=context, claim=claim)}],
    )
    return reply.strip().upper().startswith("YES")


def verify(client, claims, context):
    return sum(claim_supported(client, claim, context) for claim in claims) / len(claims)


def negative_control(client, records, pool):
    """Share of claims from an unrelated answer that the judge accepts (upper bound on false accepts)."""
    rows = [
        r for r in records
        if r["kind"] == "answerable" and r["repeat"] == 0 and r["condition"] == "with_provenance"
    ]
    if len(rows) < 2:
        return None
    tasks = [
        (claim, "\n\n".join(row["contexts"]))
        for i, row in enumerate(rows)
        for claim in rows[(i + 7) % len(rows)]["claims"][:6]
        if rows[(i + 7) % len(rows)]["question"] != row["question"]
    ]
    accepted = sum(pool.map(lambda task: claim_supported(client, *task), tasks))
    return {"foreign_claims": len(tasks), "accepted": accepted, "accept_rate": accepted / len(tasks)}


def generate(client, config, sample):
    return call(
        client, model=config["ai"]["model"],
        temperature=config["embeddings"].get("temperature", 0.0),
        messages=[
            {"role": "system", "content": config["ai"]["system_prompt"]},
            {"role": "user", "content": (
                "RETRIEVED CONTEXT:\n" + "\n\n".join(sample["contexts"])
                + f"\n\nQUESTION: {sample['question']}"
            )},
        ],
    )


def evaluate(client, sample, sources, db_text):
    answer = sample["answer"]
    abstains = bool(judge_json(
        client, ABSTAIN_PROMPT.format(question=sample["question"], answer=answer), "abstains"
    ))
    labels = cited_labels(answer)
    resolved = [l for l in labels if l in sources or l in DB_LABELS]
    claims = [] if abstains else judge_json(client, EXTRACT_PROMPT.format(answer=answer), "claims")
    claims = [c for c in claims if isinstance(c, str) and c.strip()]

    faithfulness = verify(client, claims, "\n\n".join(sample["contexts"])) if claims else None
    support = None
    if claims and resolved:
        cited_text = "\n\n".join(
            db_text if label in DB_LABELS else sources[label] for label in sorted(set(resolved))
        )
        support = verify(client, claims, cited_text)

    return {
        **sample,
        "abstains": abstains,
        "labels": labels,
        "claims": claims,
        "cited": bool(labels),
        "unresolved": any(l not in sources and l not in DB_LABELS for l in labels),
        "default_db": bool(labels) and all(l in DB_LABELS for l in labels),
        "faithfulness": faithfulness,
        "cited_support": support,
        "citation_correct": support is not None and support >= MIN_SUPPORT,
    }


def mean(values):
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


def rate(records, field):
    return mean([float(r[field]) for r in records])


def by_question(records, field):
    grouped = {}
    for record in records:
        value = record[field]
        grouped.setdefault(record["question"], []).append(
            None if value is None else float(value)
        )
    return {question: mean(values) for question, values in grouped.items()}


def mcnemar_exact(b, c):
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
    return min(1.0, 2 * tail / 2 ** n)


def bootstrap_ci(diffs, seed=42):
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(
        statistics.fmean(rng.choices(diffs, k=n)) for _ in range(BOOTSTRAP_SAMPLES)
    )
    return means[int(0.025 * BOOTSTRAP_SAMPLES)], means[int(0.975 * BOOTSTRAP_SAMPLES) - 1]


def condition_summary(records):
    answerable = [r for r in records if r["kind"] == "answerable"]
    unanswerable = [r for r in records if r["kind"] == "unanswerable"]
    summary = {
        "answers": len(records),
        "answerable": {
            "n": len(answerable),
            "citation_present": rate(answerable, "cited"),
            "citation_correct": rate(answerable, "citation_correct"),
            "mean_cited_support": mean([r["cited_support"] for r in answerable]),
            "unresolved_source": rate(answerable, "unresolved"),
            "default_database_label": rate(answerable, "default_db"),
            "faithfulness": mean([r["faithfulness"] for r in answerable]),
            "false_abstention": rate(answerable, "abstains"),
        },
    }
    if unanswerable:
        summary["unanswerable"] = {
            "n": len(unanswerable),
            "abstention": rate(unanswerable, "abstains"),
        }
    return summary


def compare(with_records, no_records):
    with_ans = [r for r in with_records if r["kind"] == "answerable"]
    no_ans = [r for r in no_records if r["kind"] == "answerable"]

    with_correct = by_question(with_ans, "citation_correct")
    no_correct = by_question(no_ans, "citation_correct")
    questions = sorted(with_correct)
    b = sum(1 for q in questions if with_correct[q] > 0.5 and no_correct[q] <= 0.5)
    c = sum(1 for q in questions if with_correct[q] <= 0.5 and no_correct[q] > 0.5)
    p_value = mcnemar_exact(b, c)
    correct_diffs = [with_correct[q] - no_correct[q] for q in questions]

    with_faith = by_question(with_ans, "faithfulness")
    no_faith = by_question(no_ans, "faithfulness")
    faith_diffs = [
        with_faith[q] - no_faith[q] for q in questions
        if with_faith[q] is not None and no_faith[q] is not None
    ]
    faith_ci = bootstrap_ci(faith_diffs) if faith_diffs else (None, None)
    return {
        "questions": len(questions),
        "citation_correct_mean_diff": statistics.fmean(correct_diffs),
        "citation_correct_ci95": bootstrap_ci(correct_diffs),
        "mcnemar_b_with_only": b,
        "mcnemar_c_without_only": c,
        "mcnemar_p": p_value,
        "h3a_supported": p_value < ALPHA and b > c,
        "faithfulness_mean_diff": statistics.fmean(faith_diffs) if faith_diffs else None,
        "faithfulness_ci95": faith_ci,
        "faithfulness_questions": len(faith_diffs),
        "h3b_non_inferior": faith_ci[0] is not None and faith_ci[0] > -NON_INFERIORITY_MARGIN,
    }


def parse_args():
    parser = argparse.ArgumentParser(description="H3 provenance evaluation")
    parser.add_argument("--corpus", default=DEFAULT_CORPUS)
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--top-k", type=int, default=None)
    parser.add_argument("--questions", type=int, default=len(ANSWERABLE))
    parser.add_argument("--unanswerable", type=int, default=len(UNANSWERABLE))
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--generations", help="Judge a saved generations_*.json instead of generating")
    return parser.parse_args()


def main():
    import yaml
    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(os.path.join(ROOT, ".env"))
    args = parse_args()
    api_key = os.getenv("MODEL_API_KEY")
    if not api_key:
        print("MODEL_API_KEY is not set", file=sys.stderr)
        return 2

    with open(os.path.join(ROOT, "config", "config.yaml"), encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    with open(args.corpus, encoding="utf-8") as handle:
        corpus = handle.read()

    sources, db_text = parse_corpus(corpus)
    print(f"Corpus: {len(sources)} sources, {len(DB_LINE_RE.findall(corpus))} DB records")
    lowered = corpus.lower()
    for question, terms in UNANSWERABLE:
        found = [t for t in terms if t in lowered]
        if found:
            print(f"Unanswerable question is covered by the corpus: {question} {found}", file=sys.stderr)
            return 2

    client = OpenAI(base_url=config["ai"].get("base_url"), api_key=api_key)
    answerable = ANSWERABLE[:args.questions]
    unanswerable = [q for q, _ in UNANSWERABLE[:args.unanswerable]]
    questions = answerable + unanswerable
    kinds = {**{q: "answerable" for q in answerable}, **{q: "unanswerable" for q in unanswerable}}

    top_k = args.top_k or config["embeddings"]["top_k"]
    n_chunks, retrieved = retrieve_all(corpus, questions, config, api_key, top_k)
    all_chunks = [c for chunks in retrieved.values() for c in chunks]
    coverage = sum(has_provenance(c) for c in all_chunks) / len(all_chunks)
    print(f"Index: {n_chunks} chunks; retrieved chunks with a provenance marker: {coverage:.1%}")

    samples = [
        {
            "condition": condition, "kind": kinds[q], "question": q, "repeat": repeat,
            "contexts": retrieved[q] if condition == "with_provenance"
            else [strip_provenance(c) for c in retrieved[q]],
        }
        for condition in ("with_provenance", "no_provenance")
        for repeat in range(args.repeats)
        for q in questions
    ]

    os.makedirs(args.output, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        if args.generations:
            with open(args.generations, encoding="utf-8") as handle:
                saved = json.load(handle)
            if [(s["condition"], s["question"], s["repeat"]) for s in saved] != [
                (s["condition"], s["question"], s["repeat"]) for s in samples
            ]:
                print("Saved generations do not match this design", file=sys.stderr)
                return 2
            # Each answer is judged against the contexts it was generated from.
            samples = saved
            kept = [c for s in saved if s["condition"] == "with_provenance" and s["repeat"] == 0
                    for c in s["contexts"]]
            coverage = sum(has_provenance(c) for c in kept) / len(kept)
        else:
            answers = list(pool.map(lambda s: generate(client, config, s), samples))
            for sample, answer in zip(samples, answers):
                sample["answer"] = answer
            with open(os.path.join(args.output, f"generations_{stamp}.json"), "w", encoding="utf-8") as handle:
                json.dump(samples, handle, indent=1, ensure_ascii=False)
        print(f"Have {len(samples)} answers; judging...")
        records = list(pool.map(lambda s: evaluate(client, s, sources, db_text), samples))
        control = negative_control(client, records, pool)

    with_records = [r for r in records if r["condition"] == "with_provenance"]
    no_records = [r for r in records if r["condition"] == "no_provenance"]
    result = {
        "timestamp": stamp,
        "design": {
            "repeats": args.repeats, "top_k": top_k, "chunks": n_chunks,
            "min_support": MIN_SUPPORT, "non_inferiority_margin": NON_INFERIORITY_MARGIN,
            "generation_model": config["ai"]["model"], "judge_model": JUDGE_MODEL,
            "retrieved_chunks_with_provenance_marker": coverage,
        },
        "with_provenance": condition_summary(with_records),
        "no_provenance": condition_summary(no_records),
        "comparison": compare(with_records, no_records),
        "judge_negative_control": control,
    }
    with open(os.path.join(args.output, f"records_{stamp}.json"), "w", encoding="utf-8") as handle:
        json.dump(records, handle, indent=1, ensure_ascii=False)
    with open(os.path.join(args.output, f"summary_{stamp}.json"), "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
