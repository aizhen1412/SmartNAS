import hashlib
import json
import os
import shutil
from contextlib import contextmanager
from collections import OrderedDict
from . import vector_repository
from .embedding_text import split_token_windows
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException

from .config import (
    EMBEDDING_MODEL_NAME,
    RAG_CHUNK_TOKENS,
    RAG_CHUNK_OVERLAP_TOKENS,
    RAG_MIN_SCORE,
    RAG_TOP_K,
    VECTOR_DIR,
)
from .core_client import fetch_all_user_files, get_user_identity
from .config import EMBEDDING_THREADS, EMBEDDING_BATCH_SIZE
from .resource_control import wait_background

try:
    import numpy as np
except Exception as exc:
    np = None
    NUMPY_IMPORT_ERROR = exc
else:
    NUMPY_IMPORT_ERROR = None

try:
    import faiss
except Exception as exc:
    faiss = None
    FAISS_IMPORT_ERROR = exc
else:
    FAISS_IMPORT_ERROR = None

try:
    from sentence_transformers import SentenceTransformer
except Exception as exc:
    SentenceTransformer = None
    SENTENCE_TRANSFORMERS_IMPORT_ERROR = exc
else:
    SENTENCE_TRANSFORMERS_IMPORT_ERROR = None


embedding_model = None
embedding_generation_lock = threading.Lock()
vector_store_lock = threading.RLock()
_snapshot_lock = threading.Lock()
_snapshots = OrderedDict()
_batch = threading.local()
vector_reconcile_cache: Dict[str, Dict[str, Any]] = {}
vector_reconcile_cache_lock = threading.Lock()
VECTOR_RECONCILE_TTL_SECONDS = 30
audit_callback: Optional[Callable[..., None]] = None


def set_audit_callback(callback: Callable[..., None]) -> None:
    global audit_callback
    audit_callback = callback


def get_embedding_model():
    global embedding_model
    if embedding_model is not None:
        return embedding_model

    if SentenceTransformer is None:
        raise HTTPException(status_code=503, detail=f"sentence-transformers 加载失败: {SENTENCE_TRANSFORMERS_IMPORT_ERROR}")

    import torch
    torch.set_num_threads(EMBEDDING_THREADS)
    if faiss is not None:
        faiss.omp_set_num_threads(EMBEDDING_THREADS)
    embedding_model = SentenceTransformer(EMBEDDING_MODEL_NAME)
    return embedding_model


def encode_texts(texts: List[str]):
    if np is None:
        raise HTTPException(status_code=503, detail=f"numpy 加载失败: {NUMPY_IMPORT_ERROR}")
    if not texts:
        return np.zeros((0, 0), dtype="float32")

    wait_background()
    with embedding_generation_lock:
        model = get_embedding_model()
    batches = []
    for offset in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        windows, owners = [], []
        batch = texts[offset:offset + EMBEDDING_BATCH_SIZE]
        for owner, text in enumerate(batch):
            pieces = split_token_windows(text, model.tokenizer, model.max_seq_length) or [""]
            windows.extend(pieces)
            owners.extend([owner] * len(pieces))
        sums = None
        for start in range(0, len(windows), EMBEDDING_BATCH_SIZE):
            wait_background()
            with embedding_generation_lock:
                vectors = np.asarray(model.encode(
                    windows[start:start + EMBEDDING_BATCH_SIZE],
                    batch_size=EMBEDDING_BATCH_SIZE,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                ), dtype="float32")
            if sums is None:
                sums = np.zeros((len(batch), vectors.shape[1]), dtype="float32")
            np.add.at(sums, owners[start:start + len(vectors)], vectors)
        # A long metadata record or query still produces one vector, incorporating
        # every window instead of silently truncating the summary after 128 tokens.
        norms = np.linalg.norm(sums, axis=1, keepdims=True)
        batches.append(sums / np.maximum(norms, 1e-12))
    return np.concatenate(batches).astype("float32", copy=False)


def split_markdown_for_rag(value: str) -> List[str]:
    wait_background()
    with embedding_generation_lock:
        model = get_embedding_model()
    return split_token_windows(value, model.tokenizer, model.max_seq_length,
                               RAG_CHUNK_TOKENS, RAG_CHUNK_OVERLAP_TOKENS)


def vector_namespace(token: str) -> str:
    username = get_user_identity(token)
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:24]


def embedding_profile() -> str:
    return f"{EMBEDDING_MODEL_NAME}|token-windows-v1|{RAG_CHUNK_TOKENS}|{RAG_CHUNK_OVERLAP_TOKENS}"


def vector_namespace_dir(token: str) -> Path:
    path = VECTOR_DIR / vector_namespace(token)
    legacy = VECTOR_DIR / hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
    if not path.exists() and legacy.exists() and legacy != path:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(legacy), str(path))
    # The unversioned directory belongs to the original BGE model. Keep it for
    # rollback, and isolate all three indexes by model and token-window format.
    return path / "models" / hashlib.sha256(embedding_profile().encode("utf-8")).hexdigest()[:24]


