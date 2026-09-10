"""Transactional vector source of truth, incrementally updated by file.

FAISS is a derived in-memory snapshot, never an independently published authority.
Legacy JSON files are imported once, without modifying or deleting them.
"""
import json
import sqlite3
from contextlib import contextmanager


@contextmanager
def connection(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / 'vectors.sqlite', timeout=30)
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE IF NOT EXISTS chunks (id TEXT PRIMARY KEY, hash TEXT NOT NULL, payload TEXT NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS chunks_hash ON chunks(hash)')
        db.execute('CREATE TABLE IF NOT EXISTS files (hash TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        db.commit()
        if not db.execute("SELECT 1 FROM meta WHERE key='revision'").fetchone():
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM meta WHERE key='revision'").fetchone():
                chunks_path = root / 'chunks.json'
                if chunks_path.exists():
                    legacy = json.loads(chunks_path.read_text(encoding='utf-8'))
                    chunks = legacy.get('chunks', []) if isinstance(legacy, dict) else legacy
                    _insert_chunks(db, chunks)
                manifest_path = root / 'manifest.json'
                if manifest_path.exists():
                    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                    for key, item in manifest.get('files', {}).items():
                        db.execute('INSERT OR REPLACE INTO files VALUES (?,?)', (key, json.dumps(item, ensure_ascii=False)))
                db.execute("INSERT INTO meta VALUES ('revision','1')")
        db.commit()
        yield db
    finally:
        db.close()


def _insert_chunks(db, chunks):
    db.executemany('INSERT OR REPLACE INTO chunks VALUES (?,?,?)',
        ((c.get('id') or f"{c['hash']}:{c['chunk_index']}", c['hash'], json.dumps(c, ensure_ascii=False))
         for c in chunks if c.get('embedding') and c.get('text')))


def _bump(db):
    db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")


def revision(root):
    with connection(root) as db:
        return int(db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])


def snapshot(root, file_hash=None, include_chunks=True):
    with connection(root) as db:
        db.execute('BEGIN')
        version = int(db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
        sql = 'SELECT payload FROM chunks' + (' WHERE hash=?' if file_hash else '') + ' ORDER BY id'
        chunks = [json.loads(row[0]) for row in db.execute(sql, (file_hash,) if file_hash else ())] if include_chunks else []
        files = {key: json.loads(value) for key, value in db.execute('SELECT hash,payload FROM files')}
        return version, chunks, files


def replace_files(root, updates):
    """Commit chunks and their status together, across one or several files."""
    with connection(root) as db, db:
        for key, chunks, status in updates:
            db.execute('DELETE FROM chunks WHERE hash=?', (key,))
            _insert_chunks(db, chunks)
            db.execute('INSERT OR REPLACE INTO files VALUES (?,?)', (key, json.dumps(status, ensure_ascii=False)))
        _bump(db)


def replace_all(root, chunks, statuses=None):
    with connection(root) as db, db:
        db.execute('DELETE FROM chunks')
        _insert_chunks(db, chunks)
        if statuses is not None:
            db.execute('DELETE FROM files')
            db.executemany('INSERT INTO files VALUES (?,?)',
                          ((k, json.dumps(v, ensure_ascii=False)) for k, v in statuses.items()))
        _bump(db)


def update_status(root, key, status):
    with connection(root) as db, db:
        db.execute('INSERT OR REPLACE INTO files VALUES (?,?)', (key, json.dumps(status, ensure_ascii=False)))
        _bump(db)


def replace_statuses(root, statuses):
    with connection(root) as db, db:
        db.execute('DELETE FROM files')
        db.executemany('INSERT INTO files VALUES (?,?)',
                      ((k, json.dumps(v, ensure_ascii=False)) for k, v in statuses.items()))
        _bump(db)


def reconcile(root, expected_revision, active):
    """Do not let a stale Core listing overwrite a concurrent index commit."""
    with connection(root) as db, db:
        db.execute('BEGIN IMMEDIATE')
        revision = int(db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
        if revision != expected_revision:
            return None
        removed = renamed = 0
        for row_id, key, payload in db.execute('SELECT id,hash,payload FROM chunks').fetchall():
            if key not in active:
                db.execute('DELETE FROM chunks WHERE id=?', (row_id,))
                removed += 1
                continue
            item = json.loads(payload)
            if item.get('filename') != active[key]:
                item['filename'] = active[key]
                db.execute('UPDATE chunks SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), row_id))
                renamed += 1
        changed = bool(removed or renamed)
        for key, payload in db.execute('SELECT hash,payload FROM files').fetchall():
            if key not in active:
                db.execute('DELETE FROM files WHERE hash=?', (key,))
                changed = True
            else:
                item = json.loads(payload)
                if item.get('filename') != active[key]:
                    item['filename'] = active[key]
                    db.execute('UPDATE files SET payload=? WHERE hash=?', (json.dumps(item, ensure_ascii=False), key))
                    changed = True
        if changed: _bump(db)
        return {'active_files': len(active), 'removed_chunks': removed, 'renamed_chunks': renamed}
