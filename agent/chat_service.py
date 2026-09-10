"""Shared pipeline for JSON and SSE endpoints."""
import re
from .core_client import fetch_all_user_files
from .config import RAG_TOP_K, RAG_CANDIDATES, RAG_CONTEXT_CHARS
from .metadata_store import search_metadata
from .query_planner import plan_query
from .rag_pipeline import grounded_answer, rerank
from .retrieval_service import RetrievalFilters, search_documents


def catalog_answer(evidence, total, truncated=False, listing=False):
    sources = [{**item, "source_id": i + 1} for i, item in enumerate(evidence)]
    lines = [f"{item.get('filename', '')}（{item.get('directory') or '/'}）[来源 {i + 1}]"
             for i, item in enumerate(evidence)]
    prefix = f"当前共 {total} 个文件。" if listing else "找到以下文件："
    if truncated:
        prefix += f"这里显示前 {len(evidence)} 个。"
    return {"status": "success", "mode": "catalog", "response": prefix + "\n" + "\n".join(lines),
            "sources": sources, "grounding": {"status": "core_verified"},
            "pipeline": {"fast_path": True, "total_files": total, "truncated": truncated}}


def simple_catalog(question, token):
    question = question.strip()
    listing = bool(re.fullmatch(r"(?:列出(?:所有|全部)?文件|有哪些文件|list all files|show files)[？?。！!]*", question, re.I))
    directory_match = re.fullmatch(r"列出\s*(/[^\n]*?)\s*(?:目录下的|下的|的)?文件[？?。]*", question)
    directory = directory_match.group(1).rstrip('/') or '/' if directory_match else None
    listing = listing or directory is not None
    target_match = re.fullmatch(r"(?:查找|找一下|找|有没有|是否有)\s*(.+?)(?:[？?]|吗[？?]?)?", question)
    target = target_match.group(1).strip(' \"“”《》') if target_match else question
    looks_like_filename = bool(re.fullmatch(r"[^/\\\n]+\.[A-Za-z0-9]{1,12}", target))
    if not listing and not looks_like_filename:
        return None
    files = fetch_all_user_files(token)
    selected = [f for f in files if f.get('hash') and (not directory or (f.get('directory') or '/') == directory)
                and (listing or f.get('name', '').casefold() == target.casefold())]
    if not selected and not listing:
        return None  # No exact match is not proof that no related file exists.
    evidence = [{"hash": f['hash'], "filename": f.get('name', ''), "directory": f.get('directory') or '/',
                 "text": f.get('name', ''), "source": "catalog" if listing else "exact", "chunk_index": -1}
                for f in selected[:RAG_CANDIDATES]]
    return catalog_answer(evidence, len(selected), len(selected) > len(evidence), listing)


def answer_question(question, token, history=None, file_hash=None):
    if not file_hash:
        fast = simple_catalog(question, token)
        if fast is not None:
            return fast
    plan = plan_query(question, history, route="rag" if file_hash else None)
    if plan["route"] == "catalog":
        search = search_metadata(plan["queries"], token, RAG_CANDIDATES, list_all=plan["list_all"])
        evidence = search["results"]
        if plan["list_all"] or (evidence and all(r.get("source") == "exact" for r in evidence)):
            return catalog_answer(evidence, search["total_files"] if plan["list_all"] else len(evidence),
                                  search["truncated"], plan["list_all"])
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