def vector_chunks_path(token: str) -> Path:
    return vector_namespace_dir(token) / "chunks.json"


def vector_index_path(token: str) -> Path:
    return vector_namespace_dir(token) / "index.faiss"


def vector_manifest_path(token: str) -> Path:
    return vector_namespace_dir(token) / "manifest.json"


def load_index_manifest(token: str) -> Dict[str, Any]:
    revision, _, files = vector_repository.snapshot(vector_namespace_dir(token), include_chunks=False)
    return {"version": 3, "revision": revision, "embedding_model": EMBEDDING_MODEL_NAME,
            "files": files, "updated_at": max((f.get("updated_at", 0) for f in files.values()), default=0)}


def save_index_manifest(token: str, manifest: Dict[str, Any]) -> None:
    vector_repository.replace_statuses(vector_namespace_dir(token), manifest.get("files", {}))


def mark_file_index_status(token, file_hash, filename, status, *, chunk_count=0, error=None):
    item = {"hash": file_hash, "filename": filename, "status": status,
            "chunk_count": chunk_count, "embedding_model": EMBEDDING_MODEL_NAME,
            "updated_at": int(time.time()), "error": error}
    vector_repository.update_status(vector_namespace_dir(token), file_hash, item)


@contextmanager
def vector_batch(token, batch_size=8):
    """Bounded incremental transactions; completed files remain durable on cancellation."""
    previous = getattr(_batch, "pending", None)
    pending = []
    root = vector_namespace_dir(token)
    _batch.pending = (root, pending, batch_size)
    try:
        yield
    finally:
        _batch.pending = previous
        if pending:
            vector_repository.replace_files(root, pending)


def _commit_file(token, file_hash, chunks, status):
    root = vector_namespace_dir(token)
    batch = getattr(_batch, "pending", None)
    if batch and batch[0] == root:
        batch[1].append((file_hash, chunks, status))
        if len(batch[1]) >= batch[2]:
            vector_repository.replace_files(root, batch[1])
            batch[1].clear()
    else:
        vector_repository.replace_files(root, [(file_hash, chunks, status)])


