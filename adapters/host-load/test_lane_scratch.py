"""lane-scratch: each lane gets its own folder for the day, where the evidence timers look."""
import importlib.machinery
import importlib.util
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import hl_procs

_loader = importlib.machinery.SourceFileLoader("lane_scratch", str(Path(__file__).with_name("lane-scratch")))
ls = importlib.util.module_from_spec(importlib.util.spec_from_loader("lane_scratch", _loader))
_loader.exec_module(ls)

HOME = hl_procs.HOME
TODAY = time.strftime("%Y-%m-%d")


class LaneScratch(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.tmp = Path(self.dir.name)
        patch = mock.patch.object(ls, "ROOT", f"{HOME}/data2/orca")
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_worktree_a_checkout_and_an_evidence_folder(self):
        at = f"{HOME}/data2/orca/proj/_evidence/{TODAY}"
        self.assertEqual(ls.scratch_of(f"{HOME}/data2/worktrees/proj/lane-a/src"), f"{at}/lane-a/scratch")
        self.assertEqual(ls.scratch_of(f"{HOME}/projects/proj/src"), f"{at}/main/scratch")
        self.assertEqual(ls.scratch_of(f"{HOME}/data2/orca/proj/_evidence/2020-01-01/lane-b"), f"{at}/lane-b/scratch")

    def test_the_folder_of_a_session_stays_past_midnight_but_not_in_another_lane(self):
        given = f"{HOME}/data2/orca/proj/_evidence/2020-01-01/lane-a/scratch"
        self.assertEqual(ls.scratch_of(f"{HOME}/data2/worktrees/proj/lane-a", given), given)
        self.assertIn("/lane-b/", ls.scratch_of(f"{HOME}/data2/worktrees/proj/lane-b", given))

    def test_a_repository_elsewhere_and_no_repository(self):
        repo = self.tmp / "tool"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIn("/tool/_evidence/", ls.scratch_of(str(repo)))
            self.assertEqual(ls.scratch_of("/"), os.path.join(tempfile.gettempdir(), "scratch"))

    def test_the_hook_makes_the_folder_again_and_keeps_the_first_answer(self):
        env_file = self.tmp / "env"
        with mock.patch.object(ls, "ROOT", str(self.tmp / "with space")):
            ls.hook({"cwd": f"{HOME}/projects/proj"}, str(env_file))
            first = env_file.read_text()
            ls.hook({"cwd": f"{HOME}/projects/other"}, str(env_file))
        self.assertEqual(env_file.read_text(), first)
        out = subprocess.run(["sh", "-c", f'. "{env_file}"; cd "$LANE_SCRATCH" && pwd'], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), str(self.tmp / "with space" / "proj" / "_evidence" / TODAY / "main" / "scratch"))


if __name__ == "__main__":
    unittest.main()
