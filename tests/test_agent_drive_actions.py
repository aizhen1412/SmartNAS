import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from agent import drive_actions as actions
from agent.schemas import ActionDecision


class DriveActionTests(unittest.TestCase):
    def setUp(self):
        self.file = dict(hash="a"*64, name="notes.txt", directory="/", uploadTime=1234)
        self.addCleanup(actions.discard_actions, "token")
        fetch = patch.object(actions, "fetch_all_user_files", return_value=[self.file])
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        client = patch.object(actions, "_core", return_value=[{"path":"/notes"}])
        self.core = client.start()
        self.addCleanup(client.stop)

    def test_only_explicit_confirmation_can_move_to_trash(self):
        request = actions.propose("token", "delete", [self.file])
        self.core.assert_not_called()
        self.assertNotIn("hash", request["files"][0])
        for invalid in [1, "true", None]:
            with self.assertRaises(ValidationError):
                ActionDecision(id=request["id"], confirmed=invalid)
        with self.assertRaises(HTTPException):
            actions.decide("different", request["id"], True)
        self.core.assert_not_called()
        result = actions.decide("token", request["id"], True)
        self.assertEqual(result["count"], 1)
        self.core.assert_called_once_with("token", "POST", "/api/delete", hash=self.file["hash"],
                                           ifUploaded=1234, ifDir="/", ifName="notes.txt")
        with self.assertRaises(HTTPException):
            actions.decide("token", request["id"], True)

    def test_cancel_and_expiry_never_modify_files(self):
        key = actions.propose("token", "delete", [self.file])["id"]
        actions.decide("token", key, False)
        with self.assertRaises(HTTPException):
            actions.decide("token", key, True)
        with patch.object(actions.time, "monotonic", return_value=0):
            key = actions.propose("token", "delete", [self.file])["id"]
        with patch.object(actions.time, "monotonic", return_value=301), self.assertRaises(HTTPException):
            actions.decide("token", key, True)
        self.core.assert_not_called()

    def test_renamed_or_replaced_file_invalidates_proposal(self):
        for changed in [dict(uploadTime=888), dict(name="changed.txt"), dict(directory="/other")]:
            key = actions.propose("token", "delete", [self.file])["id"]
            self.fetch.return_value = [{**self.file, **changed}]
            with self.assertRaises(HTTPException):
                actions.decide("token", key, True)
        self.core.assert_not_called()

    def test_move_only_uses_confirmed_destination(self):
        request = actions.propose("token", "move", [self.file], "notes")
        self.assertEqual(request["target"], "/notes")
        self.assertFalse(request["create"])
        self.assertFalse(any(call.args[1]=="POST" for call in self.core.call_args_list))
        request["target"] = "/another"
        actions.decide("token", request["id"], True)
        self.assertEqual(self.core.call_args.kwargs["dir"], "/notes")
        self.assertEqual(self.core.call_args.args[2], "/api/move")

    def test_rejects_purge_outside_path_and_collision(self):
        with self.assertRaises(ValueError):
            actions.propose("token", "purge", [self.file])
        with self.assertRaises(ValueError):
            actions.propose("token", "move", [self.file], "../outside")
        proposal = actions.propose("token", "move", [self.file], "/notes")
        self.fetch.return_value = [self.file, {**self.file, "hash":"b"*64, "directory":"/notes"}]
        with self.assertRaises(HTTPException):
            actions.decide("token", proposal["id"], True)
        self.assertFalse(any(call.args[1]=="POST" for call in self.core.call_args_list))

    def test_named_commands_skip_model_but_still_require_confirmation(self):
        from agent import file_intent
        with patch.object(file_intent, "fetch_all_user_files", return_value=[self.file]), patch.object(
            file_intent, "create_chat_completion", side_effect=AssertionError("unexpected model call")
        ):
            result = file_intent.explore_files("把 notes.txt 移到 notes 文件夹", [], "token", None)
            self.assertEqual(result["proposal"]["target"], "/notes")
            result = file_intent.explore_files("删除 notes.txt", [], "token", None)
            self.assertEqual(result["proposal"]["action"], "delete")
        self.assertFalse(any(call.args[1]=="POST" for call in self.core.call_args_list))

    def test_no_fast_action_on_ambiguous_or_negated_request(self):
        from agent.file_intent import exact_command
        files = {"a": self.file, "b": {**self.file, "directory":"/docs"}}
        for prompt in ["不要删除 notes.txt", "删除 notes.txt", "删除 notes.txt 吗？", "刚才删除了哪些文件"]:
            self.assertIsNone(exact_command(prompt, [], files, {"a":1, "b":2}))
