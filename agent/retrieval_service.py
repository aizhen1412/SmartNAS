from dataclasses import dataclass
from typing import Any, Dict, Optional

from .config import RAG_TOP_K, RAG_CANDIDATES
from .core_client import fetch_all_user_files
from .rag_pipeline import rerank, expand_and_compress
from .keyword_store import search_keyword_chunks
from .rag_store import search_rag_chunks
from .ranker import merge_retrieval_results, rank_chunk_results


@dataclass(frozen=True)
class RetrievalFilters:
    file_hash: Optional[str] = None
    directory: Optional[str] = None


def search_documents(
    query: str,
    token: str,
    top_k: int = RAG_TOP_K,
    filters: Optional[RetrievalFilters] = None,
    queries=None,
    hyde=None,
) -> Dict[str, Any]:
    filters = filters or RetrievalFilters()
    top_k = max(1, min(top_k, 20))
    recall_k = max(top_k, RAG_CANDIDATES)
    try:
        vector_search = search_rag_chunks(
            query,
            token,
            recall_k,
            file_hash=filters.file_hash,
            directory=filters.directory,
        )
    except Exception as exc:
        vector_search = {"available": False, "results": [], "reason": str(exc)}
    try:
        keyword_search = search_keyword_chunks(
            query,
            token,
            recall_k,
            file_hash=filters.file_hash,
            directory=filters.directory,
        )
    except Exception as exc:
        keyword_search = {"available": False, "results": [], "reason": str(exc)}
    lanes = [vector_search.get("results", []), keyword_search.get("results", [])]
    for variant in list(dict.fromkeys(queries or []))[:4]:
        if variant == query:
            continue
        for search in (search_rag_chunks, search_keyword_chunks):
            try:
                lanes.append(search(variant, token, recall_k, file_hash=filters.file_hash,
                                    directory=filters.directory).get("results", []))
            except Exception:
                pass
    if hyde:
        try:
            lanes.append(search_rag_chunks(hyde, token, recall_k, file_hash=filters.file_hash,
                                          directory=filters.directory).get("results", []))
        except Exception:
            pass
    results = merge_retrieval_results(*lanes)
    # Revalidate every lane, including stale keyword hits, against Core.
    active = {f["hash"]: f for f in fetch_all_user_files(token) if f.get("hash")}
    results = [{**r, "filename": active[r["hash"]].get("name", "")}
               for r in results if r.get("hash") in active
               and (not filters.file_hash or r["hash"] == filters.file_hash)
               and (not filters.directory or (active[r["hash"]].get("directory") or "/") == filters.directory)]
    results = rank_chunk_results(results, recall_k)
    results, ranking = rerank(query, results, top_k)
    results = expand_and_compress(query, results, token)
    return {
        "available": bool(results or vector_search.get("available") or keyword_search.get("available")),
        "results": results,
        "ranking": ranking,
        "reason": None if results else vector_search.get("reason") or keyword_search.get("reason"),
        "retrieval": {
            "vector": {
                "available": vector_search.get("available", False),
                "count": len(vector_search.get("results", [])),
                "reason": vector_search.get("reason"),
            },
            "keyword": {
                "available": keyword_search.get("available", False),
                "count": len(keyword_search.get("results", [])),
                "reason": keyword_search.get("reason"),
            },
        },
    }
