"""Evaluate file-level retrieval against user-labeled JSONL; never invent scores."""
import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def retrieval_metrics(ranked_hashes, relevant_hashes, k):
    ranked = list(dict.fromkeys(ranked_hashes))[:k]
    relevant = set(relevant_hashes)
    if not relevant:
        raise ValueError("Recall/MRR/nDCG evaluation requires at least one labeled relevant file")
    hits = [int(h in relevant) for h in ranked]
    recall = sum(hits) / len(relevant)
    mrr = next((1 / (i + 1) for i, hit in enumerate(hits) if hit), 0)
    dcg = sum(hit / math.log2(i + 2) for i, hit in enumerate(hits))
    ideal = sum(1 / math.log2(i + 2) for i in range(min(k, len(relevant))))
    return {"recall": recall, "mrr": mrr, "ndcg": dcg / ideal}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path, help='JSONL rows: {"query":"...", "relevant_hashes":["..."]}')
    parser.add_argument("--mode", choices=["vector", "keyword", "hybrid", "metadata"], default="hybrid")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()
    token = os.environ.get("SMARTNAS_EVAL_TOKEN", "")
    if not token:
        parser.error("Set SMARTNAS_EVAL_TOKEN to a valid user token")
    if not token.startswith("Bearer "):
        token = "Bearer " + token
    if args.k < 1 or args.k > 20:
        parser.error("k must be between 1 and 20")
    rows = [json.loads(line) for line in args.dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows or any(not r.get("query") or not r.get("relevant_hashes") for r in rows):
        parser.error("Dataset must contain questions and nonempty relevant_hashes labels")
    from agent.rag_store import search_rag_chunks
    from agent.keyword_store import search_keyword_chunks
    from agent.retrieval_service import search_documents
    from agent.metadata_store import search_metadata
    from agent.core_client import fetch_all_user_files
    active = {r["hash"] for r in fetch_all_user_files(token)}
    if any(set(r["relevant_hashes"]) - active for r in rows):
        parser.error("Dataset labels contain files not accessible to this user")
    scores, elapsed = [], []
    for row in rows:
        start = time.perf_counter()
        if args.mode == "metadata":
            found = search_metadata([row["query"]], token, args.k)
        else:
            search = {"vector": search_rag_chunks, "keyword": search_keyword_chunks,
                      "hybrid": search_documents}[args.mode]
            found = search(row["query"], token, args.k)
        elapsed.append((time.perf_counter() - start) * 1000)
        scores.append(retrieval_metrics([r["hash"] for r in found["results"] if r["hash"] in active], row["relevant_hashes"], args.k))
    ordered = sorted(elapsed)
    print(json.dumps({"mode": args.mode, "k": args.k, "queries": len(rows),
                      **{name: sum(s[name] for s in scores) / len(scores) for name in scores[0]},
                      "mean_ms": sum(elapsed) / len(elapsed),
                      "p95_ms": ordered[math.ceil(len(ordered) * .95) - 1]}, indent=2))


if __name__ == "__main__":
    main()
