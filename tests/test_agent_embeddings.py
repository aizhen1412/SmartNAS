"""Embedding migration and token budgets without downloads or live services."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import rag_store
from agent.embedding_text import split_token_windows
from agent.index_service import compute_missing_index_files


class CharacterTokenizer:
    """Predictable Unicode offsets; two special tokens per encoded window."""
    def num_special_tokens_to_add(self, pair=False):
        return 2

    def encode(self, text, add_special_tokens=False, **kwargs):
        return list(range(len(text))) + ([0, 0] if add_special_tokens else [])

    def __call__(self, text, **kwargs):
        return {'offset_mapping': [(i, i + 1) for i in range(len(text))]}


class EmbeddingTests(unittest.TestCase):
    def test_windows_respect_special_tokens_overlap_and_original_unicode(self):
        text = '中文English🙂日本語，尾部重要事实。'
        tokenizer = CharacterTokenizer()
        windows = split_token_windows(text, tokenizer, 8, chunk_tokens=100, overlap=2)
        self.assertGreater(len(windows), 1)
        self.assertTrue(all(w in text for w in windows))
        self.assertTrue(all(len(tokenizer.encode(w, add_special_tokens=True)) <= 8 for w in windows))
        self.assertEqual(windows[0] + ''.join(w[2:] for w in windows[1:]), text)
        self.assertTrue(windows[-1].endswith('事实。'))

    def test_large_overlap_is_bounded_and_empty_text_is_skipped(self):
        tokenizer = CharacterTokenizer()
        self.assertEqual(split_token_windows('   ', tokenizer, 8), [])
        windows = split_token_windows('abcdefghij', tokenizer, 8, overlap=999)
        self.assertEqual(windows[-1], 'efghij')
        with self.assertRaises(ValueError):
            split_token_windows('a', tokenizer, 2)

    def test_long_records_include_tail_and_return_one_normalized_vector(self):
        if rag_store.np is None:
            self.skipTest('numpy unavailable')
        class Model:
            tokenizer = CharacterTokenizer()
            max_seq_length = 8
            calls = []

            def encode(self, texts, **kwargs):
                self.calls.append(texts)
                return [[1., 0.] if 'A' in text else [0., 1.] for text in texts]

        model = Model()
        with patch.object(rag_store, 'get_embedding_model', return_value=model), patch.object(
            rag_store, 'EMBEDDING_BATCH_SIZE', 2
        ):
            vectors = rag_store.encode_texts(['AAAAAABBBBBB', 'BBBBBB'])
        self.assertEqual(vectors.shape, (2, 2))
        self.assertTrue(all(len(batch) <= 2 for batch in model.calls))
        self.assertGreater(vectors[0][1], .7)  # The tail wasn't truncated away.
        rag_store.np.testing.assert_allclose(rag_store.np.linalg.norm(vectors, axis=1), [1, 1])

    def test_model_and_chunk_changes_isolate_indexes_and_preserve_legacy(self):
        owner = 'alice'
        with tempfile.TemporaryDirectory() as tmp, patch.object(rag_store, 'VECTOR_DIR', Path(tmp)), patch.object(
            rag_store, 'get_user_identity', return_value=owner
        ):
            legacy = Path(tmp) / hashlib.sha256(owner.encode()).hexdigest()[:24]
            legacy.mkdir()
            old = json.dumps({'chunks': [{'hash': 'a', 'chunk_index': 0, 'text': 'old', 'embedding': [1, 0]}]})
            (legacy / 'chunks.json').write_text(old)
            current = rag_store.vector_namespace_dir('token')
            self.assertNotEqual(current, legacy)
            self.assertEqual(rag_store.load_vector_chunks('token'), [])
            status = rag_store.index_status('token')
            missing = compute_missing_index_files([{'hash': 'a', 'name': 'a.txt'}], status, {'.txt'})
            self.assertEqual(missing['missing_count'], 1)
            with patch.object(rag_store, 'EMBEDDING_MODEL_NAME', 'another-model-same-dimension'):
                self.assertNotEqual(rag_store.vector_namespace_dir('token'), current)
            with patch.object(rag_store, 'RAG_CHUNK_TOKENS', 64):
                self.assertNotEqual(rag_store.vector_namespace_dir('token'), current)
            self.assertEqual(rag_store.vector_namespace_dir('token'), current)
            self.assertEqual((legacy / 'chunks.json').read_text(), old)
