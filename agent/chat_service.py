"""Shared pipeline for JSON and SSE endpoints."""
from .config import RAG_TOP_K, RAG_CANDIDATES, RAG_CONTEXT_CHARS
from .metadata_store import search_metadata
from .query_planner import plan_query
from .rag_pipeline import grounded_answer, rerank
from .retrieval_service import RetrievalFilters, search_documents


def answer_question(question, token, history=None, file_hash=None):
    plan = plan_query(question, history, route="rag" if file_hash else None)
    if plan["route"] == "catalog":
        search = search_metadata(plan["queries"], token, RAG_CANDIDATES, list_all=plan["list_all"])
        evidence = search["results"]
        ranking = {"status": "catalog_listing"}
        if not plan["list_all"]:
            exact = [r for r in evidence if r.get("source") == "exact"]
            others, ranking = rerank(plan["query"], [r for r in evidence if r not in exact], RAG_TOP_K)
            evidence = (exact + others)[:RAG_TOP_K]
        if evidence:
            limit = max(1, RAG_CONTEXT_CHARS // len(evidence))
            evidence = [{**r, "text": r["text"][:limit]} for r in evidence]
        result = grounded_answer(plan["query"], evidence, catalog=True, total_files=search["total_files"],
                                 truncated=search["truncated"])
        diagnostics = {"ranking": ranking, "vector_error": search["vector_error"],
                       "total_files": search["total_files"], "truncated": search["truncated"]}
    else:
        search = search_documents(plan["query"], token, RAG_TOP_K,
                                  filters=RetrievalFilters(file_hash=file_hash),
                                  queries=plan["queries"], hyde=plan["hyde"])
        result = grounded_answer(plan["query"], search["results"])
        diagnostics = {"retrieval": search["retrieval"], "ranking": search["ranking"]}
    return {"status": "success", "mode": plan["route"], "response": result["answer"],
            "sources": result["sources"], "grounding": result["grounding"],
            "pipeline": {"plan": plan, **diagnostics}}
