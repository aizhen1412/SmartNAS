"""Endpoint regression with isolated task persistence and no external calls."""
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config
from scripts.evaluate_retrieval import retrieval_metrics


class MetricsTests(unittest.TestCase):
    def test_dedup_and_rank_metrics(self):
        result = retrieval_metrics(["x", "a", "a", "b"], ["a", "b"], 3)
        self.assertEqual(result["recall"], 1)
        self.assertEqual(result["mrr"], .5)
        self.assertGreater(result["ndcg"], 0)
        self.assertLess(result["ndcg"], 1)
        self.assertEqual(retrieval_metrics(["a"], ["a"], 1)["ndcg"], 1)


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        with patch.object(config, "TASK_DB_PATH", root / "tasks.db"), patch.object(
            config, "AUDIT_LOG_PATH", root / "audit.jsonl"
        ):
            cls.service = importlib.import_module("agent.service")

    @classmethod
    def tearDownClass(cls):
        cls.service.summary_executor.shutdown(wait=True)
        for handler in list(cls.service.audit_logger.handlers):
            handler.close()
            cls.service.audit_logger.removeHandler(handler)
        cls.tmp.cleanup()

    def setUp(self):
        self.service.sessions.clear()
        self.service.file_qa_sessions.clear()
        # Test endpoint logic deterministically, not AnyIO's worker scheduler.
        async def inline_worker(func, *args, **kwargs):
            return func(*args)
        worker = patch("anyio.to_thread.run_sync", side_effect=inline_worker)
        worker.start()
        self.addCleanup(worker.stop)

    async def test_json_and_sse_share_verified_pipeline(self):
        service = self.service
        result = {"status": "success", "mode": "rag", "response": "证据不足",
                  "sources": [], "grounding": {"status": "rejected"}, "pipeline": {}}
        with patch.object(service, "get_user_identity", return_value="alice"), patch.object(
            service, "answer_question", return_value=result
        ) as answer:
            request = service.ChatRequest(prompt="question")
            self.assertEqual(await service.chat_endpoint(request, "Bearer test"), result)
            response = await service.chat_stream_endpoint(request, "Bearer test")
            frames = [frame async for frame in response.body_iterator]
        events = [json.loads(frame.removeprefix("data: ").strip()) for frame in frames]
        self.assertEqual([e["type"] for e in events], ["status", "delta", "done"])
        self.assertEqual(events[1]["content"], "证据不足")
        self.assertEqual(events[2]["grounding"]["status"], "rejected")
        self.assertEqual(answer.call_count, 2)
        self.assertEqual(set(service.sessions), {"alice"})

    async def test_missing_auth_rejected_before_query(self):
        service = self.service
        with patch.object(service, "answer_question") as answer:
            with self.assertRaises(service.HTTPException) as error:
                await service.chat_endpoint(service.ChatRequest(prompt="question"), None)
            self.assertEqual(error.exception.status_code, 401)
            answer.assert_not_called()

    async def test_background_control_is_user_scoped(self):
        service = self.service
        try:
            with patch.object(service, "get_user_identity", return_value="alice"):
                result = await service.background_control_endpoint(
                    service.BackgroundControlRequest(paused=True), "Bearer alice")
                self.assertEqual(result, {"paused": True})
            with patch.object(service, "get_user_identity", return_value="bob"):
                self.assertEqual(await service.background_status_endpoint("Bearer bob"), {"paused": False})
        finally:
            service.set_background_paused("alice", False)

    async def test_short_file_qa_verifies_fulltext(self):
        service = self.service
        with patch.object(service, "get_user_identity", return_value="alice"), patch.object(
            service, "convert_file_to_markdown", return_value=("a.txt", "source text", None)
        ), patch.object(service, "plan_query", return_value={"query": "resolved"}), patch.object(
            service, "grounded_answer", return_value={"answer": "verified", "sources": [],
                                                     "grounding": {"status": "model_checked"}}
        ) as checked:
            result = await service.file_qa_endpoint(
                service.FileQuestionRequest(hash="a", question="question"), "Bearer test")
        self.assertEqual(result["mode"], "full")
        self.assertEqual(checked.call_args.args[0], "resolved")
        self.assertEqual(checked.call_args.args[1][0]["text"], "source text")


if __name__ == "__main__":
    unittest.main()