def index_status(token: str) -> Dict[str, Any]:
    manifest = load_index_manifest(token)
    files = manifest.get("files", {})
    status_counts: Dict[str, int] = {}
    for item in files.values():
        status = str(item.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    return {
        "embedding_model": manifest.get("embedding_model"),
        "updated_at": manifest.get("updated_at"),
        "file_count": len(files),
        "status_counts": status_counts,
        "files": list(files.values()),
    }


def load_vector_chunks(token: str, file_hash=None) -> List[Dict[str, Any]]:
    return vector_repository.snapshot(vector_namespace_dir(token), file_hash)[1]


def save_vector_chunks(token: str, chunks: List[Dict[str, Any]]) -> None:
    vector_repository.replace_all(vector_namespace_dir(token), chunks)


def _search_snapshot(token):
    root = vector_namespace_dir(token)
    with _snapshot_lock:
        revision = vector_repository.revision(root)
        cached = _snapshots.get(str(root))
        if cached and cached[0] == revision:
            _snapshots.move_to_end(str(root))
            return cached
        revision, chunks, _ = vector_repository.snapshot(root)
        chunks = [c for c in chunks if c.get("embedding") and c.get("text")]
        embeddings = np.asarray([c["embedding"] for c in chunks], dtype="float32")
        index = None
        if faiss is not None and chunks:
            index = faiss.IndexFlatIP(embeddings.shape[1])
            index.add(embeddings)
        cached = (revision, chunks, embeddings, index)
        _snapshots[str(root)] = cached
        while len(_snapshots) > 4:
            _snapshots.popitem(last=False)
        return cached


def rag_has_file_index(token: str, file_hash: str) -> bool:
    with vector_store_lock:
        return any(chunk.get("hash") == file_hash for chunk in load_vector_chunks(token))


def reconcile_vector_store(token: str) -> Dict[str, int]:
    owner = get_user_identity(token)
    now = time.time()
    with vector_reconcile_cache_lock:
        cached = vector_reconcile_cache.get(owner)
        if cached and now - cached.get("checked_at", 0) < VECTOR_RECONCILE_TTL_SECONDS:
            return cached["result"]

    root = vector_namespace_dir(token)
    revision = vector_repository.revision(root)
    files = fetch_all_user_files(token)
    active = {item.get("hash"): item.get("name", "") for item in files if item.get("hash")}
    result = vector_repository.reconcile(root, revision, active)
    if result is None:
        return {"active_files": len(active), "removed_chunks": 0, "renamed_chunks": 0}
    with vector_reconcile_cache_lock:
        vector_reconcile_cache[owner] = {"checked_at": now, "result": result}
    if audit_callback:
        audit_callback(owner, "index_reconcile", "success", result=result)
    return result


def index_markdown_for_rag(file_hash: str, filename: str, markdown_text: str, token: str) -> int:
    raw_chunks = split_markdown_for_rag(markdown_text)
    raw_chunks = [chunk for chunk in raw_chunks if chunk.strip()]
    if not raw_chunks:
        return 0

    vectors = encode_texts(raw_chunks)
    now = int(time.time())
    new_chunks = []
    for index, chunk in enumerate(raw_chunks):
        new_chunks.append(
            {
                "id": f"{file_hash}:{index}",
                "hash": file_hash,
                "filename": filename,
                "chunk_index": index,
                "text": chunk,
                "full_document": True,
                "embedding": vectors[index].tolist(),
                "updated_at": now,
            }
        )

    _commit_file(token, file_hash, new_chunks, {
        "hash": file_hash, "filename": filename, "status": "indexed",
        "chunk_count": len(new_chunks), "embedding_model": EMBEDDING_MODEL_NAME,
        "updated_at": now, "error": None})
    return len(new_chunks)


def search_rag_chunks(
    query: str,
    token: str,
    top_k: int = RAG_TOP_K,
    file_hash: Optional[str] = None,
    directory: Optional[str] = None,
) -> Dict[str, Any]:
    if not query.strip():
        return {"available": True, "results": [], "reason": "empty query"}

    reconcile_vector_store(token)
    revision, chunks, snapshot_embeddings, snapshot_index = _search_snapshot(token)
    if file_hash:
        chunks = [chunk for chunk in chunks if chunk.get("hash") == file_hash]
    if directory:
        files = fetch_all_user_files(token)
        directory_hashes = {
            item.get("hash")
            for item in files
            if item.get("hash") and (item.get("directory") or "/") == directory
        }
        chunks = [chunk for chunk in chunks if chunk.get("hash") in directory_hashes]
    if not chunks:
        return {"available": True, "results": [], "reason": "empty index"}

    query_vector = encode_texts([query])
    if query_vector.shape[0] == 0:
        return {"available": True, "results": [], "reason": "empty query vector"}

    embeddings = (np.asarray([chunk["embedding"] for chunk in chunks], dtype="float32")
                  if file_hash or directory else snapshot_embeddings)
    if embeddings.ndim != 2 or embeddings.shape[0] == 0:
        return {"available": True, "results": [], "reason": "empty embeddings"}
    if embeddings.shape[1] != query_vector.shape[1]:
        return {"available": False, "results": [], "reason": "embedding model changed; rebuild index"}
    limit = max(1, min(top_k, len(chunks)))
    if snapshot_index is not None and not file_hash and not directory:
        scores, ids = snapshot_index.search(query_vector, limit)
        pairs = zip(ids[0].tolist(), scores[0].tolist())
    else:
        scores = embeddings @ query_vector[0]
        order = np.argsort(-scores)[:limit]
        pairs = ((int(i), float(scores[i])) for i in order)

    results = []
    for chunk_index, score in pairs:
        if chunk_index < 0 or score < RAG_MIN_SCORE:
            continue
        chunk = chunks[chunk_index]
        results.append(
            {
                "score": round(float(score), 4),
                "hash": chunk.get("hash"),
                "filename": chunk.get("filename"),
                "chunk_index": chunk.get("chunk_index"),
                "text": chunk.get("text"),
                "source": "vector",
            }
        )
    return {"available": True, "results": results, "reason": None}


def health_status() -> Dict[str, Any]:
    return {
        "embedding_model": EMBEDDING_MODEL_NAME,
        "embedding_loaded": embedding_model is not None,
        "sentence_transformers_available": SentenceTransformer is not None,
        "sentence_transformers_error": str(SENTENCE_TRANSFORMERS_IMPORT_ERROR) if SENTENCE_TRANSFORMERS_IMPORT_ERROR else None,
        "numpy_available": np is not None,
        "numpy_error": str(NUMPY_IMPORT_ERROR) if NUMPY_IMPORT_ERROR else None,
        "faiss_available": faiss is not None,
        "faiss_error": str(FAISS_IMPORT_ERROR) if FAISS_IMPORT_ERROR else None,
        "vector_dir": str(VECTOR_DIR),
        "persistent_faiss": False,
        "vector_storage": "sqlite-transactional",
        "faiss_snapshot": faiss is not None,
        "chunk_tokens": RAG_CHUNK_TOKENS,
        "chunk_overlap_tokens": RAG_CHUNK_OVERLAP_TOKENS,
        "top_k": RAG_TOP_K,
        "min_score": RAG_MIN_SCORE,
    }
