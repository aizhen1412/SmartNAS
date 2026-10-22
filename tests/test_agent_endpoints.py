"""Endpoint regression with isolated task persistence and no external calls."""
import importlib
import inspect
import asyncio
import threading
from contextlib import nullcontext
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
        self.inline_worker_patch = worker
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

    async def test_summary_only_enqueues_background_work(self):
        service = self.service
        paths = {route.path for route in service.app.routes}
        self.assertNotIn("/api/agent/summarize", paths)
        self.assertIn("/api/agent/summarize/start", paths)
        task = {"id": "task-1", "status": "pending"}
        with patch.object(service, "get_user_identity", return_value="alice"), patch.object(
            service, "enqueue_summary", return_value=task
        ) as enqueue, patch.object(service, "run_summary") as run:
            result = await service.start_summarize_endpoint(
                service.SummarizeRequest(hash="abc", force=True), "Bearer test")
        self.assertEqual(result, task)
        enqueue.assert_called_once_with("abc", "Bearer test", True)
        run.assert_not_called()

    async def test_lifespan_shutdown_cancels_queued_tasks_and_closes_executor(self):
        service = self.service
        task = {"id": "pending", "status": "pending"}
        try:
            with patch.object(service, "summary_executor") as executor, patch.dict(
                service.summary_tasks, {"pending": task}, clear=True
            ), patch.dict(service.index_tasks, {}, clear=True), patch.object(
                service, "persist_summary_task"
            ) as persist:
                async with service.lifespan(service.app):
                    service.set_background_paused("alice", True)
                executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
                self.assertEqual(task["status"], "cancelled")
                persist.assert_called_once_with(task)
                self.assertTrue(service.background_stopping())
        finally:
            service.reset_background_shutdown()

    async def test_blocking_endpoints_use_fastapi_worker_threads(self):
        for name in ('markdown_endpoint', 'summarize_missing_endpoint', 'index_missing_endpoint',
                     'index_status_endpoint', 'summarize_tasks_endpoint', 'retry_summarize_endpoint'):
            self.assertFalse(inspect.iscoroutinefunction(getattr(self.service, name)), name)

    async def test_slow_markdown_does_not_block_health_request(self):
        import httpx
        self.inline_worker_patch.stop()
        service = self.service
        started, release = threading.Event(), threading.Event()
        def slow(*args):
            started.set()
            if not release.wait(3): raise RuntimeError('test timeout')
            return 'a.txt', 'text', False
        with patch.object(service, 'get_user_identity', return_value='alice'), patch.object(
            service, 'convert_file_to_markdown', side_effect=slow
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service.app), base_url='http://test') as client:
                request = asyncio.create_task(client.get('/api/agent/markdown/a', headers={'Authorization': 'Bearer test'}))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    health = await asyncio.wait_for(client.get('/api/agent/health'), 1)
                    self.assertEqual(health.status_code, 200)
                finally:
                    release.set()
                    response = await asyncio.wait_for(request, 5)
                self.assertEqual(response.status_code, 200)

    async def test_partial_summary_retry_skips_completed_stages(self):
        service = self.service
        with patch.object(service, 'convert_file_to_markdown', return_value=('a.txt', 'text', True)), patch.object(
            service, 'build_summary', return_value='summary'
        ) as summary, patch.object(service, 'build_tags', return_value=['tag']) as tags, patch.object(
            service, 'update_core_summary'
        ) as write_summary, patch.object(service, 'update_core_tags') as write_tags, patch.object(
            service, 'index_markdown_for_rag', side_effect=[RuntimeError('offline'), 2]
        ) as vector, patch.object(service, 'rebuild_keyword_index', return_value={'indexed_chunks': 2}) as keyword, patch.object(
            service, 'request_metadata_sync'
        ):
            first = service.run_summary('a', 'Bearer test')
            self.assertEqual(first['status'], 'partial_success')
            self.assertEqual(first['failed_stage'], 'vector')
            self.assertEqual(first['stages']['summary_write']['status'], 'success')
            second = service.run_summary('a', 'Bearer test', resume=first)
            self.assertEqual(second['status'], 'success')
            for completed in (summary, tags, write_summary, write_tags):
                self.assertEqual(completed.call_count, 1)
            self.assertEqual(vector.call_count, 2)
            self.assertEqual(keyword.call_count, 1)

    async def test_keyword_only_failure_and_retry_do_not_reindex_vectors(self):
        service = self.service
        with patch.object(service, 'find_missing_index_files', return_value={'missing': [{'hash': 'a'}], 'skipped_unsupported': []}), patch.object(
            service, 'vector_batch', side_effect=lambda token: nullcontext()
        ), patch.object(service, 'rebuild_index_for_file', return_value={'hash': 'a', 'indexed': True}) as vector, patch.object(
            service, 'rebuild_keyword_index', side_effect=[RuntimeError('keyword offline'), {'indexed_chunks': 2}]
        ), patch.object(service, 'request_metadata_sync'):
            first = service.rebuild_indexes('Bearer test')
            self.assertEqual(first['status'], 'partial_success')
            self.assertIn('error', first['keyword'])
            second = service.rebuild_indexes('Bearer test', retry_result=first)
            self.assertEqual(second['status'], 'success')
            self.assertEqual(vector.call_count, 1)

    async def test_summary_retry_after_model_change_reindexes_without_regenerating_summary(self):
        service = self.service
        with patch.object(service, 'convert_file_to_markdown', return_value=('a.txt', 'text', True)), patch.object(
            service, 'build_summary', return_value='summary'
        ) as summary, patch.object(service, 'build_tags', return_value=['tag']), patch.object(
            service, 'update_core_summary'
        ), patch.object(service, 'update_core_tags'), patch.object(
            service, 'index_markdown_for_rag', return_value=2
        ) as vector, patch.object(service, 'rebuild_keyword_index', side_effect=[RuntimeError('offline'), {}]), patch.object(
            service, 'request_metadata_sync'
        ):
            with patch.object(service, 'embedding_profile', return_value='old-model'):
                first = service.run_summary('a', 'Bearer test')
            with patch.object(service, 'embedding_profile', return_value='new-model'):
                second = service.run_summary('a', 'Bearer test', resume=first)
            self.assertEqual(second['status'], 'success')
            self.assertEqual(vector.call_count, 2)
            self.assertEqual(summary.call_count, 1)

    async def test_index_retry_after_model_change_scans_new_namespace(self):
        service = self.service
        with patch.object(service, 'find_missing_index_files', return_value={'missing': [{'hash': 'a'}], 'skipped_unsupported': []}), patch.object(
            service, 'vector_batch', side_effect=lambda token: nullcontext()
        ), patch.object(service, 'rebuild_index_for_file', return_value={'hash': 'a', 'indexed': True}) as vector, patch.object(
            service, 'rebuild_keyword_index', return_value={}
        ), patch.object(service, 'request_metadata_sync'):
            result = service.rebuild_indexes('Bearer test', retry_result={'embedding_profile': 'old-model', 'failed': [], 'keyword': {}})
            self.assertEqual(result['status'], 'success')
            self.assertEqual(vector.call_count, 1)

    async def test_missing_auth_rejected_before_query(self):
        service = self.service
        with patch.object(service, "answer_question") as answer:
            with self.assertRaises(service.HTTPException) as error:
                await service.chat_endpoint(service.ChatRequest(prompt="question"), None)
            self.assertEqual(error.exception.status_code, 401)
            answer.assert_not_called()

    async def test_batch_poll_can_find_old_tasks_without_leaking_other_owners_or_large_results(self):
        service = self.service
        tasks = {str(i): {'id': str(i), 'hash': str(i), 'owner': 'alice', 'result': 'large', 'status': 'running'} for i in range(250)}
        tasks['private'] = {'id': 'private', 'owner': 'bob', 'result': 'secret'}
        with patch.object(service, 'get_user_identity', return_value='alice'), patch.dict(service.summary_tasks, tasks, clear=True):
            result = service.summarize_tasks_endpoint('Bearer test', ids='0,1,private', compact=True)
            self.assertEqual({task['id'] for task in result['tasks']}, {'0', '1'})
            self.assertTrue(all('result' not in task for task in result['tasks']))
            with self.assertRaises(service.HTTPException) as error:
                service.summarize_tasks_endpoint('Bearer test', ids=','.join(str(i) for i in range(201)), compact=True)
            self.assertEqual(error.exception.status_code, 400)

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
