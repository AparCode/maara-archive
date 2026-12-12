"""Evaluate MAARA retrieval quality on the benchmark/cases corpus.

This script uses the repo's existing dense retriever (ChromaDB + Ollama
nomic-embed-text), adds a small pure-Python BM25 lexical baseline, and combines
the two rankings with Reciprocal Rank Fusion (RRF) for a hybrid configuration.

Ground truth: for each entry in benchmark/cases.json, any chunk originating from
that case's buggy_file is considered relevant.

Metrics:
- Recall@5: fraction of queries whose first relevant chunk is ranked <= 5
- MRR: mean reciprocal rank of the first relevant chunk

Requirements:
    pip install -r requirements.txt
    ollama serve
    ollama pull nomic-embed-text

Run from the repository root:
    python benchmark/eval_retrieval.py
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Tuple

from agents.retriever import build_index, extract_functions


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES_DIR = os.path.join(ROOT, "benchmark", "cases")
CASES_JSON = os.path.join(ROOT, "benchmark", "cases.json")
OUTPUT_JSON = os.path.join(ROOT, "benchmark", "retrieval_eval_results.json")

TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?")


@dataclass
class Chunk:
    chunk_id: str
    filename: str
    function_name: str
    text: str


def tokenize(text: str) -> List[str]:
    return [t.lower() for t in TOKEN_RE.findall(text)]


def load_chunks() -> List[Chunk]:
    chunks: List[Chunk] = []

    for filename in sorted(os.listdir(CASES_DIR)):
        if not filename.endswith(".py"):
            continue
        if filename.startswith("test_") or "_tests" in filename:
            continue

        path = os.path.join(CASES_DIR, filename)
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()

        for chunk in extract_functions(source, filename):
            text = f"Function: {chunk['name']}\n{chunk['docstring']}\n{chunk['code']}"
            chunks.append(
                Chunk(
                    chunk_id=f"{filename}::{chunk['name']}",
                    filename=filename,
                    function_name=chunk["name"],
                    text=text,
                )
            )

    return chunks


class BM25:
    def __init__(self, chunks: List[Chunk], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self.docs = [tokenize(c.text) for c in chunks]
        self.lengths = [len(d) for d in self.docs]
        self.avgdl = sum(self.lengths) / max(len(self.lengths), 1)
        self.tfs = [Counter(d) for d in self.docs]

        df = Counter()
        for doc in self.docs:
            df.update(set(doc))
        self.df = df
        self.n = len(self.docs)

    def idf(self, term: str) -> float:
        n_q = self.df.get(term, 0)
        return math.log(1.0 + (self.n - n_q + 0.5) / (n_q + 0.5))

    def score(self, query: str, doc_idx: int) -> float:
        q_terms = tokenize(query)
        tf = self.tfs[doc_idx]
        dl = self.lengths[doc_idx]
        total = 0.0

        for term in q_terms:
            f = tf.get(term, 0)
            if f == 0:
                continue
            denom = f + self.k1 * (1.0 - self.b + self.b * dl / max(self.avgdl, 1e-9))
            total += self.idf(term) * (f * (self.k1 + 1.0) / denom)
        return total

    def rank(self, query: str) -> List[str]:
        scored = [
            (self.score(query, i), self.chunks[i].chunk_id)
            for i in range(len(self.chunks))
        ]
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [chunk_id for _, chunk_id in scored]


def rrf(rankings: List[List[str]], k: int = 60) -> List[str]:
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for idx, chunk_id in enumerate(ranking, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + idx)
    return [chunk_id for chunk_id, _ in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]


def first_relevant_rank(ranking: List[str], expected_filename: str) -> int | None:
    prefix = expected_filename + "::"
    for idx, chunk_id in enumerate(ranking, start=1):
        if chunk_id.startswith(prefix):
            return idx
    return None


def summarize(ranks: List[int | None], k: int = 5) -> Dict[str, float]:
    if not ranks:
        return {f"recall@{k}": 0.0, "mrr": 0.0}

    recall = sum(1 for rank in ranks if rank is not None and rank <= k) / len(ranks)
    mrr = sum((1.0 / rank) if rank else 0.0 for rank in ranks) / len(ranks)
    return {f"recall@{k}": recall, "mrr": mrr}


def main() -> None:
    with open(CASES_JSON, "r", encoding="utf-8") as f:
        cases = json.load(f)

    chunks = load_chunks()
    bm25 = BM25(chunks)

    print(f"Loaded {len(cases)} queries and {len(chunks)} source-code chunks.")
    print("Building MAARA dense index with ChromaDB + nomic-embed-text...")

    collection = build_index(CASES_DIR, collection_name="maara_retrieval_eval")
    n_results = collection.count()

    rows = []
    dense_ranks: List[int | None] = []
    lexical_ranks: List[int | None] = []
    hybrid_ranks: List[int | None] = []

    for case in cases:
        query = case["issue"]
        expected = case["buggy_file"]

        dense_result = collection.query(
            query_texts=[query],
            n_results=n_results,
            include=["metadatas", "documents", "distances"],
        )
        dense_ids = dense_result["ids"][0]

        lexical_ids = bm25.rank(query)
        hybrid_ids = rrf([dense_ids, lexical_ids])

        dense_rank = first_relevant_rank(dense_ids, expected)
        lexical_rank = first_relevant_rank(lexical_ids, expected)
        hybrid_rank = first_relevant_rank(hybrid_ids, expected)

        dense_ranks.append(dense_rank)
        lexical_ranks.append(lexical_rank)
        hybrid_ranks.append(hybrid_rank)

        rows.append(
            {
                "case_id": case["id"],
                "query": query,
                "expected_file": expected,
                "dense_rank": dense_rank,
                "lexical_rank": lexical_rank,
                "hybrid_rank": hybrid_rank,
                "dense_top5": bool(dense_rank and dense_rank <= 5),
                "lexical_top5": bool(lexical_rank and lexical_rank <= 5),
                "hybrid_top5": bool(hybrid_rank and hybrid_rank <= 5),
            }
        )

    metrics = {
        "dense": summarize(dense_ranks),
        "lexical_bm25": summarize(lexical_ranks),
        "hybrid_rrf": summarize(hybrid_ranks),
    }

    print("\nPer-query first relevant rank")
    print("=" * 70)
    print(f"{'Case':<10} {'Dense':>8} {'BM25':>8} {'Hybrid':>8}  Expected")
    print("-" * 70)
    for row in rows:
        def fmt(v):
            return str(v) if v is not None else "MISS"

        print(
            f"{row['case_id']:<10} {fmt(row['dense_rank']):>8} "
            f"{fmt(row['lexical_rank']):>8} {fmt(row['hybrid_rank']):>8}  "
            f"{row['expected_file']}"
        )

    print("\nMetrics")
    print("=" * 70)
    for name, result in metrics.items():
        print(
            f"{name:<16} Recall@5={result['recall@5']:.3f}  "
            f"MRR={result['mrr']:.3f}"
        )

    failures = {
        name: [
            row["case_id"]
            for row in rows
            if not row[f"{key}_top5"]
        ]
        for name, key in [
            ("dense", "dense"),
            ("lexical_bm25", "lexical"),
            ("hybrid_rrf", "hybrid"),
        ]
    }

    output = {
        "corpus": "benchmark/cases source files",
        "ground_truth": "Any chunk from each case's buggy_file is relevant",
        "query_count": len(cases),
        "chunk_count": len(chunks),
        "metrics": metrics,
        "top5_failures": failures,
        "rows": rows,
    }

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    print(f"\nSaved detailed results to {os.path.relpath(OUTPUT_JSON, ROOT)}")


if __name__ == "__main__":
    main()
