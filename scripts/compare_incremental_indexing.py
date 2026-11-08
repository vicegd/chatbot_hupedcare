#!/usr/bin/env python3
"""
Compare embedding work across reindexing strategies on the same update schedule.

  stateless    embeds the whole corpus on every cycle
  global_hash  the implemented gate: embeds the whole corpus only when its hash changes
  incremental  LangChain's index() with a record manager: embeds only changed chunks

Chunks come from the production build_chunks(). Embeddings are counted, not requested,
so the script makes no API calls. Token counts use the same estimate as H2 (characters / 4).

Usage:
    python scripts/compare_incremental_indexing.py
"""

import argparse
import json
import os
import random
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, os.path.join(ROOT, "src"))

DEFAULT_CORPUS = os.path.join(ROOT, "experiments", "public_release", "FICTIONAL_TEST_CORPUS_not_clinical_guidance.txt")
DEFAULT_CHANGES = (3, 8, 15, 22)
PRICE_PER_MILLION_TOKENS = 0.020
HEADER_RE = re.compile(r"^--- SOURCE: .+? ---[ \t]*$", re.M)


def edit_corpus(corpus, rng, scenario, revision):
    """Change one randomly chosen source document and return the new corpus."""
    headers = list(HEADER_RE.finditer(corpus))
    index = rng.randrange(len(headers))
    start = headers[index].end()
    end = headers[index + 1].start() if index + 1 < len(headers) else len(corpus)
    sentence = f"\nRevision note {revision}: this document was updated during the simulated cycle."
    if scenario == "append":
        return corpus[:end].rstrip("\n") + sentence + "\n" + corpus[end:]
    return corpus[:start] + sentence + corpus[start:]


def run(corpus, scenario, cycles, changes, seed):
    from langchain_core.documents import Document
    from langchain_core.embeddings import DeterministicFakeEmbedding
    from langchain_core.indexing import InMemoryRecordManager, index
    from langchain_core.vectorstores import InMemoryVectorStore
    import utils.helper as helper
    from utils.vector_processor import build_chunks, _PROVENANCE_MARKER_RE as MARKER

    class CountingEmbedding(DeterministicFakeEmbedding):
        chars: int = 0
        calls: int = 0

        def embed_documents(self, texts):
            self.chars += sum(len(t) for t in texts)
            self.calls += 1
            return super().embed_documents(texts)

    def documents(text):
        docs = []
        for chunk in build_chunks(text, helper.config):
            marker = MARKER.search(chunk)
            docs.append(Document(page_content=chunk, metadata={"source": marker.group(0) if marker else "corpus"}))
        return docs

    embedding = CountingEmbedding(size=8)
    store = InMemoryVectorStore(embedding)
    records = InMemoryRecordManager(namespace="comparison")
    records.create_schema()
    index(documents(corpus), records, store, cleanup="incremental", source_id_key="source", key_encoder="sha256")

    embedding.chars = 0
    rng = random.Random(seed)
    tally = {"stateless": 0, "global_hash": 0, "incremental": 0}
    runs = {"stateless": 0, "global_hash": 0, "incremental": 0}
    current = corpus
    revision = 0
    for cycle in range(1, cycles + 1):
        changed = cycle in changes
        if changed:
            revision += 1
            current = edit_corpus(current, rng, scenario, revision)
        docs = documents(current)
        size = sum(len(d.page_content) for d in docs)
        tally["stateless"] += size
        runs["stateless"] += 1
        if changed:
            tally["global_hash"] += size
            runs["global_hash"] += 1
        before = embedding.chars
        index(docs, records, store, cleanup="incremental", source_id_key="source", key_encoder="sha256")
        if embedding.chars > before:
            runs["incremental"] += 1
        tally["incremental"] = embedding.chars

    tokens = {name: chars / 4 for name, chars in tally.items()}
    return {
        "scenario": scenario,
        "cycles": cycles,
        "changed_cycles": len(changes),
        "estimated_tokens": tokens,
        "estimated_cost_usd": {n: t * PRICE_PER_MILLION_TOKENS / 1e6 for n, t in tokens.items()},
        "embedding_runs": runs,
        "reduction_vs_stateless": {n: 1 - t / tokens["stateless"] for n, t in tokens.items() if n != "stateless"},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", default=DEFAULT_CORPUS)
    parser.add_argument("--cycles", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    with open(args.corpus, encoding="utf-8") as handle:
        corpus = handle.read()
    results = [run(corpus, s, args.cycles, DEFAULT_CHANGES, args.seed) for s in ("append", "prepend")]
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
