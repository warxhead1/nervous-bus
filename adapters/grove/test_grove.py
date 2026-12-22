"""grove on a small repository with two branches: neighbours, notes that add up, and what the trunk took in."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import jsonschema

HERE = Path(__file__).resolve().parent


def sh(cwd, *cmd):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(cmd, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Grove:
    def __init__(self, tmp):
        self.main, self.env = tmp / "game", dict(os.environ, NERVOUS_LESSONS_FILE=str(tmp / "lessons.jsonl"), NERVOUS_BIN="/bin/true",
                                                 XDG_CACHE_HOME=str(tmp / "cache"), GROVE_TRANSCRIPTS=str(tmp / "transcripts"))
        self.main.mkdir()
        sh(self.main, "git", "init", "-qb", "main")
        (self.main / "ground.txt").write_text("a\n")
        sh(self.main, "git", "add", "."); sh(self.main, "git", "commit", "-qm", "start")
        sh(self.main, "git", "config", "grove.trunk", "main")
        self.a, self.b = tmp / "lane-a", tmp / "lane-b"
        for w in (self.a, self.b):
            sh(self.main, "git", "worktree", "add", "-qb", w.name, str(w))

    def __call__(self, where, *args, stdin=None):
        r = subprocess.run([sys.executable, str(HERE / "grove.py"), *args], cwd=where, env=self.env, input=stdin, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout


def test_a_branch_sees_who_changes_the_same_file(tmp_path):
    g = Grove(tmp_path)
    (g.a / "ground.txt").write_text("mine\n")
    (g.b / "ground.txt").write_text("theirs\n")
    sh(g.b, "git", "commit", "-qam", "their ground")
    beside = json.loads(g(g.a, "near"))["beside"]
    assert [(b["name"], b["same_files"], b["subject"]) for b in beside] == [("lane-b", ["ground.txt"], "their ground")]


def test_two_branches_make_one_note_and_the_fix_reaches_who_lacks_it(tmp_path):
    g = Grove(tmp_path)
    first = json.loads(g(g.a, "up", "--kind", "fault", "--area", "card", "--say", "Small jobs starve.", "--evidence", "e", "--cost-min", "20"))
    g(g.b, "up", "--kind", "fault", "--area", "card", "--say", "Starved too.", "--evidence", "e", "--cost-min", "5", "--same", first["lesson_id"])
    schema = json.loads((HERE.parents[1] / "schemas" / "agent.lesson.v2.json").read_text())
    for line in (tmp_path / "lessons.jsonl").read_text().splitlines():
        jsonschema.validate(json.loads(line), schema)
    (note,) = json.loads(g(g.main, "trunk"))["notes"]
    assert (note["branches"], note["cost_min"]) == (["lane-a", "lane-b"], 25)
    (g.main / "queue.txt").write_text("fair\n")
    sh(g.main, "git", "add", "."); sh(g.main, "git", "commit", "-qm", "fair queue")
    g(g.main, "settle", first["lesson_id"], "--by", "commit " + sh(g.main, "git", "rev-parse", "--short", "HEAD"))
    sh(g.b, "git", "merge", "-q", "main")
    assert json.loads(g(g.main, "trunk"))["notes"] == []
    assert [len(json.loads(g(w, "near"))["settled"]) for w in (g.a, g.b)] == [1, 0]


def test_the_trunk_reads_waits_and_shared_faults_from_the_transcripts(tmp_path):
    g = Grove(tmp_path)
    now = time.time()
    stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600 + s))
    for w in (g.a, g.b):
        folder = tmp_path / "transcripts" / "".join(c if c.isalnum() else "-" for c in str(w))
        folder.mkdir(parents=True)
        rows, at = [], 0
        for i, (cmd, took, out, bad) in enumerate((("ls", 1, "x", False), ("for i in 1 2 3; do ls board.png; sleep 100; done", 300, "", False),
                                                   ("run it", 2, f"error: the card is lost at {w}/x.rs:{len(rows)}{ord(w.name[-1])}", True))):
            rows += [{"timestamp": stamp(at), "cwd": str(w), "type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": cmd}}]}},
                     {"timestamp": stamp(at + took), "type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out, "is_error": bad}]}}]
            at += took + 1
        (folder / "s.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    d = json.loads(g(g.main, "trunk"))
    assert (d["waits"]["lanes"], d["waits"]["wait_min"], d["waits"]["for"]) == (2, 10, {"card": 10})
    assert [f["branches"] for f in d["shared_faults"]] == [["lane-a", "lane-b"]]


def test_the_hook_is_quiet_without_a_named_trunk_and_never_fails(tmp_path):
    g = Grove(tmp_path)
    (g.b / "ground.txt").write_text("theirs\n")
    event = json.dumps({"cwd": str(g.a), "hook_event_name": "SubagentStart"})
    g(g.a, "near")
    out = json.loads(g(g.a, "near", "--hook", stdin=event))["hookSpecificOutput"]
    assert out["hookEventName"] == "SubagentStart" and "lane-b" in out["additionalContext"]
    sh(g.main, "git", "config", "--unset", "grove.trunk")
    assert g(g.a, "near", "--hook", stdin=event) == g(g.a, "near", "--hook", stdin="{") == ""


def test_a_file_that_the_trunk_dropped_too_is_no_unsaved_work(tmp_path):
    g = Grove(tmp_path)
    for w in (g.a, g.b):
        (w / "ground.txt").unlink()
    assert [b["dirty"] for b in json.loads(g(g.main, "near"))["beside"]] == [1, 1]
    sh(g.main, "git", "rm", "-q", "ground.txt"); sh(g.main, "git", "commit", "-qm", "not tracked any more")
    assert json.loads(g(g.main, "near"))["beside"] == []  # nothing of their own is left
