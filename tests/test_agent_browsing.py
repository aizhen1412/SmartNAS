from io import BytesIO
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException
from PIL import Image

from agent import file_intent, thumbnails


class BrowsingTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.files = [{"hash": "a", "name": "预算.txt"}, {"hash": "b", "name": "草稿.txt"}]
        listing = patch.object(file_intent, "fetch_all_user_files", return_value=self.files)
        self.addCleanup(listing.stop)
        listing.start()

    def run_model(self, *calls, history=None, photos_only=False):
        with patch.object(file_intent, "create_chat_completion", side_effect=[json.dumps(x) for x in calls]) as llm:
            result = file_intent.explore_files("找一下", history, "auth", self.reader, photos_only)
        return result, llm

    def test_reads_unindexed_documents_and_never_accepts_external_paths(self):
        self.reader.convert.return_value = ("预算.txt", "预算十二万元", False)
        result, llm = self.run_model({"action": "read", "ids": ["/tmp/external"]},
                                     {"action": "read", "ids": [99]},
                                     {"action": "read", "ids": [1]},
                                     {"action": "finish", "answer": "十二万元", "ids": [1, 1]})
        self.reader.convert.assert_called_once_with("a", "auth")
        self.assertEqual(len(result["sources"]), 1)
        self.assertEqual(result["sources"][0]["source"], "opened")
        self.assertIn("预算十二万元", llm.call_args.args[0][-1]["content"][0]["text"])

    def test_screen_order_can_only_reference_active_files(self):
        call = json.dumps({"action": "finish", "answer": "找到了", "ids": [1]})
        with patch.object(file_intent, "create_chat_completion", return_value=call) as llm:
            result = file_intent.explore_files("左边第一个", [], "auth", self.reader, visible=["b", "a", "foreign"])
        context = json.loads(llm.call_args.args[0][1]["content"])
        self.assertEqual(context["screen"], [1, 2])
        self.assertEqual(file_intent.source_order(result["sources"]), ["b"])

    def test_previous_order_keeps_deleted_positions(self):
        prior = [{"role": "assistant", "content": "结果", "refs": ["b", "removed", "a"]}]
        result, llm = self.run_model({"action": "finish", "answer": "第一项", "ids": [2]}, history=prior)
        self.assertEqual(json.loads(llm.call_args.args[0][1]["content"])["previous"], [2, None, 1])
        self.assertEqual(file_intent.source_order(result["sources"]), ["b"])

    def test_browse_beyond_first_page(self):
        self.files.append({"name": "目标.txt", "hash": "c"})
        with patch.object(file_intent, "RAG_CANDIDATES", 2):
            result, _ = self.run_model({"action": "read", "ids": [3]},
                                       {"action": "list", "offset": 2},
                                       {"action": "finish", "answer": "找到了", "ids": [3]})
        self.reader.convert.assert_not_called()
        self.assertEqual(file_intent.source_order(result["sources"]), ["c"])

    def test_search_drops_inactive_index_entries(self):
        hits = [{"hash": "c", "text": "deleted text"}, {"hash": "b", "text": "visible text"}]
        with patch.object(file_intent, "search_documents", return_value={"results": hits}):
            _, llm = self.run_model({"action": "search", "query": "草稿"},
                                    {"action": "finish", "answer": "找到了", "ids": [2]})
        info = llm.call_args.args[0][-1]["content"][0]["text"]
        self.assertIn("visible text", info)
        self.assertNotIn("deleted text", info)

    def test_open_photo_without_summary_and_exclude_video(self):
        self.files[:] = [{"hash": "a", "name": "photo.JPG"}, {"hash": "b", "name": "clip.mp4"}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "download.jpg"
            Image.new("RGB", (64, 32)).save(path)
            self.reader.fetch_metadata.return_value = ("photo.JPG", ".jpg")
            self.reader.download.return_value = path
            self.reader.fallback_markdown.return_value = "EXIF"
            result, llm = self.run_model({"action": "read", "ids": [1]},
                                         {"action": "finish", "answer": "图片", "ids": [1]}, photos_only=True)
            self.assertFalse(path.exists())
            self.assertEqual(result["pipeline"]["opened"], 1)
            messages = llm.call_args.args[0]
            self.assertNotIn("clip.mp4", messages[1]["content"])
            self.assertEqual(messages[-1]["content"][1]["type"], "image_url")

    def test_thumbnail_always_checks_ownership_and_deletion(self):
        key = "f" * 64
        thumbnails._previews.pop((key, 720), None)
        self.addCleanup(thumbnails._previews.pop, (key, 720), None)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "copy.jpg"
            Image.new("RGB", (1200, 800)).save(path)
            self.reader.download.return_value = path
            self.reader.fetch_metadata.side_effect = [("pic.jpg", ".jpg"), HTTPException(404, "deleted")]
            response = thumbnails.thumbnail(self.reader, key, "alice")
            self.assertEqual(response.media_type, "image/jpeg")
            self.assertFalse(path.exists())
            with self.assertRaises(HTTPException):
                thumbnails.thumbnail(self.reader, key, "bob")
            self.reader.fetch_metadata.assert_called_with(key, "bob")
            self.reader.download.assert_called_once_with(key, "alice", ".jpg")

    def test_photo_variants_preserve_orientation_and_revalidate_cache(self):
        key = "d" * 64
        with tempfile.TemporaryDirectory() as folder:
            def copy(*args):
                path = Path(folder) / "sample.jpg"
                orientation = Image.Exif()
                orientation[274] = 6
                Image.new("RGB", (3000, 1500)).save(path, exif=orientation)
                return path
            self.reader.download.side_effect = copy
            self.reader.fetch_metadata.return_value = ("sample.jpg", ".jpg")
            for edge in (720, 1440, 2048):
                self.addCleanup(thumbnails._previews.pop, (key, edge), None)
                response = thumbnails.thumbnail(self.reader, key, "t", edge)
                with Image.open(BytesIO(response.body)) as picture:
                    self.assertEqual(picture.size, (edge // 2, edge))
                self.assertEqual(response.body, thumbnails.thumbnail(self.reader, key, "t", edge).body)
            self.assertEqual(self.reader.download.call_count, 3)
            self.assertEqual(self.reader.fetch_metadata.call_count, 6)
            self.reader.fetch_metadata.side_effect = HTTPException(404)
            with self.assertRaises(HTTPException):
                thumbnails.thumbnail(self.reader, key, "t", 1440)
            with self.assertRaises(HTTPException) as exc:
                thumbnails.thumbnail(self.reader, key, "t", 10000)
            self.assertEqual(exc.exception.status_code, 400)

    def test_preview_preserves_alpha_and_does_not_flatten_animation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.png"
            frame = Image.new("RGBA", (100, 60), (0, 0, 255, 80))
            frame.save(path)
            data, _ = thumbnails._resize(path, 1440)
            with Image.open(BytesIO(data)) as result:
                self.assertEqual(result.getpixel((0, 0))[3], 80)
            frame.save(path, save_all=True, append_images=[Image.new("RGBA", frame.size, "red")])
            self.assertIsNone(thumbnails._resize(path, 1440))
