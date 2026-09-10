import threading
import unittest
from unittest.mock import Mock, patch

from agent import rag_store, resource_control


class ResourceTests(unittest.TestCase):
    def tearDown(self):
        resource_control.set_background_paused("alice", False)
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
        resource_control.wait_background()

    def test_embedding_batches_obey_limit(self):
        if rag_store.np is None:
            self.skipTest("numpy unavailable")
        model = Mock()
        model.encode.side_effect = lambda texts, **kw: [[1., 0.]] * len(texts)
        with patch.object(rag_store, "get_embedding_model", return_value=model), patch.object(
            rag_store, "EMBEDDING_BATCH_SIZE", 2
        ), patch.object(rag_store, "wait_background") as checkpoint:
            result = rag_store.encode_texts(["a", "b", "c", "d", "e"])
        self.assertEqual(result.shape, (5, 2))
        self.assertEqual([len(call.args[0]) for call in model.encode.call_args_list], [2, 2, 1])
        self.assertEqual(checkpoint.call_count, 3)
