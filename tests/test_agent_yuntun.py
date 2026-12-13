import asyncio
import json
import unittest
from unittest.mock import patch

from agent import drive_actions, file_intent, reply_stream, system_metrics


class FolderCommands(unittest.TestCase):
    def test_folder_proposals_require_confirmation(self):
        with patch.object(drive_actions, "_core", side_effect=[
            [{"path": "/旅行"}], {"version": "a"*64, "folders": 2, "files": 1},
        ]) as api:
            result = file_intent.explore_files("把旅行文件夹删掉", [], "t", None)
            proposal = result["proposal"]
            self.assertEqual(proposal["target"], "/旅行")
            self.assertEqual(proposal["folderCount"], 1)
            self.assertEqual(drive_actions.decide("t", proposal["id"], False)["count"], 0)
            self.assertEqual(api.call_count, 2)
            self.assertTrue(all(call.args[1]=="GET" for call in api.call_args_list))

    def test_root_and_ambiguous_directory_are_not_accepted(self):
        with patch.object(drive_actions, "directories", return_value={"/a/照片","/b/照片","/"}):
            for path in ["/", "../照片", "照片", ""]:
                with self.assertRaises(ValueError):
                    drive_actions.propose_folder("t", path)

    def test_driver_unsupported_measurements(self):
        self.assertIsNone(system_metrics._number("[N/A]"))
        self.assertEqual(system_metrics._number("0"), 0)
        with patch("agent.system_metrics.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(system_metrics._gpus(), [])


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_is_not_buffered_until_done(self):
        import threading
        release = threading.Event()
        def run(emit):
            emit("delta", content="早")
            self.assertTrue(release.wait(2))
            emit("delta", content="安")
            return dict(response="早安", mode="chat", sources=[], grounding={})
        iterator = reply_stream.chat_events(run)
        self.assertIn('status', await anext(iterator))
        self.assertIn('早', await anext(iterator))
        release.set()
        self.assertIn('安', await anext(iterator))
        self.assertIn('done', await anext(iterator))
        await iterator.aclose()

    def test_incremental_json_does_not_leak_commands_or_encoded_quotes(self):
        for obj in [{"action":"finish","answer":'你好，"云吞"。\n☁️😀', "ids":[1]},
                    {"action":"delete_folder","path":"/x"}]:
            pieces = []
            raw = json.dumps(obj)
            with patch.object(reply_stream,"stream_chat_completion", return_value=iter(raw)):
                reply_stream.reply_text([], lambda kind,content: pieces.append(content), structured=True)
            self.assertEqual("".join(pieces), obj.get("answer",""))
