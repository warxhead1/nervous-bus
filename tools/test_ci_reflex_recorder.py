"""ci_reflex_recorder.sh installs from a read-only wheel cache and refills it only when it is missing or old."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("ci_reflex_recorder.sh")
FAKE_DOCKER = """#!/usr/bin/env bash
printf 'CALL %s\\n' "$*" >> "$DOCKER_LOG"
exit "${DOCKER_RC:-0}"
"""


class WheelCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "bin").mkdir()
        (t / "bin" / "docker").write_text(FAKE_DOCKER)
        (t / "bin" / "docker").chmod(0o755)
        self.log = t / "docker.log"
        self.cache = t / "wheels"
        self.env = dict(os.environ, PATH=f"{t / 'bin'}:{os.environ['PATH']}", DOCKER_LOG=str(self.log),
                        NBUS_WHEEL_CACHE=str(self.cache), HOME=str(t / "home"))
        self.slot = self.cache / "python_3.12"

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, image="python:3.12", **env):
        r = subprocess.run([str(SCRIPT), image], env=dict(self.env, **env), capture_output=True, text=True)
        calls = self.log.read_text().split("CALL ")[1:] if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return r, calls

    def test_an_empty_cache_is_filled_once_then_the_tests_run_offline(self):
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(calls), 2)
        fill, test = calls
        self.assertIn("pip download", fill)
        self.assertIn(f"-v {self.slot}:/wheels ", fill)
        self.assertIn("--user", fill)
        self.assertIn("pytest redis jsonschema", (self.slot / ".filled").read_text())
        self.assertIn(f"-v {self.slot}:/wheels:ro", test)
        self.assertIn("PIP_NO_INDEX=1", test)
        self.assertIn("PIP_FIND_LINKS=/wheels", test)

    def test_a_fresh_cache_is_not_refilled(self):
        self.run_script()
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("pip download", calls[0])

    def test_an_old_cache_or_a_changed_dependency_list_is_refilled(self):
        self.run_script()
        old = time.time() - 9 * 86400
        os.utime(self.slot / ".filled", (old, old))
        _, calls = self.run_script()
        self.assertEqual(len(calls), 2)
        (self.slot / ".filled").write_text("pytest\n")
        _, calls = self.run_script()
        self.assertEqual(len(calls), 2)
        three = time.time() - 3 * 86400
        os.utime(self.slot / ".filled", (three, three))
        _, calls = self.run_script()
        self.assertEqual(len(calls), 1)
        _, calls = self.run_script(NBUS_WHEEL_MAX_AGE_DAYS="2")
        self.assertEqual(len(calls), 2)

    def test_each_image_has_its_own_cache_and_the_home_stays_empty(self):
        self.run_script("python:3.11")
        self.run_script("python:3.12")
        self.assertTrue((self.cache / "python_3.11" / ".filled").is_file())
        self.assertTrue((self.cache / "python_3.12" / ".filled").is_file())
        _, calls = self.run_script()
        self.assertNotIn("/home/tester", calls[0].split("bash -c")[0])

    def test_a_failed_download_leaves_no_stamp_and_fails_the_run(self):
        r, calls = self.run_script(DOCKER_RC="3")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.slot / ".filled").exists())
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
