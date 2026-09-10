"""Black-box regression test for the SmartNAS Core HTTP API.

It starts an isolated Core instance with a temporary database and data
directory, so it never touches the developer's local files or login state.
"""

import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class CoreApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path("build/bin/SmartNAS").resolve()
        if not cls.binary.exists():
            raise unittest.SkipTest(f"Core binary not found: {cls.binary}")
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tempdir.name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        config = {
            "core_host": "127.0.0.1",
            "core_port": cls.port,
            "agent_port": cls.port + 1,
            "database_path": str(cls.root / "smartnas.db"),
            "data_dir": str(cls.root / "data"),
            "web_dir": str(Path(__file__).resolve().parents[1] / "web"),
            "upload_chunk_size": 1024,
            "upload_concurrency": 1,
            "jwt_secret": "isolated-test-secret-not-for-real-deployment",
        }
        cls.config_path = cls.root / "config.json"
        cls.config_path.write_text(json.dumps(config), encoding="utf-8")
        cls.process = subprocess.Popen(
            [str(cls.binary), str(cls.config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        for _ in range(40):
            try:
                if cls.request("GET", "/ping")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        cls.tearDownClass()
        raise RuntimeError("Core did not start for integration tests")

    @classmethod
    def tearDownClass(cls):
        process = getattr(cls, "process", None)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        tempdir = getattr(cls, "tempdir", None)
        if tempdir:
            tempdir.cleanup()

    @classmethod
    def request(cls, method, path, body=None, headers=None):
        request = Request(cls.base_url + path, data=body, method=method, headers=headers or {})
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def request_json(self, method, path, body=None, headers=None):
        status, text = self.request(method, path, body, headers)
        return status, json.loads(text) if text else {}

    def test_file_lifecycle(self):
        username, password = "integration-user", "integration-password"
        payload = json.dumps({"user": username, "password": password}).encode("utf-8")
        status, _ = self.request("POST", "/register", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)

        status, login = self.request_json("POST", "/login", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        token = login["token"]
        auth = {"Authorization": f"Bearer {token}"}

        status, _ = self.request_json("POST", "/api/folders?path=/docs", headers=auth)
        self.assertEqual(status, 200)

        content = b"SmartNAS integration upload"
        status, uploaded = self.request_json(
            "POST", "/upload", content,
            {**auth, "File-Name": "note.txt", "Directory": "/docs"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(uploaded["hash"], hashlib.sha256(content).hexdigest())
        file_hash = uploaded["hash"]

        status, listing = self.request_json("GET", "/api/list?dir=/docs", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual([(item["name"], item["hash"]) for item in listing["files"]], [("note.txt", file_hash)])

        status, _ = self.request_json("POST", "/api/rename?" + urlencode({"hash": file_hash, "name": "renamed.txt"}), headers=auth)
        self.assertEqual(status, 200)
        status, _ = self.request_json("POST", "/api/move?" + urlencode({"hash": file_hash, "dir": "/archive"}), headers=auth)
        self.assertEqual(status, 200)

        status, listing = self.request_json("GET", "/api/list?dir=/archive", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(listing["files"][0]["name"], "renamed.txt")

        status, _ = self.request_json("POST", "/api/delete?" + urlencode({"hash": file_hash}), headers=auth)
        self.assertEqual(status, 200)
        status, deleted = self.request_json("GET", "/api/list?deleted=1", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(deleted["files"][0]["hash"], file_hash)
        status, _ = self.request_json("POST", "/api/restore?" + urlencode({"hash": file_hash}), headers=auth)
        self.assertEqual(status, 200)

    def test_frontend_state_asset_is_served(self):
        status, content = self.request("GET", "/assets/js/state.js")
        self.assertEqual(status, 200)
        self.assertIn("SmartNASState", content)

    def auth(self):
        user = uuid.uuid4().hex
        payload = json.dumps({"user": user, "password": "integration-password"}).encode()
        self.assertEqual(self.request("POST", "/register", payload)[0], 200)
        status, login = self.request_json("POST", "/login", payload)
        self.assertEqual(status, 200)
        return user, {"Authorization": "Bearer " + login["token"]}

    def upload(self, auth, content, name="test.txt"):
        status, result = self.request_json("POST", "/upload", content, {**auth, "File-Name": name})
        self.assertEqual(status, 200)
        return result["hash"]

    def init_chunks(self, auth, content, chunk_size=5):
        file_hash = hashlib.sha256(content).hexdigest()
        total = (len(content) + chunk_size - 1) // chunk_size
        path = "/api/upload/init?" + urlencode({"hash": file_hash, "total": total, "size": len(content), "chunkSize": chunk_size})
        status, initialized = self.request_json("GET", path, headers=auth)
        self.assertEqual(status, 200)
        headers = {**auth, "File-Name": "chunks.txt", "File-Hash": file_hash,
                   "Total-Chunks": str(total), "File-Size": str(len(content))}
        for i in initialized.get("missing", []):
            self.assertEqual(self.request("POST", "/api/upload/chunk", content[i * chunk_size:(i + 1) * chunk_size],
                {**auth, "File-Hash": file_hash, "Chunk-Index": str(i)})[0], 200)
        return file_hash, headers, path

    def test_transfer_ticket_scope_and_range(self):
        _, auth = self.auth()
        content = b"0123456789"
        file_hash = self.upload(auth, content)
        status, result = self.request_json("POST", f"/api/transfer-ticket?hash={file_hash}&purpose=download", headers=auth)
        self.assertEqual(status, 200)
        ticket = result["ticket"]
        path = f"/download?hash={file_hash}&ticket={ticket}"
        self.assertEqual(self.request("GET", path), (200, content.decode()))
        for requested, expected in [("bytes=2-4", "234"), ("bytes=7-", "789"), ("bytes=-3", "789"), ("bytes=-999", "0123456789")]:
            self.assertEqual(self.request("GET", path, headers={"Range": requested}), (206, expected))
        self.assertEqual(self.request("HEAD", path), (200, ""))
        for invalid in ["bytes=10-", "bytes=5-2", "bytes=-0", "bytes=x-y"]:
            self.assertEqual(self.request("GET", path, headers={"Range": invalid})[0], 416)
        self.assertEqual(self.request("GET", f"/api/preview?hash={file_hash}&ticket={ticket}")[0], 401)
        self.assertEqual(self.request("GET", f"/download?hash={'a' * 64}&ticket={ticket}")[0], 401)
        self.assertEqual(self.request("GET", "/api/v1/me", headers={"Authorization": "Bearer " + ticket})[0], 401)
        _, other = self.auth()
        self.assertEqual(self.request("POST", f"/api/transfer-ticket?hash={file_hash}&purpose=download", headers=other)[0], 404)
        self.request("POST", f"/api/delete?hash={file_hash}", headers=auth)
        self.assertEqual(self.request("GET", path)[0], 404)

    def test_video_not_truncated_and_empty_download(self):
        _, auth = self.auth()
        content = b"v" * (8 * 1024 * 1024 + 17)
        file_hash = self.upload(auth, content, "movie.mp4")
        status, response = self.request("GET", f"/api/preview?hash={file_hash}", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(len(response), len(content))
        empty = self.upload(auth, b"", "empty.txt")
        self.assertEqual(self.request("GET", f"/download?hash={empty}", headers=auth), (200, ""))
        self.assertEqual(self.request("GET", f"/download?hash={empty}", headers={**auth, "Range": "bytes=0-"})[0], 416)

    def test_pagination_search_summary_and_auth(self):
        user, auth = self.auth()
        for name in ["c.txt", "a.txt", "b.txt"]:
            self.upload(auth, name.encode(), name)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("UPDATE files SET summary=? WHERE owner=? AND file_name='b.txt'", ("x" * 250 + "needle", user))
        _, listing = self.request_json("GET", "/api/list?limit=2&sort=name&desc=0", headers=auth)
        self.assertEqual(listing["total"], 3)
        self.assertEqual([f["name"] for f in listing["files"]], ["a.txt", "b.txt"])
        self.assertEqual(len(listing["files"][1]["summary"]), 180)
        _, search = self.request_json("GET", "/api/list?q=needle", headers=auth)
        self.assertEqual(search["total"], 1)
        file_hash = search["files"][0]["hash"]
        _, detail = self.request_json("GET", f"/api/file-info?hash={file_hash}", headers=auth)
        self.assertTrue(detail["summary"].endswith("needle"))
        _, page = self.request_json("GET", "/api/list?limit=2&offset=2&sort=name&desc=0", headers=auth)
        self.assertEqual([f["name"] for f in page["files"]], ["c.txt"])
        self.assertEqual(self.request("GET", "/api/list")[0], 401)
        self.assertEqual(self.request("GET", "/api/list?limit=999", headers=auth)[0], 400)

    def test_concurrent_merge_idempotent_and_resumable(self):
        _, auth = self.auth()
        content = uuid.uuid4().hex.encode()
        file_hash, headers, path = self.init_chunks(auth, content)
        _, resumed = self.request_json("GET", path, headers=auth)
        self.assertEqual(resumed["missing"], [])
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.request("POST", "/api/upload/merge", headers=headers)[0], range(4)))
        self.assertEqual(results, [200] * 4)
        self.assertEqual((self.root / "data" / (file_hash + ".bin")).read_bytes(), content)
        _, listing = self.request_json("GET", "/api/list", headers=auth)
        self.assertEqual(listing["total"], 1)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM files WHERE file_hash=?", (file_hash,)).fetchone()[0], 1)

    def test_metadata_failure_retains_chunks_for_retry(self):
        user, auth = self.auth()
        content = uuid.uuid4().hex.encode()
        file_hash, headers, path = self.init_chunks(auth, content)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute(f"CREATE TRIGGER fail_test_insert BEFORE INSERT ON files WHEN NEW.owner='{user}' BEGIN SELECT RAISE(FAIL,'test failure'); END")
        try:
            self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 500)
            _, resumed = self.request_json("GET", path, headers=auth)
            self.assertEqual(resumed["missing"], [])
        finally:
            with sqlite3.connect(self.root / "smartnas.db") as db:
                db.execute("DROP TRIGGER fail_test_insert")
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)
        self.assertEqual((self.root / "data" / (file_hash + ".bin")).read_bytes(), content)

    def test_bad_hash_does_not_publish(self):
        _, auth = self.auth()
        content = uuid.uuid4().hex.encode()
        file_hash, headers, _ = self.init_chunks(auth, content)
        self.assertEqual(self.request("POST", "/api/upload/chunk", b"wrong", {**auth, "File-Hash": file_hash, "Chunk-Index": "0"})[0], 200)
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 400)
        self.assertFalse((self.root / "data" / (file_hash + ".bin")).exists())

    def test_restart_recovers_existing_chunks(self):
        _, auth = self.auth()
        content = uuid.uuid4().hex.encode()
        file_hash, headers, path = self.init_chunks(auth, content)
        self.process.terminate()
        self.process.wait(timeout=5)
        type(self).process = subprocess.Popen([str(self.binary), str(self.config_path)],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            try:
                if self.request("GET", "/ping")[0] == 200:
                    break
            except OSError:
                time.sleep(.1)
        _, initialized = self.request_json("GET", path, headers=auth)
        self.assertEqual(initialized["missing"], [])
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)
        self.assertEqual((self.root / "data" / (file_hash + ".bin")).read_bytes(), content)

    def test_unwritable_merge_target_does_not_report_success(self):
        user, auth = self.auth()
        content = uuid.uuid4().hex.encode()
        file_hash, headers, _ = self.init_chunks(auth, content)
        temp_id = hashlib.sha256((user + "\n" + file_hash).encode()).hexdigest()
        # A directory at this exact test-only filename deterministically makes open fail,
        # including when tests run as root. It is not a simulated full filesystem.
        target = self.root / "data" / (temp_id + ".merge.tmp")
        target.mkdir()
        try:
            self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 409)
            self.assertFalse((self.root / "data" / (file_hash + ".bin")).exists())
        finally:
            target.rmdir()
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
