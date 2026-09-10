"""One metadata embedding per file, derived from authorized Core records."""
import hashlib
import json
import sqlite3
import threading

from .config import EMBEDDING_MODEL_NAME, RAG_MIN_SCORE
from .core_client import fetch_all_user_files
from .rag_store import encode_texts, vector_namespace_dir
from .ranker import merge_retrieval_results, rank_chunk_results

_lock = threading.Lock()


def metadata_text(item):
    return json.dumps({"filename": item.get("name", ""),
                       "directory": item.get("directory") or "/",
                       "summary": item.get("summary") or "",
                       "tags": item.get("tags") or []}, ensure_ascii=False, sort_keys=True)


def search_metadata(queries, token, top_k=24, directory=None, file_hash=None, list_all=False):
    # Never use an old index to authorize a file.
    files = fetch_all_user_files(token)
    active = {f["hash"]: f for f in files if f.get("hash")}
    path = vector_namespace_dir(token) / "metadata.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    error = None
    with _lock, sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS documents (hash TEXT PRIMARY KEY, fingerprint TEXT, text TEXT, vector TEXT)")
        try:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(hash UNINDEXED, text, tokenize='unicode61')")
            fts = True
        except sqlite3.OperationalError:
            fts = False
        existing = {row[0]: row[1:] for row in db.execute("SELECT hash, fingerprint, vector FROM documents")}
        for old in existing.keys() - active.keys():
            db.execute("DELETE FROM documents WHERE hash=?", (old,))
            if fts:
                db.execute("DELETE FROM documents_fts WHERE hash=?", (old,))
        pending = []
        for key, item in active.items():
            text = metadata_text(item)
            fingerprint = hashlib.sha256((EMBEDDING_MODEL_NAME + text).encode()).hexdigest()
            previous = existing.get(key)
            if previous and previous[0] == fingerprint and previous[1]:
                continue
            # Invalidate changed vectors before attempting generation.
            db.execute("INSERT OR REPLACE INTO documents VALUES (?, ?, ?, NULL)", (key, fingerprint, text))
            if fts:
                db.execute("DELETE FROM documents_fts WHERE hash=?", (key,))
                db.execute("INSERT INTO documents_fts VALUES (?, ?)", (key, text))
            pending.append((key, text))
        if pending:
            try:
                vectors = encode_texts([text for _, text in pending])
                for (key, _), vector in zip(pending, vectors):
                    db.execute("UPDATE documents SET vector=? WHERE hash=?", (json.dumps(vector.tolist()), key))
            except Exception as exc:
                error = str(exc)
        rows = db.execute("SELECT hash, text, vector FROM documents").fetchall()

        def allowed(key):
            item = active.get(key)
            return item is not None and (not directory or (item.get("directory") or "/") == directory) and (not file_hash or key == file_hash)

        def result(key, text, score, source):
            return {"hash": key, "chunk_index": -1, "filename": active[key].get("name", ""),
                    "directory": active[key].get("directory") or "/", "text": text,
                    "score": score, "source": source}

        exact, lanes = [], []
        for query in queries:
            normalized = query.strip().casefold()
            matches = []
            for key, text, _ in rows:
                if not allowed(key):
                    continue
                name = active[key].get("name", "").casefold()
                if normalized and normalized == name:
                    exact.append(result(key, text, 1, "exact"))
                if normalized and normalized in text.casefold():
                    matches.append(result(key, text, 1, "metadata_like"))
            lanes.append(matches)
            if fts and query.strip():
                match = ' OR '.join('"' + t.replace('"', '""') + '"' for t in query.split())
                found = db.execute("SELECT hash, text FROM documents_fts WHERE documents_fts MATCH ? ORDER BY bm25(documents_fts)", (match,)).fetchall()
                lanes.append([result(k, t, 1, "metadata_fts") for k, t in found if allowed(k)][:top_k])
            try:
                vector = encode_texts([query])[0]
                dense = []
                for key, text, encoded in rows:
                    if not allowed(key) or not encoded:
                        continue
                    embedding = json.loads(encoded)
                    if len(embedding) != len(vector):
                        continue
                    score = sum(a * float(b) for a, b in zip(embedding, vector))
                    if score >= RAG_MIN_SCORE:
                        dense.append(result(key, text, score, "metadata_vector"))
                lanes.append(rank_chunk_results(dense, top_k))
            except Exception as exc:
                error = str(exc)
        ranked = rank_chunk_results(merge_retrieval_results(*lanes), top_k)
        # Deterministic filename hits cannot be displaced by semantic candidates.
        selected = {r["hash"]: r for r in exact}
        selected.update({r["hash"]: r for r in ranked if r["hash"] not in selected})
        results = list(selected.values())[:top_k]
        if list_all:
            results = [result(k, t, 1, "catalog") for k, t, _ in rows if allowed(k)][:top_k]
        total = sum(allowed(k) for k in active)
    return {"available": True, "results": results, "total_files": total,
            "truncated": list_all and total > len(results), "vector_error": error}
