"""Shared pipeline for JSON and SSE endpoints."""
import re
from pathlib import Path
from .markdown_service import IMAGE_EXTENSIONS
from .reply_stream import reply_text
from .file_intent import messages_only, explore_files
from .core_client import fetch_all_user_files
from .config import LLM_PROVIDER, RAG_TOP_K, RAG_CANDIDATES, RAG_CONTEXT_CHARS
from .metadata_store import search_metadata
from .query_planner import plan_query
from .llm_client import create_chat_completion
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


# Overview questions need one record per image, not the most similar text chunks.
_PHOTO_OVERVIEW = re.compile(
    r"(?:请|帮我|请帮我)?(?:看看|总结|概括|介绍|说说|描述)?(?:一下)?"
    r"(?:我(?:的|上传的|拍的)?|网盘[里中]的?|这些|这几张|所有的?|全部的?)*"
    r"(?:照片|相片|图片|相册)(?:里|中|上)?(?:都|分别|主要|大概)*"
    r"(?:拍了|拍的|拍的是|是|有|讲了|展示了|描述了)?(?:关于)?"
    r"(?:什么|哪些|啥)(?:样的)?(?:内容|主题|东西|场景|题材)?(?:的|呢|啊)?[？?。！!]*"
)


def photo_overview(token):
    photos = [f for f in fetch_all_user_files(token)
              if f.get("hash") and Path(f.get("name", "")).suffix.lower() in IMAGE_EXTENSIONS]
    sources, lines = [], []
    missing = 0
    for photo in photos:
        summary = (photo.get("summary") or "").strip()
        if not summary:
            missing += 1
            continue
        if len(sources) >= RAG_CANDIDATES:
            continue
        # Quote the topic as stored, with its own filename. No model has to
        # reproduce an excerpt or associate it with a different photo.
        topic = re.search(r"(?m)^[#* ]*(?:一句话)?主题[：:] *(.+)$", summary)
        excerpt = (topic.group(1) if topic else summary.splitlines()[0]).strip()[:240]
        index = len(sources) + 1
        sources.append({"hash": photo["hash"], "filename": photo["name"], "text": excerpt,
                        "directory": photo.get("directory") or "/", "source_id": index,
                        "source": "photo_summary", "chunk_index": -1})
        lines.append(f"{photo['name']}  {excerpt} [来源 {index}]")
    total = len(photos)
    truncated = total - missing > len(sources)
    intro = f"网盘里共有 {total} 张照片。" if total else "网盘里还没有可读取的照片。"
    if missing:
        intro += f"其中 {missing} 张还没有摘要。"
    if truncated:
        intro += f"这里只列出其中 {len(sources)} 张，其他照片未列出。"
    if sources:
        intro += "根据已有的图片摘要，画面内容如下。"
    return {"status": "success", "mode": "catalog", "response": "\n".join([intro, *lines]),
            "sources": sources, "grounding": {"status": "core_verified"},
            "pipeline": {"photo_overview": True, "total_photos": total,
                         "missing_summaries": missing, "truncated": truncated}}


def named_photo_evidence(question, token):
    # A question with an explicit photo name should not retrieve unrelated
    # images just because their captions are semantically similar.
    folded = question.casefold()
    if not any(ext in folded for ext in IMAGE_EXTENSIONS):
        return []
    matches = []
    for photo in fetch_all_user_files(token):
        name = photo.get("name", "")
        if not photo.get("hash") or Path(name).suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        if not re.search(r"(?<![a-z0-9_.-])" + re.escape(name.casefold()) + r"(?![a-z0-9_-])", folded):
            continue
        summary = (photo.get("summary") or "").strip()
        if summary:
            matches.append({"hash": photo["hash"], "filename": name, "directory": photo.get("directory") or "/",
                            "text": summary, "source": "photo_summary", "chunk_index": -1})
    return matches


def general_chat(question, history, emit=None):
    messages = [{"role": "system", "content": (
        "你是 SmartNAS 的助手「云吞」。自然、简洁地回答用户的问题，通常用中文。"
        "当前为普通对话，未检索网盘。不要编造文件或声称已执行操作。"
        "遇到问候可以简短介绍聊天、搜索网盘、解读文档和图片的能力。"
    )}, *messages_only(history), {"role": "user", "content": question}]
    answer = reply_text(messages, emit) if emit else create_chat_completion(messages)
    if not answer:
        raise ValueError("本地模型未返回回复，请重试")
    return {"status": "success", "mode": "chat", "response": answer,
            "sources": [], "grounding": {"status": "not_applicable"}, "pipeline": {}}


def answer_question(question, token, history=None, file_hash=None, reader=None, visible=None, directory=None, emit=None):
    if not file_hash:
        if re.fullmatch(r"(你好啊?|您好|嗨|哈喽|早上好|晚上好|在吗|hi|hello|hey)[!！?？。\s]*", question.strip(), re.I):
            return general_chat(question, history, emit)
        fast = simple_catalog(question, token)
        if fast is not None:
            return fast
        if LLM_PROVIDER == "qwen-local" and reader is not None:
            try:
                overview = _PHOTO_OVERVIEW.fullmatch(re.sub(r"\s+", "", question))
                return explore_files(question, history, token, reader, photos_only=bool(overview),
                                     visible=visible, directory=directory, emit=emit)
            except (ValueError, TypeError, KeyError):
                # Fall back to the indexed pipeline if the model breaks the tool protocol.
                pass
        if _PHOTO_OVERVIEW.fullmatch(re.sub(r"\s+", "", question)):
            return photo_overview(token)
    plan = plan_query(question, messages_only(history), route="rag" if file_hash else None)
    if not file_hash and plan["route"] != "catalog":
        photos = named_photo_evidence(question, token)
        if photos and sum(len(f["text"]) for f in photos) <= RAG_CONTEXT_CHARS:
            result = grounded_answer(question, photos)
            return {"status": "success", "mode": "rag", "response": result["answer"],
                    "sources": result["sources"], "grounding": result["grounding"],
                    "pipeline": {"plan": plan, "named_photos": len(photos)}}
    if plan["route"] == "photos" and not file_hash:
        return photo_overview(token)
    if plan["route"] == "chat" and not file_hash:
        return general_chat(question, history, emit)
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
