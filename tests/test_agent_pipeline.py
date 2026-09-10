import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import metadata_store, query_planner, rag_pipeline, retrieval_service
from agent.ranker import merge_retrieval_results, rank_chunk_results


class Vector(list):
    def tolist(self):
        return list(self)


def fake_encode(texts):
    return [Vector([1.0, 0.0]) for _ in texts]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        scheduler = patch.object(metadata_store, "_scheduler", None)
        scheduler.start()
        self.addCleanup(scheduler.stop)

    def test_rrf_is_scale_independent_and_deduplicates_within_lane(self):
        a = {"hash": "a", "chunk_index": 0, "score": 999}
        b = {"hash": "b", "chunk_index": 0, "score": -50}
        results = rank_chunk_results(merge_retrieval_results([a, a, b], [b]), 2)
        self.assertEqual(results[0]["hash"], "b")
        self.assertAlmostEqual(next(r["score"] for r in results if r["hash"] == "a"), 1 / 61)

    def test_planner_resolves_history_and_never_hyde_for_catalog(self):
        response = {"route": "catalog", "query": "The Republic", "queries": ["理想国"],
                    "hyde": "fabricated", "list_all": False}
        with patch.object(query_planner, "RAG_MULTI_QUERY", True), patch.object(query_planner, "RAG_HYDE", True), patch.object(
            query_planner, "create_chat_completion", return_value=json.dumps(response)
        ) as llm:
            plan = query_planner.plan_query("有这本书吗", [{"role": "user", "content": "理想国"}])
        self.assertIn("理想国", llm.call_args.args[0][1]["content"])
        self.assertEqual(plan["query"], "The Republic")
        self.assertIn("有这本书吗", plan["queries"])
        self.assertIsNone(plan["hyde"])

    def test_planner_failure_keeps_original_question(self):
        with patch.object(query_planner, "create_chat_completion", return_value="invalid"):
            plan = query_planner.plan_query("原始问题", route="rag")
        self.assertEqual(plan["queries"], ["原始问题"])
        self.assertIsNotNone(plan["error"])

    def test_metadata_updates_vectors_and_removes_deleted_records(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(metadata_store, "vector_namespace_dir", return_value=Path(tmp)), patch.object(
            metadata_store, "encode_texts", side_effect=fake_encode
        ) as encode, patch.object(metadata_store, "fetch_all_user_files") as core:
            core.return_value = [{"hash": "a", "name": "old.txt", "summary": "old", "directory": "/"}]
            first = metadata_store.search_metadata(["old.txt"], "token")
            self.assertEqual(first["results"][0]["source"], "exact")
            encode.assert_not_called()
            metadata_store.sync_metadata("token")
            calls = encode.call_count
            metadata_store.search_metadata(["old.txt"], "token")
            self.assertEqual(encode.call_count - calls, 0)  # exact lookup needs no model
            core.return_value = [{"hash": "a", "name": "new.txt", "summary": "new", "directory": "/docs"}]
            updated = metadata_store.search_metadata(["new.txt"], "token")
            self.assertEqual(updated["results"][0]["directory"], "/docs")
            self.assertNotIn("old.txt", updated["results"][0]["text"])
            core.return_value = []
            self.assertEqual(metadata_store.search_metadata(["old"], "token")["results"], [])
            with sqlite3.connect(Path(tmp) / "metadata.sqlite") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0)

    def test_metadata_isolates_users_and_handles_embedding_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(metadata_store, "vector_namespace_dir", side_effect=lambda token: Path(tmp) / token), patch.object(
            metadata_store, "encode_texts", side_effect=RuntimeError("offline")
        ), patch.object(metadata_store, "fetch_all_user_files", side_effect=lambda token: [{"hash": token, "name": token + ".txt"}]):
            alice = metadata_store.search_metadata(["alice.txt"], "alice")
            bob = metadata_store.search_metadata(["alice.txt"], "bob")
        self.assertEqual(alice["results"][0]["hash"], "alice")
        self.assertEqual(bob["results"], [])
        self.assertIn("pending", alice["vector_error"])

    def test_reranker_rejects_invented_ids(self):
        candidates = [{"hash": "a", "text": "a"}, {"hash": "b", "text": "b"}]
        with patch.object(rag_pipeline, "RAG_RERANK", True), patch.object(rag_pipeline, "create_chat_completion", return_value='{"ids":[99]}'):
            results, info = rag_pipeline.rerank("q", candidates, 1)
        self.assertEqual(results, candidates[:1])
        self.assertEqual(info["status"], "fallback")

    def test_reranker_changes_order(self):
        candidates = [{"hash": "a"}, {"hash": "b"}]
        with patch.object(rag_pipeline, "RAG_RERANK", True), patch.object(rag_pipeline, "create_chat_completion", return_value='{"ids":[1,0]}'):
            results, _ = rag_pipeline.rerank("q", candidates, 1)
        self.assertEqual(results[0]["hash"], "b")

    def test_context_expands_only_same_file_and_obeys_budget(self):
        chunks = [{"hash": "a", "chunk_index": i, "text": f"段落{i}。"} for i in range(3)]
        chunks.append({"hash": "secret", "chunk_index": 1, "text": "不可泄漏"})
        with patch.object(rag_pipeline, "load_vector_chunks", return_value=chunks), patch.object(rag_pipeline, "RAG_CONTEXT_CHARS", 100):
            evidence = rag_pipeline.expand_and_compress("段落", [chunks[1]], "token")
        self.assertEqual(evidence[0]["expanded_chunk_indices"], [0, 1, 2])
        self.assertNotIn("不可泄漏", evidence[0]["text"])
        self.assertLessEqual(len(evidence[0]["text"]), 100)

    def test_grounding_accepts_only_real_quotes_and_supported_answer(self):
        evidence = [{"hash": "a", "filename": "a.txt", "text": "柏拉图讨论正义。"}]
        candidate = json.dumps({"answer": "柏拉图讨论正义。[来源 1]", "citations": [{"id": 1, "quote": "讨论正义"}]})
        with patch.object(rag_pipeline, "RAG_GROUNDING", True), patch.object(rag_pipeline, "create_chat_completion", side_effect=[candidate, '{"supported":true}']):
            result = rag_pipeline.grounded_answer("q", evidence)
        self.assertEqual(result["grounding"]["status"], "model_checked")
        self.assertEqual(result["sources"][0]["hash"], "a")
        self.assertEqual(result["sources"][0]["source_id"], 1)

    def test_grounding_rejects_fabricated_quote_and_failed_review(self):
        evidence = [{"text": "真实证据"}]
        for quote, verdict in [("不存在的引文", True), ("真实证据", False)]:
            candidate = json.dumps({"answer": "回答[来源 1]", "citations": [{"id": 1, "quote": quote}]})
            with patch.object(rag_pipeline, "RAG_GROUNDING", True), patch.object(rag_pipeline, "create_chat_completion", side_effect=[candidate, json.dumps({"supported": verdict})]):
                result = rag_pipeline.grounded_answer("q", evidence)
            self.assertEqual(result["answer"], rag_pipeline.REFUSAL)
            self.assertEqual(result["sources"], [])

    def test_empty_catalog_does_not_claim_nonexistence(self):
        with patch.object(rag_pipeline, "create_chat_completion") as llm:
            result = rag_pipeline.grounded_answer("q", [], catalog=True)
        llm.assert_not_called()
        self.assertEqual(result["answer"], "未找到明确匹配的文件。")

    def test_retrieval_filters_stale_keyword_results_before_reranking(self):
        stale = {"hash": "deleted", "chunk_index": 0, "text": "private"}
        with patch.object(retrieval_service, "search_rag_chunks", return_value={"available": True, "results": []}), patch.object(
            retrieval_service, "search_keyword_chunks", return_value={"available": True, "results": [stale]}
        ), patch.object(retrieval_service, "fetch_all_user_files", return_value=[]), patch.object(
            retrieval_service, "rerank", return_value=([], {"status": "empty"})
        ) as rank:
            result = retrieval_service.search_documents("q", "token")
        self.assertEqual(rank.call_args.args[1], [])
        self.assertEqual(result["results"], [])


if __name__ == "__main__":
    unittest.main()
