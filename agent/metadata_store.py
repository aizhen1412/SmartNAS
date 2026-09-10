"""Metadata text is synchronized cheaply; document embeddings run in background."""
import hashlib
import json
import sqlite3
import threading

from .config import EMBEDDING_MODEL_NAME, RAG_MIN_SCORE, EMBEDDING_BATCH_SIZE
from .core_client import fetch_all_user_files
from .rag_store import encode_texts, vector_namespace_dir
from .ranker import merge_retrieval_results, rank_chunk_results
from .resource_control import wait_background

_lock = threading.Lock()
_scheduler = None


def set_sync_scheduler(callback):
    global _scheduler
    _scheduler = callback


def metadata_text(item):
    return json.dumps({"filename": item.get("name", ""), "directory": item.get("directory") or "/",
                       "summary": item.get("summary") or "", "tags": item.get("tags") or []},
                      ensure_ascii=False, sort_keys=True)


def _sync_text(files, token):
    path = vector_namespace_dir(token) / "metadata.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    active = {f["hash"]: f for f in files if f.get("hash")}
    with _lock:
        db = sqlite3.connect(path)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS documents (hash TEXT PRIMARY KEY, fingerprint TEXT, text TEXT, vector TEXT)")
                try:
                    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(hash UNINDEXED,text,tokenize='unicode61')")
                    fts = True
                except sqlite3.OperationalError:
                    fts = False
                existing = {r[0]: r[1:] for r in db.execute("SELECT hash,fingerprint,vector FROM documents")}
                for key in existing.keys() - active.keys():
                    db.execute("DELETE FROM documents WHERE hash=?", (key,))
                    if fts: db.execute("DELETE FROM documents_fts WHERE hash=?", (key,))
                pending = []
                for key, item in active.items():
                    text = metadata_text(item)
                    fingerprint = hashlib.sha256((EMBEDDING_MODEL_NAME + text).encode()).hexdigest()
                    previous = existing.get(key)
                    if not previous or previous[0] != fingerprint:
                        db.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?,NULL)", (key, fingerprint, text))
                        if fts:
                            db.execute("DELETE FROM documents_fts WHERE hash=?", (key,))
                            db.execute("INSERT INTO documents_fts VALUES (?,?)", (key, text))
                        pending.append((key, text, fingerprint))
                    elif not previous[1]:
                        pending.append((key, text, fingerprint))
                rows = db.execute("SELECT hash,text,vector FROM documents").fetchall()
        finally:
            db.close()
    return path, active, pending, rows


def sync_metadata(token):
    path, _, pending, _ = _sync_text(fetch_all_user_files(token), token)
    updated = 0
    for offset in range(0, len(pending), EMBEDDING_BATCH_SIZE):
        wait_background()
        batch = pending[offset:offset + EMBEDDING_BATCH_SIZE]
        # Never hold the DB/global lock while loading a model or encoding.
        vectors = encode_texts([text for _, text, _ in batch])
        with _lock:
            db = sqlite3.connect(path)
            try:
                with db:
                    for (key, _, fingerprint), vector in zip(batch, vectors):
                        cursor = db.execute("UPDATE documents SET vector=? WHERE hash=? AND fingerprint=?",
                                            (json.dumps(vector.tolist()), key, fingerprint))
                        updated += cursor.rowcount
            finally:
                db.close()
    return {"updated": updated, "pending": len(pending)}


def search_metadata(queries, token, top_k=24, directory=None, file_hash=None, list_all=False):
    # Core, not cached embeddings, determines existence and visibility.
    path, active, pending, rows = _sync_text(fetch_all_user_files(token), token)
    if pending and _scheduler:
        _scheduler(token)
    error = "metadata vectors pending background sync" if pending else None

    def allowed(key):
        item = active.get(key)
        return item is not None and (not directory or (item.get("directory") or "/") == directory) and (not file_hash or key == file_hash)

    def result(key, text, score, source):
        return {"hash": key, "chunk_index": -1, "filename": active[key].get("name", ""),
                "directory": active[key].get("directory") or "/", "text": text, "score": score, "source": source}

    total = sum(allowed(k) for k in active)
    if list_all:
        selected = [result(k, t, 1, "catalog") for k, t, _ in rows if allowed(k)][:top_k]
        return {"available": True, "results": selected, "total_files": total,
                "truncated": total > len(selected), "vector_error": error}
    exact = [result(k, t, 1, "exact") for k, t, _ in rows if allowed(k)
             and any(q.strip().casefold() == active[k].get("name", "").casefold() for q in queries)]
    if exact:
        return {"available": True, "results": exact[:top_k], "total_files": total,
                "truncated": len(exact) > top_k, "vector_error": error}

    lanes = []
    # Fresh metadata remains searchable even before background embeddings finish.
    for query in queries:
        normalized = query.strip().casefold()
        lanes.append([result(k, t, 1, "metadata_like") for k, t, _ in rows
                      if allowed(k) and normalized and normalized in t.casefold()])
        if normalized:
            db = sqlite3.connect(path)
            try:
                match = ' OR '.join('"' + term.replace('"', '""') + '"' for term in query.split())
                found = db.execute("SELECT hash,text FROM documents_fts WHERE documents_fts MATCH ? ORDER BY bm25(documents_fts)", (match,)).fetchall()
                lanes.append([result(k, t, 1, "metadata_fts") for k, t in found if allowed(k)][:top_k])
            except sqlite3.OperationalError:
                pass
            finally:
                db.close()
    vector_rows = [(k, t, v) for k, t, v in rows if allowed(k) and v]
    if vector_rows:
        try:
            queries_vectors = encode_texts(list(queries))
            for vector in queries_vectors:
                dense = []
                for key, text, encoded in vector_rows:
                    embedding = json.loads(encoded)
                    if len(embedding) != len(vector):
                        continue
                    score = sum(a * float(b) for a, b in zip(embedding, vector))
                    if score >= RAG_MIN_SCORE:
                        dense.append(result(key, text, score, "metadata_vector"))
                lanes.append(rank_chunk_results(dense, top_k))
        except Exception as exc:
            error = str(exc)
    return {"available": True, "results": rank_chunk_results(merge_retrieval_results(*lanes), top_k),
            "total_files": total, "truncated": False, "vector_error": error}
