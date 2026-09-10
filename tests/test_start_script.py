"""Exercise the launcher with isolated fake services, without real data or ports."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


class StartScriptTests(unittest.TestCase):
    def run_launcher(self, failing_service=None, status=7, terminate=False):
        with tempfile.TemporaryDirectory(prefix="smartnas-launcher-") as directory:
            root = Path(directory)
            for subdir in ("scripts", "config", "build/bin", "fake-bin"):
                (root / subdir).mkdir(parents=True)
            shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/start_smartnas.sh",
                            root / "scripts/start_smartnas.sh")
            (root / "build/Makefile").touch()
            (root / "config/config.json").write_text(json.dumps(dict(
                core_port=8080, agent_port=8081, deepseek_api_base="unused",
                deepseek_model="unused", data_dir="data", database_path="data/test.db",
                deepseek_api_key="")))
            worker = f'''#!{sys.executable}
import os, signal, time
from pathlib import Path
name = "core" if Path(__file__).name == "SmartNAS" else "agent"
def stop(*args):
    time.sleep(0.15)
    Path(name + ".stopped").touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
Path(name + ".pid").write_text(str(os.getpid()))
if os.environ.get("FAIL_SERVICE") == name:
    time.sleep(1.3)
    raise SystemExit(int(os.environ["FAIL_STATUS"]))
while True:
    time.sleep(0.05)
'''
            for name in ("build/bin/SmartNAS", "scripts/agent_service.py"):
                path = root / name
                path.write_text(worker)
                path.chmod(0o755)
            cmake = root / "fake-bin/cmake"
            cmake.write_text("#!/bin/sh\nexit 0\n")
            cmake.chmod(0o755)
            env = dict(os.environ, PATH=f"{root / 'fake-bin'}:{os.environ['PATH']}",
                       SMARTNAS_CONFIG=str(root / "config/config.json"),
                       FAIL_SERVICE=failing_service or "", FAIL_STATUS=str(status))
            process = subprocess.Popen(["bash", str(root / "scripts/start_smartnas.sh")],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, start_new_session=True)
            try:
                if terminate:
                    deadline = time.monotonic() + 5
                    while not all((root / f"{name}.pid").exists() for name in ("core", "agent")):
                        if time.monotonic() >= deadline:
                            self.fail("fake services did not start")
                        time.sleep(0.02)
                    process.terminate()
                output, _ = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 143 if terminate else status or 1, output)
                if not terminate:
                    self.assertIn("exited unexpectedly", output)
                for name in ("core", "agent"):
                    if name != failing_service:
                        self.assertTrue((root / f"{name}.stopped").exists(), output)
                    pid = int((root / f"{name}.pid").read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
            finally:
                # Only the isolated process group created by this test is in scope.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()

    def test_core_failure_stops_and_reaps_agent(self):
        self.run_launcher("core")

    def test_agent_normal_exit_is_treated_as_unexpected(self):
        self.run_launcher("agent", status=0)

    def test_termination_waits_for_both_services(self):
        self.run_launcher(terminate=True)


if __name__ == "__main__":
    unittest.main()
