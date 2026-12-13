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
import os
import base64
import hmac
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class CoreApiIntegrationTests(unittest.TestCase):
    @classmethod
    def start_core(cls):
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
        cls.env = {**os.environ, "SMARTNAS_OWNER": "integration-user",
                   "SMARTNAS_OWNER_PASSWORD": "integration-password",
                   "SMARTNAS_JWT_SECRET": config["jwt_secret"]}
        cls.process = subprocess.Popen(
            [str(cls.binary), str(cls.config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            env=cls.env,
        )
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        for _ in range(40):
            try:
                if cls.request("GET", "/ping")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        cls.stop_core()
        raise RuntimeError("Core did not start for integration tests")

    @classmethod
    def stop_core(cls):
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

    def setUp(self):
        self.start_core()

    def tearDown(self):
        self.stop_core()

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

    def restart_core(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        type(self).process = subprocess.Popen([str(self.binary), str(self.config_path)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
        for _ in range(40):
            try:
                if self.request("GET", "/ping")[0] == 200:
                    return
            except OSError:
                time.sleep(.1)
        self.fail("Core restart failed")

    def test_upload_directory_changed_before_commit(self):
        _, auth = self.auth()
        self.request("POST", "/api/folders?path=/before", headers=auth)
        content = b"directory changed during upload"
        file_hash, headers, path = self.init_chunks(auth, content)
        headers['Directory'] = '/before'
        self.request("POST", "/api/folders/rename?path=/before&name=after", headers=auth)
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 409)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM files').fetchone()[0], 0)
        self.assertEqual(self.request_json('GET', path, headers=auth)[1]['missing'], [])
        headers['Directory'] = '/after'
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)
        self.assertEqual(self.request_json('GET', '/api/list?dir=/after', headers=auth)[1]['files'][0]['hash'], file_hash)

    def test_parallel_chunks_use_one_data_file_and_resume_after_restart(self):
        owner, auth = self.auth()
        content = bytes(range(256)) * 1024
        file_hash = hashlib.sha256(content).hexdigest()
        chunk_size = 4096
        total = len(content) // chunk_size
        url = '/api/upload/init?' + urlencode(dict(hash=file_hash, size=len(content), chunkSize=chunk_size, total=total))
        self.assertEqual(self.request('GET', url, headers=auth)[0], 200)
        def write(index):
            return self.request('POST', '/api/upload/chunk', content[index*chunk_size:(index+1)*chunk_size],
                                {**auth, 'File-Hash': file_hash, 'Chunk-Index': str(index)})[0]
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(write, range(total // 2))), [200] * (total // 2))
        session = self.root / 'data' / '.uploads' / hashlib.sha256((owner+'\n'+file_hash).encode()).hexdigest()
        self.assertEqual({p.name for p in session.iterdir()}, {'data.part', 'state', 'done'})
        self.assertEqual((session / 'data.part').stat().st_size, len(content))
        self.restart_core()
        self.assertEqual(self.request_json('GET', url, headers=auth)[1]['missing'], list(range(total // 2, total)))
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(write, range(total // 2, total))), [200] * (total // 2))
        inode = (session / 'data.part').stat().st_ino
        headers = {**auth, 'File-Hash': file_hash, 'File-Name': 'parallel.bin', 'Total-Chunks': str(total), 'File-Size': str(len(content))}
        self.assertEqual(self.request('POST', '/api/upload/merge', headers=headers)[0], 200)
        final = self.root / 'data' / (file_hash + '.bin')
        self.assertEqual(final.stat().st_ino, inode)  # Publication did not copy the data.
        self.assertEqual(final.read_bytes(), content)
        self.assertFalse((session / 'data.part').exists())

    def test_pending_publication_is_sealed_and_retryable_after_restart(self):
        owner, auth = self.auth()
        content = b'published but metadata commit failed'
        file_hash, headers, path = self.init_chunks(auth, content)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.execute("CREATE TRIGGER reject_insert BEFORE INSERT ON files BEGIN SELECT RAISE(ABORT, 'test'); END")
        self.assertEqual(self.request('POST', '/api/upload/merge', headers=headers)[0], 500)
        self.restart_core()
        self.assertEqual(self.request_json('GET', path, headers=auth)[1]['missing'], [])
        self.assertEqual(self.request('POST', '/api/upload/chunk', b'wrong',
                                     {**auth, 'File-Hash': file_hash, 'Chunk-Index': '0'})[0], 500)
        self.assertEqual((self.root / 'data' / (file_hash+'.bin')).read_bytes(), content)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.execute('DROP TRIGGER reject_insert')
        self.assertEqual(self.request('POST', '/api/upload/merge', headers=headers)[0], 200)

    def test_expired_upload_cleanup_preserves_live_unknown_and_final_files(self):
        owner, auth = self.auth()
        stale_hash, _, stale_url = self.init_chunks(auth, b'expired upload')
        live_hash, _, _ = self.init_chunks(auth, b'live upload')
        root = self.root / 'data' / '.uploads'
        stale = root / hashlib.sha256((owner+'\n'+stale_hash).encode()).hexdigest()
        live = root / hashlib.sha256((owner+'\n'+live_hash).encode()).hexdigest()
        unknown = root / ('f' * 64)
        unknown.mkdir()
        (unknown / 'notes.txt').write_text('preserve')
        final = self.root / 'data' / ('e' * 64 + '.bin')
        final.write_bytes(b'preserve final')
        old = time.time() - 8 * 86400
        for path in [*stale.iterdir(), stale, *unknown.iterdir(), unknown, final]:
            os.utime(path, (old, old))
        self.restart_core()
        self.assertFalse(stale.exists())
        self.assertTrue(live.exists())
        self.assertTrue((unknown / 'notes.txt').exists())
        self.assertEqual(final.read_bytes(), b'preserve final')
        self.assertTrue(self.request_json('GET', stale_url, headers=auth)[1]['missing'])

    def test_offline_assets_and_direct_child_folders(self):
        _, auth = self.auth()
        for path in ['/A', '/A/child', '/A/child/deep', '/a', '/a/other', "/O'Reilly"]:
            self.assertEqual(self.request('POST', '/api/folders?' + urlencode({'path': path}), headers=auth)[0], 200)
        children = self.request_json('GET', '/api/list?dir=/A', headers=auth)[1]['folders']
        self.assertEqual([folder['path'] for folder in children], ['/A/child'])
        self.assertEqual(self.request_json('GET', '/api/list?deleted=1', headers=auth)[1]['folders'], [])
        html = self.request('GET', '/')[1]
        self.assertNotIn('https://cdn', html)
        for path in ['/assets/vendor/tailwind.min.css', '/assets/vendor/fontawesome/css/all.min.css',
                     '/assets/vendor/fontawesome/webfonts/fa-solid-900.woff2']:
            with urlopen(self.base_url + path, timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertGreater(len(response.read()), 100)
        self.assertEqual(self.request('GET', '/assets/vendor/fontawesome/webfonts/unknown.woff2')[0], 404)

    def test_file_lifecycle(self):
        username, password = "integration-user", "integration-password"
        payload = json.dumps({"user": username, "password": password}).encode("utf-8")
        status, _ = self.request("POST", "/register", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 404)

        status, login = self.request_json("POST", "/login", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        token = login["token"]
        auth = {"Authorization": f"Bearer {token}"}

        status, _ = self.request_json("POST", "/api/folders?path=/docs", headers=auth)
        self.assertEqual(status, 200)

        content = b"SmartNAS integration upload"
        file_hash = self.upload(auth, content, "note.txt", "/docs")
        self.assertEqual(file_hash, hashlib.sha256(content).hexdigest())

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

    def test_restore_rejects_existing_content_without_changing_records(self):
        _, auth = self.auth()
        content = b"restore conflict"
        file_hash = self.upload(auth, content, "old.txt")
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        self.upload(auth, content, "new.txt", "/new")
        with sqlite3.connect(self.root / "smartnas.db") as db:
            before = db.execute("SELECT * FROM files ORDER BY id").fetchall()
        self.assertEqual(self.request("POST", "/api/restore?" + query, headers=auth)[0], 409)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT * FROM files ORDER BY id").fetchall(), before)

    def test_concurrent_restore_only_restores_newest_trash_record(self):
        _, auth = self.auth()
        content = b"multiple trash records"
        for name in ("old.txt", "new.txt"):
            file_hash = self.upload(auth, content, name)
            query = urlencode({"hash": file_hash})
            self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: self.request("POST", "/api/restore?" + query, headers=auth)[0], range(2)))
        self.assertEqual(sorted(statuses), [200, 409])
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT file_name, deleted FROM files ORDER BY id").fetchall(),
                             [("old.txt", 1), ("new.txt", 0)])
        # A later mutation must affect only the one restored active record.
        self.assertEqual(self.request("POST", "/api/rename?" + query + "&name=restored.txt", headers=auth)[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT file_name, deleted FROM files ORDER BY id").fetchall(),
                             [("old.txt", 1), ("restored.txt", 0)])

    def test_restore_and_upload_merge_do_not_create_two_active_records(self):
        _, auth = self.auth()
        content = b"restore versus upload"
        file_hash = self.upload(auth, content)
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        _, headers, _ = self.init_chunks(auth, content, chunk_size=1024 * 1024)
        headers.update({"File-Name": "new.txt", "Directory": "/"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            restore = pool.submit(self.request, "POST", "/api/restore?" + query, headers=auth)
            merge = pool.submit(self.request, "POST", "/api/upload/merge", headers=headers)
            self.assertIn(restore.result()[0], (200, 409))
            self.assertEqual(merge.result()[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files WHERE file_hash = ? AND deleted = 0",
                                        (file_hash,)).fetchone()[0], 1)

    def test_restore_distinguishes_missing_invalid_and_database_failure(self):
        _, auth = self.auth()
        self.assertEqual(self.request("POST", "/api/restore?hash=" + "f" * 64, headers=auth)[0], 404)
        self.assertEqual(self.request("POST", "/api/restore?hash=invalid", headers=auth)[0], 400)
        file_hash = self.upload(auth, b"restore database failure")
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("CREATE TRIGGER reject_restore BEFORE UPDATE OF deleted ON files "
                       "WHEN NEW.deleted = 0 BEGIN SELECT RAISE(ABORT, 'test'); END")
        self.assertEqual(self.request("POST", "/api/restore?" + query, headers=auth)[0], 500)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT deleted FROM files WHERE file_hash = ?", (file_hash,)).fetchone(), (1,))

    def test_purge_keeps_reuploaded_active_file(self):
        _, auth = self.auth()
        content = b"same content, new upload"
        file_hash = self.upload(auth, content, "old.txt")
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        self.upload(auth, content, "new.txt", "/new")
        self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT file_name, deleted FROM files WHERE file_hash = ?",
                                        (file_hash,)).fetchall(), [("new.txt", 0)])
        self.assertEqual((self.root / "data" / (file_hash + ".bin")).read_bytes(), content)
        self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 404)
        self.assertEqual(self.request("GET", "/download?" + query, headers=auth)[0], 200)

    def test_purge_failure_retains_trash_and_allows_retry(self):
        _, auth = self.auth()
        file_hash = self.upload(auth, b"purge failure")
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        blob = self.root / "data" / (file_hash + ".bin")
        saved = blob.with_suffix(".saved")
        blob.rename(saved)
        blob.mkdir()  # unlink must refuse even an empty directory, including as root.
        self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 500)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT deleted FROM files WHERE file_hash = ?",
                                        (file_hash,)).fetchall(), [(1,)])
        blob.rmdir()
        saved.rename(blob)
        self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 200)
        self.assertFalse(blob.exists())
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM files WHERE file_hash = ?",
                                        (file_hash,)).fetchone()[0], 0)

    def test_purge_missing_content_and_legacy_reference(self):
        _, auth = self.auth()
        for legacy in (False, True):
            file_hash = self.upload(auth, f"legacy={legacy}".encode())
            query = urlencode({"hash": file_hash})
            blob = self.root / "data" / (file_hash + ".bin")
            self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
            if legacy:
                with sqlite3.connect(self.root / "smartnas.db") as db:
                    db.execute("INSERT INTO files (file_hash, owner, deleted) VALUES (?, 'legacy-owner', 1)",
                               (file_hash,))
            else:
                blob.unlink()
            self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 200)
            self.assertEqual(blob.exists(), legacy)

    def test_purge_database_failure_does_not_remove_content(self):
        _, auth = self.auth()
        file_hash = self.upload(auth, b"database failure")
        query = urlencode({"hash": file_hash})
        self.assertEqual(self.request("POST", "/api/delete?" + query, headers=auth)[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("CREATE TRIGGER reject_purge BEFORE DELETE ON files BEGIN SELECT RAISE(ABORT, 'test'); END")
        self.assertEqual(self.request("POST", "/api/purge?" + query, headers=auth)[0], 500)
        self.assertTrue((self.root / "data" / (file_hash + ".bin")).exists())
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT deleted FROM files WHERE file_hash = ?", (file_hash,)).fetchone(), (1,))

    def test_folder_paths_are_literal_and_case_sensitive(self):
        _, auth = self.auth()
        for index, (source, neighbor) in enumerate([
                ("/a_", "/ab"), ("/b%", "/bc"), ("/Docs", "/docs")]):
            with self.subTest(source=source):
                for path in (source, source + "/child", neighbor, neighbor + "/child"):
                    self.assertEqual(self.request("POST", "/api/folders?" + urlencode({"path": path}), headers=auth)[0], 200)
                own_hash = self.upload(auth, f"own-{index}".encode(), directory=source + "/child")
                other_hash = self.upload(auth, f"other-{index}".encode(), directory=neighbor + "/child")
                renamed = f"/renamed-{index}"
                self.assertEqual(self.request("POST", "/api/folders/rename?" + urlencode(
                    {"path": source, "name": renamed[1:]}), headers=auth)[0], 200)
                self.assertEqual(self.request("POST", "/api/folders/move?" + urlencode(
                    {"path": renamed, "dir": "/target"}), headers=auth)[0], 200)
                with sqlite3.connect(self.root / "smartnas.db") as db:
                    self.assertEqual(db.execute("SELECT directory FROM files WHERE file_hash = ?", (own_hash,)).fetchone(),
                                     ("/target" + renamed + "/child",))
                    self.assertEqual(db.execute("SELECT directory FROM files WHERE file_hash = ?", (other_hash,)).fetchone(),
                                     (neighbor + "/child",))
                    paths = {row[0] for row in db.execute("SELECT path FROM folders")}
                    self.assertIn(neighbor + "/child", paths)
                    self.assertIn("/target" + renamed + "/child", paths)
                    self.assertNotIn(source + "/child", paths)
                # Recreate an empty source: unrelated neighbors must not block deletion.
                self.assertEqual(self.request("POST", "/api/folders?" + urlencode({"path": source}), headers=auth)[0], 200)
                self.assertEqual(self.request("POST", "/api/folders/delete?" + urlencode({"path": source}), headers=auth)[0], 200)
                self.assertEqual(self.request("POST", "/api/folders/delete?" + urlencode({"path": neighbor}), headers=auth)[0], 409)

    def test_frontend_state_asset_is_served(self):
        status, content = self.request("GET", "/assets/js/state.js")
        self.assertEqual(status, 200)
        self.assertIn("SmartNASState", content)

    def auth(self):
        user = "integration-user"
        payload = json.dumps({"user": user, "password": "integration-password"}).encode()
        status, login = self.request_json("POST", "/login", payload)
        self.assertEqual(status, 200)
        return user, {"Authorization": "Bearer " + login["token"]}

    def upload(self, auth, content, name="test.txt", directory="/"):
        if directory != "/":
            self.assertEqual(self.request("POST", "/api/folders?" + urlencode({"path": directory}), headers=auth)[0], 200)
        file_hash, headers, _ = self.init_chunks(auth, content, chunk_size=1024 * 1024)
        headers.update({"File-Name": quote(name, safe=""), "Directory": quote(directory, safe="")})
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)
        return file_hash

    def test_removed_upload_and_share_routes(self):
        _, auth = self.auth()
        for method, path in [("POST", "/upload"), ("POST", "/api/share/create?hash=" + 'a' * 64),
                             ("GET", "/share/download?token=legacy")]:
            self.assertEqual(self.request(method, path, headers=auth)[0], 404)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='shares'").fetchone())

    def test_batch_uploader_uses_chunks_for_empty_and_small_files(self):
        script = Path(__file__).resolve().parents[1] / "scripts/upload_corpus_to_smartnas.py"
        spec = importlib.util.spec_from_file_location("batch_uploader", script)
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        _, auth = self.auth()
        token = auth["Authorization"].removeprefix("Bearer ")
        for name, content in [("empty.txt", b""), ("small.txt", b"a small file")]:
            source = self.root / name
            source.write_bytes(content)
            result = client.upload_file(self.base_url, token, source, name, "/", 1024)
            self.assertEqual(result["chunks"], 0 if not content else 1)
            self.assertEqual(self.request("GET", f"/download?hash={result['hash']}", headers=auth), (200, content.decode()))

    def test_old_share_records_preserved_but_unreachable(self):
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("CREATE TABLE shares(token TEXT PRIMARY KEY, file_hash TEXT, owner TEXT, expires_at INTEGER, created_time INTEGER)")
            db.execute("INSERT INTO shares VALUES('old-link',?,'integration-user',999999999999999999,0)", ('a' * 64,))
        self.process.terminate()
        self.process.wait(timeout=5)
        type(self).process = subprocess.Popen([str(self.binary), str(self.config_path)],
                                             env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            try:
                if self.request("GET", "/ping")[0] == 200:
                    break
            except OSError:
                time.sleep(.1)
        self.assertEqual(self.request("GET", "/share/download?token=old-link")[0], 404)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT token FROM shares").fetchall(), [('old-link',)])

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
        self.assertEqual(self.request("POST", f"/api/transfer-ticket?hash={file_hash}&purpose=download")[0], 401)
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

    def test_preview_cookie_renewal_is_scoped_and_rejects_expiry(self):
        _, auth = self.auth()
        file_hash = self.upload(auth, b"0123456789", "movie.mp4")
        endpoint = f"/api/transfer-ticket?hash={file_hash}&purpose=preview&cookie=1&secure=1"
        def mint():
            with urlopen(Request(self.base_url + endpoint, method="POST", headers=auth), timeout=3) as response:
                cookie = response.headers["Set-Cookie"]
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Strict", cookie)
                self.assertIn("Path=/api/preview", cookie)
                self.assertIn("Secure", cookie)
                return cookie.split(';')[0]
        cookie = mint()
        url = f"/api/preview?hash={file_hash}"
        self.assertEqual(self.request("GET", url, headers={"Cookie": cookie, "Range": "bytes=2-4"}), (206, "234"))
        self.assertEqual(self.request("GET", f"/download?hash={file_hash}", headers={"Cookie": cookie})[0], 401)
        self.assertEqual(self.request("GET", f"/api/preview?hash={'b' * 64}", headers={"Cookie": cookie})[0], 401)
        self.assertEqual(self.request("GET", "/api/v1/me", headers={"Cookie": cookie})[0], 401)
        name, token = cookie.split('=', 1)
        header, encoded, _ = token.split('.')
        payload = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        payload['exp'] = int(time.time()) - 10
        payload.pop('iat', None)
        body = header.encode() + b'.' + base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b'=')
        signature = hmac.new(self.env['SMARTNAS_JWT_SECRET'].encode(), body, hashlib.sha256).digest()
        expired = name + '=' + (body + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()
        self.assertEqual(self.request("GET", url, headers={"Cookie": expired})[0], 401)
        self.assertEqual(self.request("GET", url, headers={"Cookie": mint(), "Range": "bytes=7-"}), (206, "789"))
        self.request("POST", f"/api/delete?hash={file_hash}", headers=auth)
        self.assertEqual(self.request("POST", endpoint, headers=auth)[0], 404)

    def test_reupload_repairs_missing_and_truncated_content_without_metadata_changes(self):
        owner, auth = self.auth()
        content = b"original complete file"
        file_hash = self.upload(auth, content)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("UPDATE files SET file_name='keep.txt',directory='/keep',summary='keep summary',tags='[\"keep\"]' WHERE file_hash=?", (file_hash,))
            before = db.execute("SELECT * FROM files WHERE file_hash=? AND owner=?", (file_hash, owner)).fetchall()
        path = self.root / "data" / (file_hash + ".bin")
        for missing in [True, False]:
            if missing:
                path.unlink()  # Only this test's temporary blob.
            else:
                path.write_bytes(b"short")
            _, init = self.request_json("GET", f"/api/upload/init?hash={file_hash}&total=1&size={len(content)}&chunkSize=1024", headers=auth)
            self.assertEqual(init['status'], 'missing')
            self.assertEqual(init['missing'], [0])
            self.upload(auth, content, name="should-not-rename.txt", directory="/should-not-move")
            self.assertEqual(path.read_bytes(), content)
            with sqlite3.connect(self.root / "smartnas.db") as db:
                self.assertEqual(db.execute("SELECT * FROM files WHERE file_hash=? AND owner=?", (file_hash, owner)).fetchall(), before)
        _, headers, _ = self.init_chunks(auth, content)
        _, committed = self.request_json("POST", "/api/upload/merge", headers=headers)
        self.assertIs(committed['needsSummary'], False)
        empty_hash = self.upload(auth, b"", "empty.txt")
        empty_path = self.root / "data" / (empty_hash + ".bin")
        empty_path.unlink()
        self.upload(auth, b"", "empty.txt")
        self.assertTrue(empty_path.is_file())
        self.assertEqual(empty_path.stat().st_size, 0)

    def test_tree_confirmation_restore_and_literal_prefix(self):
        _, auth = self.auth()
        root = '/相册_%'
        path = '/api/folders/trash?' + urlencode({'path':root})
        self.assertEqual(self.request('GET', path)[0], 401)
        self.assertEqual(self.request('GET','/api/folders/trash?path=/',headers=auth)[0],400)
        self.request('POST','/api/folders?'+urlencode({'path':root}),headers=auth)
        self.upload(auth,b'one','a.jpg',root+'/内层')
        self.upload(auth,b'outside','b.jpg',root+'2')
        _, plan = self.request_json('GET',path,headers=auth)
        self.assertEqual((plan['folders'],plan['files']),(2,1))
        self.upload(auth,b'two','c.jpg',root)
        self.assertEqual(self.request('POST',path+'&version='+plan['version'],headers=auth)[0],409)
        self.assertEqual(len(self.request_json('GET','/api/v1/files/all',headers=auth)[1]['files']),3)
        _, plan = self.request_json('GET',path,headers=auth)
        self.assertEqual(self.request('POST',path+'&version='+plan['version'],headers=auth)[0],200)
        _, listing = self.request_json('GET','/api/list?deleted=1',headers=auth)
        self.assertEqual(listing['total'],2)
        self.assertEqual(listing['folders'][0]['name'],root)
        self.assertEqual(len(self.request_json('GET','/api/v1/files/all',headers=auth)[1]['files']),1)
        url = '/api/folders/restore?batch='+listing['folders'][0]['batch']
        self.assertEqual(self.request('POST',url,headers=auth)[0],200)
        self.assertEqual(self.request('POST',url,headers=auth)[0],409)
        _, files = self.request_json('GET','/api/v1/files/all',headers=auth)
        self.assertEqual({f['directory'] for f in files['files']},{root,root+'/内层',root+'2'})

    def test_single_file_restore_recreates_deleted_parents(self):
        _, auth = self.auth()
        self.request('POST','/api/folders?path=/test',headers=auth)
        key = self.upload(auth,b'inner','test.txt','/test/sub')
        url = '/api/folders/trash?path=/test'
        _, plan = self.request_json('GET',url,headers=auth)
        self.assertEqual(self.request('POST',url+'&version='+plan['version'],headers=auth)[0],200)
        self.assertEqual(self.request('POST','/api/restore?hash='+key,headers=auth)[0],200)
        _, folders = self.request_json('GET','/api/folders',headers=auth)
        self.assertEqual({f['path'] for f in folders},{'/test','/test/sub'})

    def test_drive_activity_and_snapshot_actions(self):
        _, auth = self.auth()
        path = "/api/v1/activity"
        self.assertEqual(self.request("GET", path)[0], 401)
        key = self.upload(auth, b"hello", name="a b.txt")
        self.request("POST", "/api/folders?path=/docs", headers=auth)
        _, listing = self.request_json("GET", "/api/v1/files/all", headers=auth)
        f = listing["files"][0]
        params = dict(hash=key, ifUploaded=f["uploadTime"], ifName=f["name"], ifDir="/", dir="/docs")
        self.assertEqual(self.request("POST", "/api/move?" + urlencode(params), headers=auth)[0], 200)
        self.assertEqual(self.request("POST", "/api/delete?" + urlencode(params), headers=auth)[0], 409)
        params["ifDir"] = "/docs"
        self.assertEqual(self.request("POST", "/api/delete?" + urlencode(params), headers=auth)[0], 200)
        self.assertEqual(self.request("POST", "/api/restore?hash=" + key, headers=auth)[0], 200)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("INSERT INTO drive_activity(owner,kind,path) VALUES ('other','trash','/other')")
        _, rows = self.request_json("GET", path, headers=auth)
        self.assertEqual([e["kind"] for e in rows["events"]], ["restore","trash","move","mkdir","upload"])
        _, rows = self.request_json("GET", path+"?kind=move&q=docs", headers=auth)
        self.assertEqual(rows["events"][0]["destination"], "/docs/a b.txt")
        self.assertNotIn(key, json.dumps(rows))

    def test_kind_filter_scopes_counts_and_cursors(self):
        _, auth = self.auth()
        for name in ["a.JPG", "b.png", "c.pdf", "d.mp4", "e.zip"]:
            self.upload(auth, name.encode(), name)
        for kind, count in [("photo", 2), ("video", 1), ("doc", 1), ("other", 1)]:
            _, page = self.request_json("GET", "/api/list?kind=" + kind, headers=auth)
            self.assertEqual(page["total"], count)
            self.assertEqual(len(page["files"]), count)
        _, page = self.request_json("GET", "/api/list?kind=photo&limit=1", headers=auth)
        cursor = urlencode({"cursor": page["nextCursor"]})
        self.assertTrue(page["nextCursor"])
        for kind, expected in [("photo", 200), ("video", 400), ("invalid", 400)]:
            url = f"/api/list?kind={kind}&limit=1&{cursor}"
            self.assertEqual(self.request("GET", url, headers=auth)[0], expected)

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

    def test_cursor_paging_handles_ties_and_rejects_wrong_scope(self):
        owner, auth = self.auth()
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.executemany('INSERT INTO files(file_hash,file_name,file_size,upload_time,owner) VALUES(?,?,?,?,?)',
                           [(f'{i:064x}', ['same.txt', 'SAME.txt', '中文.txt'][i % 3], i % 2, 10**18, owner) for i in range(9)])
        for field, column in [('name', 'file_name COLLATE NOCASE'), ('size', 'file_size'), ('time', 'upload_time')]:
            for descending in (0, 1):
                params = {'limit': 2, 'sort': field, 'desc': descending}
                found, first_cursor = [], ''
                for _ in range(10):
                    status, page = self.request_json('GET', '/api/list?' + urlencode(params), headers=auth)
                    self.assertEqual(status, 200)
                    found.extend(f['hash'] for f in page['files'])
                    if not page['nextCursor']:
                        break
                    first_cursor = first_cursor or page['nextCursor']
                    params['cursor'] = page['nextCursor']
                with sqlite3.connect(self.root / 'smartnas.db') as db:
                    direction = 'DESC' if descending else 'ASC'
                    expected = [r[0] for r in db.execute(f'SELECT file_hash FROM files ORDER BY {column} {direction},id {direction}')]
                self.assertEqual(found, expected)
                bad = {**params, 'cursor': first_cursor, 'desc': 1 - descending}
                self.assertEqual(self.request('GET', '/api/list?' + urlencode(bad), headers=auth)[0], 400)

    def test_count_cache_invalidates_for_external_and_api_commits(self):
        owner, auth = self.auth()
        file_hash = self.upload(auth, b'counted file', 'counted.txt')
        for _ in range(8):
            self.assertEqual(self.request_json('GET', '/api/list', headers=auth)[1]['total'], 1)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.execute('INSERT INTO files(file_hash,file_name,file_size,upload_time,owner) VALUES(?,?,?,?,?)',
                       ('f' * 64, 'external.txt', 1, 1, owner))
        for _ in range(8):
            self.assertEqual(self.request_json('GET', '/api/list', headers=auth)[1]['total'], 2)
        self.assertEqual(self.request('POST', '/api/delete?hash=' + file_hash, headers=auth)[0], 200)
        for _ in range(8):
            self.assertEqual(self.request_json('GET', '/api/list', headers=auth)[1]['total'], 1)

    def test_trigram_search_preserves_literal_substrings_and_follows_updates(self):
        owner, auth = self.auth()
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.executemany('INSERT INTO files(file_hash,file_name,file_size,upload_time,owner,summary,tags) VALUES(?,?,?,?,?,?,?)', [
                ('a' * 64, 'ABC_100%.txt', 1, 1, owner, '中文检索 多语言 "quoted" e\u0301 👨‍👩‍👧', '["literal"]'),
                ('b' * 64, 'other.txt', 1, 2, owner, 'unrelated', '[]')])
        for query in ['ABC', '100%', '_', '语', '中文检索', '多语言', '"quoted"', 'e\u0301', '👨‍👩‍👧', 'literal']:
            with sqlite3.connect(self.root / 'smartnas.db') as db:
                expected = {r[0] for r in db.execute('SELECT file_hash FROM files WHERE instr(lower(file_name),lower(?))>0 OR instr(lower(summary),lower(?))>0 OR instr(lower(tags),lower(?))>0', (query,) * 3)}
            status, result = self.request_json('GET', '/api/list?' + urlencode({'q': query}), headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual({f['hash'] for f in result['files']}, expected, query)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.execute('UPDATE files SET summary=? WHERE file_hash=?', ('newneedle', 'b' * 64))
        self.assertEqual(self.request_json('GET', '/api/list?q=newneedle', headers=auth)[1]['total'], 1)
        with sqlite3.connect(self.root / 'smartnas.db') as db:
            db.execute('DELETE FROM files WHERE file_hash=?', ('b' * 64,))
        self.assertEqual(self.request_json('GET', '/api/list?q=newneedle', headers=auth)[1]['total'], 0)

    def test_static_etags_revalidate_and_change_with_content(self):
        web = self.root / 'web'
        (web / 'js').mkdir(parents=True)
        asset = web / 'js' / 'state.js'
        asset.write_text('first-version')
        config = json.loads(self.config_path.read_text())
        config['web_dir'] = str(web)
        self.config_path.write_text(json.dumps(config))
        self.restart_core()
        with urlopen(self.base_url + '/assets/js/state.js') as response:
            etag = response.headers['ETag']
            self.assertEqual(response.read(), b'first-version')
        request = Request(self.base_url + '/assets/js/state.js', headers={'If-None-Match': '"other", W/' + etag})
        with self.assertRaises(HTTPError) as cached:
            urlopen(request)
        self.assertEqual(cached.exception.code, 304)
        self.assertEqual(cached.exception.read(), b'')
        versioned = self.base_url + '/assets/js/state.js?v=' + etag.strip('"')
        with urlopen(versioned) as response:
            self.assertIn('immutable', response.headers['Cache-Control'])
        asset.write_text('other-version')  # Same byte length; ctime/mtime must invalidate it.
        with urlopen(request) as response:
            self.assertNotEqual(response.headers['ETag'], etag)
            self.assertEqual(response.read(), b'other-version')
        with urlopen(Request(self.base_url + '/assets/js/state.js', method='HEAD')) as response:
            self.assertEqual(response.headers['Content-Length'], str(asset.stat().st_size))
            self.assertEqual(response.read(), b'')

    def enable_sync_fault(self, mode):
        library = self.root / 'upload_sync_fault.so'
        source = Path(__file__).with_name('upload_sync_fault.cpp')
        subprocess.run(['c++', '-shared', '-fPIC', str(source), '-o', str(library), '-ldl'], check=True, capture_output=True)
        self.env = {**self.env, 'LD_PRELOAD': str(library), 'SMARTNAS_TEST_SYNC_MODE': mode,
                    'SMARTNAS_TEST_SYNC_TRACE': str(self.root / 'sync.trace')}
        self.restart_core()

    def test_failed_data_sync_is_not_acknowledged_and_retry_recovers(self):
        _, auth = self.auth()
        self.enable_sync_fault('fail-data')
        data = b'durable content'
        digest = hashlib.sha256(data).hexdigest()
        path = '/api/upload/init?' + urlencode({'hash': digest, 'size': len(data), 'chunkSize': len(data), 'total': 1})
        self.assertEqual(self.request('GET', path, headers=auth)[0], 200)
        chunk_headers = {**auth, 'File-Hash': digest, 'Chunk-Index': '0'}
        self.assertEqual(self.request('POST', '/api/upload/chunk', data, chunk_headers)[0], 500)
        self.assertEqual(self.request_json('GET', path, headers=auth)[1]['missing'], [0])
        self.assertEqual(self.request('POST', '/api/upload/chunk', data, chunk_headers)[0], 200)
        self.restart_core()
        self.assertEqual(self.request_json('GET', path, headers=auth)[1]['missing'], [])

    def test_slow_disk_queue_is_bounded_and_does_not_block_ping(self):
        _, auth = self.auth()
        self.enable_sync_fault('slow')
        total = 40
        digest = hashlib.sha256(b'x' * total).hexdigest()
        path = '/api/upload/init?' + urlencode({'hash': digest, 'size': total, 'chunkSize': 1, 'total': total})
        self.assertEqual(self.request('GET', path, headers=auth)[0], 200)
        def write(index):
            return index, self.request('POST', '/api/upload/chunk', b'x', {**auth, 'File-Hash': digest, 'Chunk-Index': str(index)})[0]
        with ThreadPoolExecutor(max_workers=40) as pool:
            futures = [pool.submit(write, i) for i in range(total)]
            time.sleep(.08)
            started = time.perf_counter()
            self.assertEqual(self.request('GET', '/ping')[0], 200)
            self.assertLess(time.perf_counter() - started, .75)
            results = [future.result(timeout=5) for future in futures]
        self.assertTrue(any(status == 503 for _, status in results))
        self.assertTrue(any(status == 200 for _, status in results))
        self.assertTrue(all(status in (200, 503) for _, status in results))
        acknowledged = {i for i, status in results if status == 200}
        self.restart_core()
        missing = set(self.request_json('GET', path, headers=auth)[1]['missing'])
        self.assertEqual(missing, set(range(total)) - acknowledged)
        trace = (self.root / 'sync.trace').read_text()
        self.assertLess(len(trace), 3 * len(acknowledged))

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
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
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
        target = self.root / "data" / ".uploads" / temp_id / "publish.tmp"
        target.mkdir()
        try:
            self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 500)
            self.assertFalse((self.root / "data" / (file_hash + ".bin")).exists())
        finally:
            target.rmdir()
        self.assertEqual(self.request("POST", "/api/upload/merge", headers=headers)[0], 200)

    def test_legacy_account_and_tokens_are_disabled_without_deleting_data(self):
        _, auth = self.auth()
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("INSERT INTO users(username,password_hash) SELECT 'old-user',password_hash FROM users LIMIT 1")
            db.execute("INSERT INTO files(file_hash,file_name,file_size,owner) VALUES(?,?,?,?)", ('a' * 64, 'legacy.txt', 7, 'old-user'))
        payload = json.dumps({"user": "old-user", "password": "integration-password"}).encode()
        self.assertEqual(self.request("POST", "/login", payload)[0], 401)
        def token(issuer, **claims):
            encode = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b'=')
            body = encode({"alg": "HS256", "typ": "JWT"}) + b'.' + encode({"iss": issuer, "user": "old-user", "exp": int(time.time()) + 3600, **claims})
            signature = hmac.new(self.env["SMARTNAS_JWT_SECRET"].encode(), body, hashlib.sha256).digest()
            return (body + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()
        self.assertEqual(self.request("GET", "/api/v1/me", headers={"Authorization": "Bearer " + token("smartnas")})[0], 401)
        ticket = token("smartnas-transfer", hash='a' * 64, purpose='download')
        self.assertEqual(self.request("GET", f"/download?hash={'a' * 64}&ticket={ticket}")[0], 401)
        _, listing = self.request_json("GET", "/api/list", headers=auth)
        self.assertEqual(listing["total"], 0)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM files WHERE owner='old-user'").fetchone()[0], 1)

    def test_ambiguous_owner_and_missing_initial_password_fail_closed(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            db.execute("INSERT INTO users(username,password_hash) SELECT 'legacy',password_hash FROM users LIMIT 1")
        env = {**self.env, "SMARTNAS_OWNER": "", "SMARTNAS_OWNER_PASSWORD": ""}
        for owner in ["", "does-not-exist"]:
            result = subprocess.run([str(self.binary), str(self.config_path)],
                                    env={**env, "SMARTNAS_OWNER": owner}, capture_output=True, timeout=3)
            self.assertNotEqual(result.returncode, 0)
        config = json.loads(self.config_path.read_text())
        config["database_path"] = str(self.root / "fresh.db")
        fresh = self.root / "fresh-config.json"
        fresh.write_text(json.dumps(config))
        result = subprocess.run([str(self.binary), str(fresh)], env=env, capture_output=True, timeout=3)
        self.assertNotEqual(result.returncode, 0)
        with sqlite3.connect(self.root / "smartnas.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM users").fetchone()[0], 2)

    def test_existing_single_owner_auto_selected_without_password_reset(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        env = {**self.env, "SMARTNAS_OWNER": "", "SMARTNAS_OWNER_PASSWORD": "different-password-not-applied"}
        type(self).process = subprocess.Popen([str(self.binary), str(self.config_path)],
                                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            try:
                if self.request("GET", "/ping")[0] == 200:
                    break
            except OSError:
                time.sleep(.1)
        self.auth()  # The original password must still work.
        payload = json.dumps({"user": "integration-user", "password": "different-password-not-applied"}).encode()
        self.assertEqual(self.request("POST", "/login", payload)[0], 401)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
