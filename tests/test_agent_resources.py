import threading
import unittest
import subprocess
import sys
import os
from unittest.mock import Mock, patch

from agent import rag_store, resource_control


class ResourceTests(unittest.TestCase):
    def tearDown(self):
        resource_control.reset_background_shutdown()
        resource_control.set_background_owner()

    def test_pause_scoped_to_background_owner(self):
        resource_control.set_background_paused("alice", True)
        resource_control.set_background_owner("bob")
        resource_control.wait_background()
        resource_control.set_background_owner()
        resource_control.wait_background()
        self.assertEqual(resource_control.background_status("alice"), {"paused": True})
        self.assertEqual(resource_control.background_status("bob"), {"paused": False})

    def test_paused_cancel_does_not_block(self):
        event = threading.Event()
        event.set()
        resource_control.set_background_owner("alice", event)
        resource_control.set_background_paused("alice", True)
        with self.assertRaises(resource_control.BackgroundCancelled):
            resource_control.wait_background()

    def test_shutdown_wakes_paused_worker_and_allows_process_exit(self):
        code = '''
import threading
from concurrent.futures import ThreadPoolExecutor
from agent.resource_control import *
ready = threading.Event()
def job():
    set_background_owner("owner")
    ready.set()
    try:
        wait_background()
    except BackgroundCancelled:
        return "cancelled"
set_background_paused("owner", True)
pool = ThreadPoolExecutor(max_workers=1)
future = pool.submit(job)
assert ready.wait(2)
request_background_shutdown()
assert future.result(timeout=2) == "cancelled"
pool.shutdown(wait=True, cancel_futures=True)
'''
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_embedding_batches_obey_limit(self):
        if rag_store.np is None:
            self.skipTest("numpy unavailable")
        model = Mock()
        model.encode.side_effect = lambda texts, **kw: [[1., 0.]] * len(texts)
        with patch.object(rag_store, "get_embedding_model", return_value=model), patch.object(
            rag_store, "EMBEDDING_BATCH_SIZE", 2
        ), patch.object(rag_store, "split_token_windows", side_effect=lambda text, *args: [text]
        ), patch.object(rag_store, "wait_background") as checkpoint:
            result = rag_store.encode_texts(["a", "b", "c", "d", "e"])
        self.assertEqual(result.shape, (5, 2))
        self.assertEqual([len(call.args[0]) for call in model.encode.call_args_list], [2, 2, 1])
        self.assertEqual(checkpoint.call_count, 4)
