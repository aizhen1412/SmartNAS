import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import atomic_files, chat_service, keyword_store, metadata_store, rag_store, vector_repository


def chunk(key, text, vector):
    return {"id": key + ':0', "hash": key, "chunk_index": 0, "filename": key + '.txt',
            "text": text, "embedding": vector}


class StorageTests(unittest.TestCase):
    def test_stale_reconcile_cannot_remove_concurrently_indexed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = vector_repository.revision(root)
            vector_repository.replace_files(root, [('a', [chunk('a', 'new', [1, 0])], {'status': 'indexed'})])
            self.assertIsNone(vector_repository.reconcile(root, version, {}))
            self.assertEqual(vector_repository.snapshot(root)[1][0]['hash'], 'a')

    def test_legacy_import_is_once_and_preserves_original_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = json.dumps({'chunks': [chunk('a', 'old', [1, 0])]})
            (root / 'chunks.json').write_text(legacy)
            (root / 'manifest.json').write_text(json.dumps({'files': {'a': {'status': 'indexed'}}}))
            first = vector_repository.snapshot(root)
            vector_repository.replace_files(root, [('b', [chunk('b', 'new', [0, 1])], {'status': 'indexed'})])
            second = vector_repository.snapshot(root)
            self.assertGreater(second[0], first[0])
            self.assertEqual({c['hash'] for c in second[1]}, {'a', 'b'})
            self.assertEqual((root / 'chunks.json').read_text(), legacy)

    def test_chunk_and_manifest_update_roll_back_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vector_repository.replace_files(root, [('a', [chunk('a', 'old', [1, 0])], {'status': 'old'})])
            before = vector_repository.snapshot(root)
            with sqlite3.connect(root / 'vectors.sqlite') as db:
                db.execute("CREATE TRIGGER reject_status BEFORE INSERT ON files BEGIN SELECT RAISE(ABORT,'test'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                vector_repository.replace_files(root, [('a', [chunk('a', 'new', [0, 1])], {'status': 'new'})])
            self.assertEqual(vector_repository.snapshot(root), before)

    def test_cached_faiss_and_chunk_mapping_share_revision(self):
        if rag_store.np is None:
            self.skipTest('numpy unavailable')
        with tempfile.TemporaryDirectory() as tmp, patch.object(rag_store, 'vector_namespace_dir', return_value=Path(tmp)):
            rag_store.save_vector_chunks('token', [chunk('a', 'old-a', [1, 0]), chunk('b', 'old-b', [0, 1])])
            first = rag_store._search_snapshot('token')
            self.assertIs(rag_store._search_snapshot('token'), first)
            rag_store.save_vector_chunks('token', [chunk('a', 'new-a', [0, 1]), chunk('b', 'new-b', [1, 0])])
            second = rag_store._search_snapshot('token')
            self.assertNotEqual(first[0], second[0])
            self.assertEqual(first[1][0]['text'], 'old-a')
            self.assertEqual(second[1][0]['text'], 'new-a')
            for snapshot in (first, second):
                _, chunks, vectors, index = snapshot
                query = rag_store.np.asarray([[1, 0]], dtype='float32')
                winner = int(index.search(query, 1)[1][0][0]) if index else int((vectors @ query[0]).argmax())
                self.assertEqual(chunks[winner]['embedding'], [1, 0])

    def test_vector_batch_commits_multiple_files_once(self):
        if rag_store.np is None:
            self.skipTest('numpy unavailable')
        with tempfile.TemporaryDirectory() as tmp, patch.object(rag_store, 'vector_namespace_dir', return_value=Path(tmp)), patch.object(
            rag_store, 'encode_texts', side_effect=lambda texts: rag_store.np.asarray([[1, 0]] * len(texts))
        ), patch.object(rag_store, 'split_markdown_for_rag', side_effect=lambda text: [text]
        ), patch.object(vector_repository, 'replace_files', wraps=vector_repository.replace_files) as commit:
            with rag_store.vector_batch('token'):
                rag_store.index_markdown_for_rag('a', 'a.txt', 'alpha', 'token')
                rag_store.index_markdown_for_rag('b', 'b.txt', 'beta', 'token')
                self.assertEqual(commit.call_count, 0)
            self.assertEqual(commit.call_count, 1)
            self.assertEqual(len(vector_repository.snapshot(Path(tmp))[1]), 2)

    def test_atomic_cache_failure_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cache.md'
            path.write_text('old')
            with patch.object(atomic_files.os, 'replace', side_effect=OSError('test')):
                with self.assertRaises(OSError):
                    atomic_files.atomic_write_text(path, 'new')
            self.assertEqual(path.read_text(), 'old')
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_keyword_incremental_update_does_not_touch_other_file(self):
        files = [{'hash': k, 'name': k+'.txt'} for k in ('a', 'b')]
        chunks = [chunk('a', 'alpha', [1, 0]), chunk('b', 'beta', [0, 1])]
        with tempfile.TemporaryDirectory() as tmp, patch.object(keyword_store, 'vector_namespace_dir', return_value=Path(tmp)), patch.object(
            keyword_store, 'fetch_all_user_files', return_value=files
        ), patch.object(keyword_store, 'load_vector_chunks', return_value=chunks) as load:
            keyword_store.rebuild_keyword_index('token')
            with sqlite3.connect(Path(tmp) / 'keyword.sqlite') as db:
                db.execute("CREATE TRIGGER protect_b BEFORE DELETE ON keyword_chunks WHEN OLD.hash='b' BEGIN SELECT RAISE(ABORT,'test'); END")
            load.return_value = [chunk('a', 'changed', [1, 0])]
            result = keyword_store.rebuild_keyword_index('token', 'a')
            self.assertEqual(result['changed_files'], 1)
            with sqlite3.connect(Path(tmp) / 'keyword.sqlite') as db:
                self.assertEqual(db.execute("SELECT text FROM keyword_chunks WHERE hash='b'").fetchone()[0], 'beta')

    def test_background_embedding_does_not_lock_foreground_or_restore_stale_vector(self):
        started, release = threading.Event(), threading.Event()
        files = [{'hash': 'a', 'name': 'old.txt'}]
        class Vector(list):
            def tolist(self): return list(self)
        def slow(texts):
            started.set()
            if not release.wait(3): raise RuntimeError('test timeout')
            return [Vector([1, 0]) for _ in texts]
        errors = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(metadata_store, 'vector_namespace_dir', return_value=Path(tmp)), patch.object(
            metadata_store, 'fetch_all_user_files', side_effect=lambda token: list(files)
        ), patch.object(metadata_store, 'encode_texts', side_effect=slow), patch.object(metadata_store, '_scheduler', None):
            def work():
                try: metadata_store.sync_metadata('token')
                except Exception as exc: errors.append(exc)
            worker = threading.Thread(target=work)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                files[:] = [{'hash': 'a', 'name': 'new.txt'}]
                answer = metadata_store.search_metadata(['new.txt'], 'token')
                self.assertEqual(answer['results'][0]['filename'], 'new.txt')
            finally:
                release.set(); worker.join(3)
            self.assertFalse(errors)
            with sqlite3.connect(Path(tmp) / 'metadata.sqlite') as db:
                self.assertIsNone(db.execute("SELECT vector FROM documents WHERE hash='a'").fetchone()[0])

    def test_exact_filename_and_listing_skip_all_models(self):
        files = [{'hash': 'a', 'name': 'report.txt', 'directory': '/docs'}]
        with patch.object(chat_service, 'fetch_all_user_files', return_value=files), patch.object(
            chat_service, 'plan_query', side_effect=AssertionError('no model needed')
        ), patch.object(chat_service, 'grounded_answer', side_effect=AssertionError('no model needed')):
            for query in ('report.txt', '查找report.txt', '有没有report.txt吗', '列出所有文件', '列出 /docs 的文件'):
                result = chat_service.answer_question(query, 'token')
                self.assertEqual(result['sources'][0]['hash'], 'a')
                self.assertEqual(result['grounding']['status'], 'core_verified')
