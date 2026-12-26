import fcntl
import io
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import needs_you as ny  # noqa: E402

# The Hearth budgets are production deadlines. A loaded host can spend them on a localhost
# request, so tests that are not about them run with a bound that only catches a hang.
HANG_S = 300
REAL_HOOK_TIMEOUT = ny.HOOK_TIMEOUT
_LIFTED = []


def setUpModule():
    budgets = (ny.HOOK_TIMEOUT, ny.CLI_TIMEOUT)
    for fn in (ny._HearthClient.__init__, ny.sync_entry_to_hearth, ny.list_entries, ny.hearth_respond):
        lifted = tuple(HANG_S if d in budgets else d for d in fn.__defaults__)
        _LIFTED.append(mock.patch.object(fn, "__defaults__", lifted))
    for name in ("HOOK_TIMEOUT", "CLI_TIMEOUT"):
        _LIFTED.append(mock.patch.object(ny, name, HANG_S))
    for patch in _LIFTED:
        patch.start()


def tearDownModule():
    while _LIFTED:
        _LIFTED.pop().stop()


def transcript(tmp: Path, *entries: dict) -> str:
    p = tmp / "t.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries))
    return str(p)


def user(text, uuid="u1"):
    return {"type": "user", "uuid": uuid, "message": {"content": text}}


def tool_use():
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}


def tool_result():
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def text(t):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}


class Extract(unittest.TestCase):
    def test_bullets(self):
        r = "Done.\n\n**Needs you:**\n- merge PR #5\n- pick a name\n"
        self.assertEqual(ny.extract(r), ["merge PR #5", "pick a name"])

    def test_nothing(self):
        self.assertEqual(ny.extract("Landed.\n**Needs you:** nothing"), [])
        self.assertEqual(ny.extract("**Needs you**: Nothing — all landed."), [])

    def test_inline_item(self):
        self.assertEqual(ny.extract("**Needs you:** run `! gh auth login`"), ["run `! gh auth login`"])

    def test_parenthetical_note_before_colon(self):
        r = "**Needs you** (for Slack, whenever convenient):\n- create the workspace"
        self.assertEqual(ny.extract(r), ["create the workspace"])

    def test_absent(self):
        self.assertIsNone(ny.extract("It needs you to look. Needs you to decide later."))

    def test_last_block_wins_and_stops_at_prose(self):
        r = "**Needs you:** nothing\n\nlater\n**Needs you:**\n\n- a\n- b\nTrailing prose\n- not this"
        self.assertEqual(ny.extract(r), ["a", "b"])

    def test_a_block_inside_a_code_fence_is_not_the_block(self):
        block = "**Needs you:**\n- sample"
        for fence in ("```", "```text", "~~~", "````"):
            with self.subTest(fence=fence):
                quoted = f"{fence}\n{block}\n{fence.rstrip('text')}"
                self.assertIsNone(ny.extract(quoted))
                self.assertEqual(ny.extract(f"**Needs you:** nothing\n\n{quoted}"), [])
                self.assertEqual(ny.extract(f"{quoted}\n\n**Needs you:**\n- real"), ["real"])

    def test_a_stray_fence_marker_does_not_hide_the_block(self):
        for stray in ("```", "```inline``` code"):
            with self.subTest(stray=stray):
                self.assertEqual(ny.extract(f"{stray}\n**Needs you:**\n- real"), ["real"])

    def test_stretch_markup_resolved(self):
        r = "**Needs you:**\n- {{merge|merge PR #5 after {{CI|the CI rerun}}}}"
        self.assertEqual(ny.extract(r), ["merge PR #5 after the CI rerun"])


class Hook(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = mock.patch.object(ny, "SESSIONS", self.tmp / "sessions")
        self.home.start()
        self.logdir = mock.patch.object(ny, "HOME", self.tmp)
        self.logdir.start()
        self.names = mock.patch.object(ny, "NAMES", self.tmp / "names")
        self.names.start()
        self.bindings = mock.patch.object(ny, "BINDINGS", self.tmp / "bindings")
        self.bindings.start()
        self.pub = mock.patch.object(ny, "publish")
        self.published = self.pub.start()
        # Isolate from any real Hearth server on localhost.
        self.env = mock.patch.dict(os.environ, {
            "HEARTH_API_URL": "http://127.0.0.1:1",
            "HEARTH_API_TOKEN": "test-token",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.home.stop()
        self.logdir.stop()
        self.names.stop()
        self.bindings.stop()
        self.pub.stop()

    def run_hook(self, *entries, **extra):
        data = {"session_id": "s1", "cwd": str(self.tmp),
                "transcript_path": transcript(self.tmp, *entries), **extra}
        return ny.hook(data)

    def test_tool_turn_without_block_is_blocked_once(self):
        out = self.run_hook(user("go"), tool_use(), tool_result(), text("Done."))
        self.assertEqual(out["decision"], "block")
        again = self.run_hook(user("go"), tool_use(), tool_result(), text("Done."))
        self.assertIsNone(again)

    def test_another_hooks_block_does_not_exempt_the_turn(self):
        # claim-gate blocked first, so Claude Code reports stop_hook_active=True;
        # this hook has not blocked this turn yet and must still enforce.
        out = self.run_hook(user("go"), tool_use(), tool_result(), text("Done."),
                            stop_hook_active=True)
        self.assertEqual(out["decision"], "block")

    def test_new_turn_is_enforced_again(self):
        self.run_hook(user("go", "u1"), tool_use(), tool_result(), text("Done."))
        out = self.run_hook(user("next", "u2"), tool_use(), tool_result(), text("Done."))
        self.assertEqual(out["decision"], "block")

    def test_every_run_is_logged(self):
        self.run_hook(user("q"), text("An answer."))
        rec = json.loads((self.tmp / "hook.log").read_text().splitlines()[-1])
        self.assertEqual(rec["decision"], "pass_chat_turn")

    def test_chat_turn_without_block_passes(self):
        self.assertIsNone(self.run_hook(user("q"), text("An answer.")))

    def test_earlier_turn_tools_do_not_count(self):
        self.assertIsNone(self.run_hook(tool_use(), tool_result(), text("x"), user("q"), text("y")))

    def test_block_recorded_and_superseded(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- merge #5"))
        self.assertEqual([e["items"] for e in ny.load()], [["merge #5"]])
        self.assertEqual(self.published.call_count, 1)
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:** nothing"))
        self.assertEqual(ny.load(), [])

    def test_last_assistant_message_preferred(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("stale"),
                      last_assistant_message="**Needs you:**\n- fresh")
        self.assertEqual(ny.load()[0]["items"], ["fresh"])

    def test_ack(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        with redirect_stdout(io.StringIO()), \
                mock.patch.object(ny, "hearth_respond", return_value=("ok", {})) as hr:
            self.assertEqual(ny.cmd_ack("1"), 0)
        hr.assert_called_once_with("ny-s1", None, "terminal")
        self.assertEqual(ny.load(), [])
        self.assertFalse((self.tmp / "sessions" / "s1.json").exists())

    def test_ack_by_session_id(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        with redirect_stdout(io.StringIO()), \
                mock.patch.object(ny, "hearth_respond", return_value=("ok", {})) as hr:
            self.assertEqual(ny.cmd_ack("s-unknown"), 1)
            self.assertEqual(ny.cmd_ack("s1"), 0)
        hr.assert_called_once_with("ny-s1", None, "terminal")
        self.assertEqual(ny.load(), [])

    def test_ack_cli_carries_answers_and_surface(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        with redirect_stdout(io.StringIO()), \
                mock.patch.object(ny, "hearth_respond", return_value=("ok", {})) as hr:
            self.assertEqual(ny.main(["ack", "s1", "--via", "kiln", "--answer", "ship it"]), 0)
        hr.assert_called_once_with("ny-s1", ["ship it"], "kiln")

    def test_a_failed_answer_keeps_the_ask_open(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(ny, "hearth_respond", return_value=("unreachable", None)):
            self.assertEqual(ny.main(["ack", "s1", "--answer", "ship it"]), 3)
        self.assertIn("answer not sent", err.getvalue())
        self.assertEqual(len(ny.load()), 1)

    def test_answers_need_one_target(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                mock.patch.object(ny, "hearth_respond", return_value=("ok", {})) as hr:
            self.assertEqual(ny.main(["ack", "all", "--answer", "yes"]), 1)
            self.assertEqual(ny.main(["ack", "s1", "--via", "Bad Surface"]), 2)
        hr.assert_not_called()
        self.assertEqual(len(ny.load()), 1)

    def test_ack_unreachable_keeps_local_flip_and_says_so(self):
        self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- x"))
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(ny, "hearth_respond", return_value=("unreachable", None)):
            self.assertEqual(ny.cmd_ack("all"), 0)
        self.assertEqual(ny.load(), [])
        self.assertIn("phone row not cleared", out.getvalue())

    def test_hook_links_decision_id_and_hints_once(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.run_hook(user("go"), tool_use(), tool_result(),
                          text("**Needs you:**\n- pick on src-lab-7\n- Hearth -> xmas-mixtape"))
            self.run_hook(user("go"), tool_use(), tool_result(),
                          text("**Needs you:**\n- Hearth → xmas-mixtape"))
        self.assertEqual(ny.load()[0]["items"], ["Hearth → xmas-mixtape"])
        self.assertEqual(err.getvalue().count("name the exact tap path"), 1)


    def test_headless_runs_are_ignored(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.assertIsNone(self.run_hook(user("go"), tool_use(), tool_result(), text("x")))
            self.run_hook(user("go"), tool_use(), tool_result(), text("**Needs you:**\n- y"))
        self.assertEqual(ny.load(), [])

    def test_summary_and_terminal_recorded(self):
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_1", "CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.run_hook(user("go"), tool_use(), tool_result(),
                          text("## Merged PR #88.\n\n**Needs you:**\n- restart"))
        e = ny.load()[0]
        self.assertEqual((e["summary"], e["orca_terminal"]), ("Merged PR #88.", "term_1"))

    def test_name_defaults_from_worktree_dir(self):
        self.assertEqual(ny.default_name("/home/e/data2/worktrees/hearth/Slack_Live"), "slack-live")
        self.assertEqual(ny.default_name("/home/e/data2/worktrees/hearth/agent-a0915112f20f"), "")
        self.assertEqual(ny.default_name("/home/e/projects/hearth"), "")

    def test_chosen_name_wins_and_is_published(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}), \
                mock.patch.object(ny.subprocess, "run"), redirect_stdout(io.StringIO()):
            self.assertEqual(ny.cmd_name("Slack Mentions!"), 0)
        self.assertEqual(ny.name_of("s1", "/w/worktrees/x/other"), "slack-mentions")
        self.assertEqual(ny.slugify("x" * 40), "x" * 32)

    def test_name_needs_a_session(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "ANTIGRAVITY_CONVERSATION_ID": ""}), \
                redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ny.cmd_name("x"), 1)

    def test_name_falls_back_to_antigravity_conversation_id(self):
        with mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": "",
            "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-1234",
        }), mock.patch.object(ny.subprocess, "run"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ny.cmd_name("Agy Session!"), 0)
        self.assertEqual(out.getvalue().strip(), "agy-session")
        self.assertEqual(ny.name_of("agy-conv-1234", "/w/projects/demo"), "agy-session")

    def test_stop_hook_records_the_terminal_binding(self):
        env = {"ORCA_TERMINAL_HANDLE": "term_9", "TMUX_PANE": "", "CLAUDE_PID": "42",
               "CLAUDE_CODE_ENTRYPOINT": "cli"}
        with mock.patch.dict(os.environ, env):
            self.run_hook(user("q"), text("An answer."))
        rec = json.loads((self.tmp / "bindings" / "s1.json").read_text())
        self.assertEqual((rec["orca_terminal"], rec["pid"]), ("term_9", 42))

    def test_turn_state_follows_the_hooks(self):
        env = {"ORCA_TERMINAL_HANDLE": "term_9", "TMUX_PANE": "", "CLAUDE_PID": "42",
               "CLAUDE_CODE_ENTRYPOINT": "cli"}
        path = self.tmp / "bindings" / "s1.json"
        stdin = json.dumps({"session_id": "s1", "cwd": "/w", "transcript_path": "/t.jsonl"})
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            ny.main(["turn", "busy"])
        rec = json.loads(path.read_text())
        self.assertEqual((rec["turn"], rec["transcript"]), ("busy", "/t.jsonl"))
        with mock.patch.dict(os.environ, env):
            # a Stop this hook blocks continues the turn: still busy
            self.run_hook(user("go"), tool_use(), tool_result(), text("Done."))
            self.assertEqual(json.loads(path.read_text())["turn"], "busy")
            self.run_hook(user("q"), text("An answer."))
        rec = json.loads(path.read_text())
        self.assertEqual(rec["turn"], "idle")
        self.assertTrue(rec["transcript"].endswith(".jsonl"))
        self.assertGreater(rec["turn_ts"], 0)

    def _goal_fire(self, n):
        cond = "finish the open issues"
        return [user(f"Stop hook feedback:\n[{cond}]: Not satisfied. Issues remain.", f"g{n}"),
                {"type": "attachment", "attachment": {"type": "goal_status", "met": False, "condition": cond}},
                text("Still paused, as you asked.\n\n**Needs you:**\n- pause or clear the goal")]

    def _work_turn(self):
        return [user("do the issues", "w1"), tool_use(), tool_result(),
                text("Paused.\n\n**Needs you:**\n- pause or clear the goal")]

    def test_goal_loop_breaker_fires_on_the_third_noop_reopen_not_before(self):
        entries = self._work_turn()
        for n in (1, 2):
            entries += self._goal_fire(n)
            self.assertIsNone(self.run_hook(*entries), f"fired after {n} re-opens")
        entries += self._goal_fire(3)
        out = self.run_hook(*entries)
        self.assertIs(out["continue"], False)
        self.assertIn("3 re-opens", out["stopReason"])
        items = ny.load()[0]["items"]
        self.assertTrue(items[0].startswith("Goal checker is looping"))
        self.assertIn("pause or clear the goal", items)

    def test_goal_reopen_that_does_work_resets_the_streak(self):
        entries = self._work_turn() + self._goal_fire(1) + self._goal_fire(2)
        entries += [user("Stop hook feedback:\n[finish the open issues]: Not satisfied.", "g3"),
                    {"type": "attachment", "attachment": {"type": "goal_status", "met": False}},
                    tool_use(), tool_result(), text("Fixed one.\n\n**Needs you:** nothing")]
        self.assertIsNone(self.run_hook(*entries))
        entries += self._goal_fire(4) + self._goal_fire(5)
        self.assertIsNone(self.run_hook(*entries))

    def test_other_stop_hook_feedback_is_not_a_goal_fire(self):
        entries = self._work_turn()
        for n in range(3):
            entries += [user("Stop hook feedback:\nThis turn used tools but the reply has no block.", f"b{n}"),
                        text("**Needs you:** nothing")]
        self.assertIsNone(self.run_hook(*entries))

    def test_goal_loop_without_a_needs_you_block_still_stops(self):
        entries = self._work_turn()
        for n in range(3):
            entries += self._goal_fire(n)[:2] + [text("Still paused.")]
        self.assertIs(self.run_hook(*entries)["continue"], False)

    def test_no_terminal_no_binding(self):
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "", "TMUX_PANE": ""}):
            ny.bind("s2", "/x")
        self.assertFalse((self.tmp / "bindings" / "s2.json").exists())

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"NEEDS_YOU_DISABLE": "1"}), \
                mock.patch.object(sys, "stdin", io.StringIO("{bad json")):
            self.assertEqual(ny.main(["hook"]), 0)


class LinesFromEnd(unittest.TestCase):
    def test_every_line_whole_whatever_the_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "t.jsonl"
            for body in ("", "one", "one\n", "a\n\nb\u2028c\n" + "x" * 50 + "\nlast é", "\n" * 5):
                f.write_text(body)
                for block in (1, 2, 7, 1000):
                    self.assertEqual(list(ny.lines_from_end(str(f), block))[::-1] or [""], body.split("\n"), (body, block))
        self.assertEqual(list(ny.lines_from_end("/no/such/file")), [])

    def test_a_long_history_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = transcript(Path(tmp), user("go", "u9"), tool_use(), tool_result(), text("Done."))
            turn = Path(path).read_bytes()
            with open(path, "wb") as f:  # a hole of 4 GB stands before the last turn
                f.seek(4 << 30)
                f.write(b"\n" + turn)
            tracemalloc.start()
            try:
                self.assertEqual(ny.turn_from_transcript(path), ("Done.", True, "u9"))
                self.assertEqual(ny.goal_loop_streak(path), 0)
                self.assertLess(tracemalloc.get_traced_memory()[1], 20 << 20)
            finally:
                tracemalloc.stop()


class LinkItem(unittest.TestCase):
    def test_decision_id_gets_link(self):
        self.assertEqual(ny.link_item("answer dec-abc123 please"),
                         "answer dec-abc123 please <hearth://decisions/dec-abc123>")
        self.assertEqual(ny.link_item("src-lab-9."),
                         "src-lab-9. <hearth://decisions/src-lab-9>")

    def test_existing_trailing_link_untouched(self):
        i = "pick dec-1 <hearth://artifacts/a1>"
        self.assertEqual(ny.link_item(i), i)

    def test_inline_url_moves_to_end(self):
        self.assertEqual(ny.link_item("open hearth://artifacts/a1 and pick"),
                         "open and pick <hearth://artifacts/a1>")
        self.assertEqual(ny.link_item("open <hearth://artifacts/a1> now, dec-5"),
                         "open now, dec-5 <hearth://artifacts/a1>")

    def test_plain_and_prose_untouched(self):
        self.assertEqual(ny.link_item("merge PR #5"), "merge PR #5")
        self.assertEqual(ny.link_item("Hearth → xmas-mixtape"), "Hearth → xmas-mixtape")

    def test_extract_applies_links(self):
        self.assertEqual(ny.extract("**Needs you:**\n- decide dec-9"),
                         ["decide dec-9 <hearth://decisions/dec-9>"])


class HearthAck(unittest.TestCase):
    class Resp:
        def __init__(self, status, body=b"{}"):
            self.status, self._b = status, body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_posts_ack_via_cli_with_local_token(self):
        calls = []

        def fake(req, timeout=None, context=None):
            calls.append((req.full_url, req.get_header("Authorization")))
            if req.full_url.endswith("/api/auth/local-token"):
                return self.Resp(200, b'{"access_token":"T"}')
            return self.Resp(200)
        with mock.patch("urllib.request.urlopen", fake), \
                mock.patch.dict(os.environ, {"HEARTH_API_TOKEN": ""}):
            self.assertTrue(ny.hearth_ack("s9"))
        self.assertTrue(calls[-1][0].endswith("/api/attention/s9/ack?via=cli"))
        self.assertEqual(calls[-1][1], "Bearer T")

    def test_answers_go_in_the_ack_body(self):
        calls = []

        def fake(req, timeout=None, context=None):
            calls.append((req.full_url, json.loads(req.data or b"{}")))
            return self.Resp(200)
        with mock.patch("urllib.request.urlopen", fake), \
                mock.patch.dict(os.environ, {"HEARTH_API_TOKEN": "T"}):
            self.assertTrue(ny.hearth_ack("s9", ["yes, embers first"], ["Pick the scope"], "kiln"))
        url, body = calls[-1]
        self.assertTrue(url.endswith("/api/attention/s9/ack?via=kiln"))
        self.assertEqual(body, {"answers": ["yes, embers first"], "items": ["Pick the scope"]})

    def test_a_bare_ack_sends_an_empty_body(self):
        calls = []

        def fake(req, timeout=None, context=None):
            calls.append(json.loads(req.data or b"{}"))
            return self.Resp(200)
        with mock.patch("urllib.request.urlopen", fake), \
                mock.patch.dict(os.environ, {"HEARTH_API_TOKEN": "T"}):
            self.assertTrue(ny.hearth_ack("s9"))
        self.assertEqual(calls[-1], {})

    def test_unreachable_is_false(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            self.assertFalse(ny.hearth_ack("s9"))


class Schema(unittest.TestCase):
    def test_payload_validates(self):
        jsonschema = __import__("jsonschema")
        schema = json.loads((Path(__file__).parents[2] / "schemas/agent.attention.v1.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(
            {"session_id": "s", "project": "p", "cwd": "/x", "items": ["a"],
             "summary": "done", "orca_terminal": "term_1", "name": "slack-live"})



class CacheFromTranscript(unittest.TestCase):
    def _write(self, rows):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    @staticmethod
    def _call(ts, w1h=0, w5m=0, read=0):
        return {"type": "assistant", "timestamp": ts, "message": {"model": "m", "usage": {
            "input_tokens": 2, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": w1h + w5m,
            "cache_creation": {"ephemeral_1h_input_tokens": w1h, "ephemeral_5m_input_tokens": w5m}}}}

    def test_one_hour_write_sets_warm_until_and_context(self):
        p = self._write([self._call("2026-10-24T16:00:00.000Z", w1h=500, read=100000)])
        c = ny.cache_from_transcript(p)
        self.assertEqual(c["ttl_s"], 3600)
        self.assertEqual(c["warm_until"], "2026-10-24T17:00:00Z")
        self.assertEqual(c["context_tokens"], 100502)

    def test_read_only_call_inherits_earlier_write_ttl(self):
        p = self._write([self._call("2026-10-24T15:00:00Z", w5m=900),
                         {"type": "user", "message": {"content": "hi"}},
                         self._call("2026-10-24T15:02:00Z", read=5000)])
        c = ny.cache_from_transcript(p)
        self.assertEqual((c["ttl_s"], c["warm_until"]), (300, "2026-10-24T15:07:00Z"))

    def test_missing_transcript_gives_none(self):
        self.assertIsNone(ny.cache_from_transcript("/nonexistent.jsonl"))


class _FakeHearth:
    """In-process fake Hearth /api/decisions server for integration tests."""

    def __init__(self, *, reject_errand: bool = False, reject_upsert: bool = False, hang_s: float = 0.0,
                 drip: str = "", drip_s: float = 0.0, list_payload: dict | None = None):
        self.reject_errand = reject_errand
        self.reject_upsert = reject_upsert
        self.hang_s = hang_s
        self.decisions: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.attention_acks: list[tuple[str, dict]] = []
        self._closed = threading.Event()
        self.drip_done = threading.Event()   # set when a trickled body ran its full six seconds
        parent = self

        def trickle(handler):
            """A body that arrives one byte at a time, for six seconds."""
            handler.send_response(200)
            handler.send_header("Content-Length", "1000")
            handler.end_headers()
            try:
                for _ in range(int(6 / drip_s)):
                    if parent._closed.wait(drip_s):
                        return
                    handler.wfile.write(b" ")
                parent.drip_done.set()
            except OSError:
                pass

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _send(self, code: int, payload: dict):
                if self.command == drip:
                    trickle(self)
                    return
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if parent.hang_s and parent._closed.wait(parent.hang_s):
                    return
                parent.requests.append(("GET", self.path, {}))
                single = self.path.split("?", 1)[0].removeprefix("/api/decisions/")
                if self.path.startswith("/api/decisions/") and single:
                    row = parent.decisions.get(urllib.parse.unquote(single))
                    if row is None:
                        self._send(404, {"error": "not found"})
                    else:
                        self._send(200, row)
                    return
                if self.path.startswith("/api/decisions"):
                    if list_payload is not None:
                        self._send(200, list_payload)
                        return
                    rows = list(parent.decisions.values())
                    if "status=pending" in self.path:
                        rows = [r for r in rows if r.get("status") == "pending"]
                    self._send(200, {"count": len(rows), "decisions": rows})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self):
                if parent.hang_s and parent._closed.wait(parent.hang_s):
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                parent.requests.append(("POST", self.path, body))

                if self.path == "/api/auth/local-token":
                    self._send(200, {"access_token": "fake-local-token"})
                    return

                if self.path == "/api/decisions":
                    if parent.reject_errand and body.get("kind") == "errand":
                        self._send(400, {"error": "unsupported kind: errand"})
                        return
                    if parent.reject_upsert and body.get("upsert"):
                        self._send(422, {"error": "upsert not supported"})
                        return
                    if body.get("kind") == "errand" and (body.get("options") or body.get("parts")):
                        self._send(400, {"error": "errand must have no options and no parts"})
                        return
                    did = body.get("decision_id") or "dec-auto"
                    if did in parent.decisions and not (body.get("upsert") and body.get("kind") == "errand"):
                        self._send(200, parent.decisions[did])
                        return
                    row = {
                        **body,
                        "decision_id": did,
                        "correlation_id": did,
                        "status": "pending",
                        "created_at": "2026-11-26T18:00:00Z",
                    }
                    parent.decisions[did] = row
                    self._send(200, row)
                    return

                if self.path.startswith("/api/decisions/") and self.path.endswith("/withdraw"):
                    did = self.path[len("/api/decisions/"):-len("/withdraw")]
                    if parent.reject_errand and did.startswith("ny-"):
                        self._send(400, {"error": "unsupported kind: errand"})
                        return
                    row = parent.decisions.get(did)
                    if not row:
                        self._send(404, {"error": "no such decision"})
                        return
                    row["status"] = "withdrawn"
                    self._send(200, row)
                    return

                if self.path.startswith("/api/decisions/") and self.path.endswith("/respond"):
                    did = self.path[len("/api/decisions/"):-len("/respond")]
                    if parent.reject_errand:
                        self._send(400, {"error": "unsupported kind: errand"})
                        return
                    row = parent.decisions.get(did)
                    if not row:
                        self._send(404, {"error": "no such decision"})
                        return
                    if row.get("status") != "pending":
                        self._send(409, {"error": "already settled", "decision": row})
                        return
                    row["status"] = "answered"
                    row["done"] = body.get("done")
                    row["text"] = body.get("text")
                    row["via"] = body.get("via")
                    self._send(200, row)
                    return

                if self.path.startswith("/api/attention/") and "/ack" in self.path:
                    parent.attention_acks.append((self.path, body))
                    self._send(200, {"ok": True})
                    return

                self._send(404, {"error": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = False  # server_close() then joins the handlers
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._closed.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


class FakeHearthDecisions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.patches = [
            mock.patch.object(ny, "SESSIONS", self.tmp / "sessions"),
            mock.patch.object(ny, "HOME", self.tmp),
            mock.patch.object(ny, "NAMES", self.tmp / "names"),
            mock.patch.object(ny, "BINDINGS", self.tmp / "bindings"),
            mock.patch.object(ny, "publish"),
        ]
        for p in self.patches[:-1]:
            p.start()
        self.published = self.patches[-1].start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _run_hook(self, sid: str, reply: str):
        data = {
            "session_id": sid,
            "cwd": str(self.tmp),
            "transcript_path": transcript(self.tmp, user("go"), tool_use(), tool_result(), text(reply)),
        }
        return ny.hook(data)

    def test_upsert_replace_and_withdraw_on_nothing(self):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": ""}):
            # 1. Upsert with 2 bullets -> no parts, bullets in context, kind=errand, upsert=True, id=ny-s1
            self.assertIsNone(self._run_hook("s1", "Finished build.\n\n**Needs you:**\n- merge PR #5\n- tag release"))
            row = srv.decisions["ny-s1"]
            self.assertEqual(row["kind"], "errand")
            self.assertIs(row["upsert"], True)
            self.assertEqual(row["relay_mode"], "session_text")
            self.assertEqual(row["session_id"], "s1")
            self.assertFalse(row.get("parts"))
            self.assertIn("- merge PR #5", row["context"])
            self.assertIn("- tag release", row["context"])
            self.assertEqual(self.published.call_count, 1)
            cached = json.loads((self.tmp / "sessions" / "s1.json").read_text())
            self.assertTrue(cached["synced"])
            self.assertFalse(cached["pending_sync"])

            # 2. Replaced block upserts the same ny-s1 id; single-bullet context uses summary
            self.assertIsNone(self._run_hook("s1", "Updated.\n\n**Needs you:**\n- approve deploy"))
            row = srv.decisions["ny-s1"]
            self.assertIs(row["upsert"], True)
            self.assertFalse(row.get("parts"))
            self.assertEqual(row["title"], "approve deploy")
            self.assertEqual(row["say"], "approve deploy")
            self.assertEqual(row["context"], "Updated.")
            self.assertEqual(self.published.call_count, 2)

            # 3. Needs you: nothing withdraws ny-s1 and prunes cache
            self.assertIsNone(self._run_hook("s1", "All clear.\n\n**Needs you:** nothing"))
            self.assertEqual(srv.decisions["ny-s1"]["status"], "withdrawn")
            self.assertFalse((self.tmp / "sessions" / "s1.json").exists())
            self.assertEqual(self.published.call_count, 3)

            # 4. Posting again after settlement reopens ny-s1 as pending via upsert:true
            self.assertIsNone(self._run_hook("s1", "New ask.\n\n**Needs you:**\n- reopen check"))
            self.assertEqual(srv.decisions["ny-s1"]["status"], "pending")
            self.assertFalse(srv.decisions["ny-s1"].get("parts"))
            self.assertEqual(srv.decisions["ny-s1"]["title"], "reopen check")
            self.assertEqual(srv.decisions["ny-s1"]["context"], "New ask.")

    def test_items_that_only_point_at_pending_decisions_post_no_errand(self):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        for did in ("growth-gap-aaa111", "growth-gap-bbb222"):
            srv.decisions[did] = {"decision_id": did, "kind": "choice", "status": "pending"}
        srv.decisions["growth-gap-done"] = {"decision_id": "growth-gap-done", "kind": "choice",
                                            "status": "answered"}
        a, b, done = (f"[card]({VIEWER}growth-gap-{n})" for n in ("aaa111", "bbb222", "done"))
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": ""}), \
                mock.patch.object(ny, "LOOKUP_TIMEOUT", 10.0):
            # Every item points at pending decisions: no ny- card at all.
            self._run_hook("p1", f"Done.\n\n**Needs you:**\n- Answer {a} and `growth-gap-bbb222` {b}.")
            self.assertNotIn("ny-p1", srv.decisions)
            # A real ask survives beside a pointer; only it reaches the card.
            self._run_hook("p2", f"Done.\n\n**Needs you:**\n- Answer {a}.\n- Mint the token")
            self.assertEqual(srv.decisions["ny-p2"]["title"], "Mint the token")
            # A settled or unknown id keeps the item: the pointer has nothing to point at.
            self._run_hook("p3", f"Done.\n\n**Needs you:**\n- Answer {done}.")
            self.assertIn("ny-p3", srv.decisions)
            self._run_hook("p4", "Done.\n\n**Needs you:**\n- Merge branch `growth-state` by hand.")
            self.assertIn("ny-p4", srv.decisions)

    def test_pointer_item_kept_when_hearth_is_down(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        client = ny._HearthClient(timeout=0.2, total_budget=0.2)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": f"http://127.0.0.1:{dead_port}",
                                          "HEARTH_API_TOKEN": "tok"}):
            items = ["Answer `growth-gap-aaa111`."]
            self.assertEqual(ny.drop_pointer_items(items, ny.fetch_cards(client)), items)

    def test_offline_cache_and_replay_on_next_successful_run(self):
        # Allocate a closed port so Hearth is unreachable
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        with mock.patch.dict(os.environ, {"HEARTH_API_URL": f"http://127.0.0.1:{dead_port}",
                                          "HEARTH_API_TOKEN": "tok"}):
            self._run_hook("s-offline", "**Needs you:**\n- review draft")
            cached = json.loads((self.tmp / "sessions" / "s-offline.json").read_text())
            self.assertTrue(cached["pending_sync"])
            self.assertFalse(cached["synced"])
            # Offline list falls back to cache
            entries = ny.list_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["session_id"], "s-offline")

        # Now Hearth comes up; next Stop hook replays cached offline row
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            self._run_hook("s-online", "**Needs you:**\n- ship it")
            self.assertIn("ny-s-online", srv.decisions)
            self.assertIn("ny-s-offline", srv.decisions)
            self.assertFalse(srv.decisions["ny-s-offline"].get("parts"))
            self.assertEqual(srv.decisions["ny-s-offline"]["title"], "review draft")
            self.assertEqual(srv.decisions["ny-s-offline"]["context"], "")
            replayed_cache = json.loads((self.tmp / "sessions" / "s-offline.json").read_text())
            self.assertTrue(replayed_cache["synced"])
            self.assertFalse(replayed_cache["pending_sync"])

    def test_list_and_ack_wrappers_prune_settled_cache_and_handle_409(self):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        # Add a non-errand choice decision to verify list filters to errand
        srv.decisions["dec-choice-1"] = {
            "decision_id": "dec-choice-1",
            "project": "demo",
            "kind": "choice",
            "title": "Not an errand",
            "options": [{"id": "a", "label": "A"}],
            "status": "pending",
            "created_at": "2026-11-26T18:00:00Z",
        }
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            self._run_hook("s1", "**Needs you:**\n- first bullet")
            self._run_hook("s2", "**Needs you:**\n- second bullet")

            # List wraps GET /api/decisions?status=pending and filters to errand only
            entries = ny.list_entries()
            self.assertEqual({e["decision_id"] for e in entries}, {"ny-s1", "ny-s2"})

            # Remote settlement on another surface -> next list prunes s1 cache
            srv.decisions["ny-s1"]["status"] = "answered"
            entries = ny.list_entries()
            self.assertEqual([e["decision_id"] for e in entries], ["ny-s2"])
            self.assertFalse((self.tmp / "sessions" / "s1.json").exists())
            self.assertTrue((self.tmp / "sessions" / "s2.json").exists())

            # ack wraps POST /api/decisions/{id}/respond with done: true, via: terminal
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(ny.main(["ack", "1"]), 0)
            self.assertEqual(srv.decisions["ny-s2"]["status"], "answered")
            self.assertIs(srv.decisions["ny-s2"]["done"], True)
            self.assertEqual(srv.decisions["ny-s2"]["via"], "terminal")
            self.assertFalse((self.tmp / "sessions" / "s2.json").exists())

            # 409 conflict on respond settles cleanly
            outcome, _ = ny.hearth_respond("ny-s2", None, "terminal")
            self.assertEqual(outcome, "conflict")

    def test_kind_unsupported_4xx_falls_back_cleanly(self):
        srv = _FakeHearth(reject_errand=True)
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            self.assertIsNone(self._run_hook("s-fb", "**Needs you:**\n- fallback item"))
            # Hook wrote local entry without pending_sync and still published bus event
            cached = json.loads((self.tmp / "sessions" / "s-fb.json").read_text())
            self.assertEqual(cached["items"], ["fallback item"])
            self.assertFalse(cached.get("pending_sync", False))
            self.assertEqual(self.published.call_count, 1)
            rec = json.loads((self.tmp / "hook.log").read_text().splitlines()[-1])
            self.assertEqual(rec["sync"], "fallback_kind")

            # ack falls back to legacy /api/attention/{sid}/ack when respond returns 4xx
            with redirect_stdout(io.StringIO()):
                # Make list fall back to local cache by returning empty decisions from server
                # Wait: server returns 200 with 0 errands, so test hearth_respond + fallback directly
                outcome, _ = ny.hearth_respond("ny-s-fb", ["done"], "terminal")
                self.assertEqual(outcome, "fallback")
                self.assertTrue(ny.hearth_ack("s-fb", ["done"], ["fallback item"], "terminal"))
            self.assertEqual(len(srv.attention_acks), 1)
            self.assertIn("/api/attention/s-fb/ack?via=terminal", srv.attention_acks[0][0])

    def test_upsert_422_naming_kind_falls_back_cleanly(self):
        srv = _FakeHearth(reject_errand=False)
        self.addCleanup(srv.close)
        with mock.patch.object(
            ny._HearthClient, "post", return_value=(422, {"error": "unknown kind: errand"})
        ), mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            self.assertIsNone(self._run_hook("s-up422", "**Needs you:**\n- fallback on 422 kind"))
            cached = json.loads((self.tmp / "sessions" / "s-up422.json").read_text())
            self.assertEqual(cached["items"], ["fallback on 422 kind"])
            self.assertFalse(cached.get("pending_sync", False))
            self.assertEqual(self.published.call_count, 1)
            rec = json.loads((self.tmp / "hook.log").read_text().splitlines()[-1])
            self.assertEqual(rec["sync"], "fallback_kind")

    def test_stop_hook_latency_under_300ms_when_hearth_hanging(self):
        self.assertLessEqual(REAL_HOOK_TIMEOUT, 0.3)
        threads = set(threading.enumerate())
        srv = _FakeHearth(hang_s=HANG_S)
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}), \
                mock.patch.object(ny, "HOOK_TIMEOUT", REAL_HOOK_TIMEOUT), \
                mock.patch.object(ny, "project_of", return_value="demo"), \
                mock.patch.object(ny, "time", mock.Mock(wraps=time, monotonic=lambda: 0.0)), \
                mock.patch.object(ny.urllib.request, "urlopen", wraps=urllib.request.urlopen) as sent:
            # The stopped clock keeps a busy host from spending the budget before the request.
            self.assertIsNone(self._run_hook("s-slow", "**Needs you:**\n- check timeout"))
        self.assertEqual(len(sent.call_args_list), 1)
        self.assertLessEqual(sent.call_args.kwargs["timeout"], REAL_HOOK_TIMEOUT)
        self.assertEqual(srv.requests, [], "the hook waited for Hearth to answer")
        srv.close()
        self.assertEqual(set(threading.enumerate()) - threads, set())
        cached = json.loads((self.tmp / "sessions" / "s-slow.json").read_text())
        self.assertTrue(cached["pending_sync"])

    def test_migrate_posts_recent_and_withdraws_old_entries(self):
        now = time.time()
        ny.write_entry({
            "session_id": "recent-1", "project": "demo", "cwd": "/repo",
            "items": ["fresh item"], "summary": "Recent work", "orca_terminal": "",
            "name": "recent-branch", "cache": None, "ts": now - 2 * 86400, "acked": False,
        })
        ny.write_entry({
            "session_id": "old-1", "project": "demo", "cwd": "/repo",
            "items": ["stale item"], "summary": "Old work", "orca_terminal": "",
            "name": "", "cache": None, "ts": now - 9 * 86400, "acked": False,
        })
        ny.write_entry({
            "session_id": "acked-1", "project": "demo", "cwd": "/repo",
            "items": ["already done"], "summary": "Done", "orca_terminal": "",
            "name": "", "cache": None, "ts": now - 1 * 86400, "acked": True,
        })

        srv = _FakeHearth()
        self.addCleanup(srv.close)
        # Pre-seed ny-old-1 on server so we verify withdraw hits it
        srv.decisions["ny-old-1"] = {
            "decision_id": "ny-old-1", "project": "demo", "kind": "errand", "status": "pending",
        }
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            dry_out = io.StringIO()
            with redirect_stdout(dry_out):
                self.assertEqual(ny.main(["migrate", "--dry-run"]), 0)
            self.assertIn("1 posted, 1 withdrawn (>7d), 1 skipped", dry_out.getvalue())
            self.assertEqual(len(srv.requests), 0)

            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(ny.main(["migrate"]), 0)
            self.assertIn("1 posted, 1 withdrawn (>7d), 1 skipped", out.getvalue())
            self.assertIn("ny-recent-1", srv.decisions)
            self.assertEqual(srv.decisions["ny-recent-1"]["kind"], "errand")
            self.assertEqual(srv.decisions["ny-old-1"]["status"], "withdrawn")
            self.assertFalse((self.tmp / "sessions" / "old-1.json").exists())
            self.assertTrue(json.loads((self.tmp / "sessions" / "recent-1.json").read_text())["synced"])

    def test_agy_session_id_upserts_renames_and_withdraws_like_claude(self):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        agy_id = "b4884455-0b14-4eb8-9ada-48e3e68f1fb3"
        with mock.patch.dict(os.environ, {
            "HEARTH_API_URL": srv.url,
            "HEARTH_API_TOKEN": "tok",
            "CLAUDE_CODE_SESSION_ID": "",
            "ANTIGRAVITY_CONVERSATION_ID": agy_id,
        }):
            self.assertIsNone(self._run_hook(agy_id, "Done.\n\n**Needs you:**\n- verify agy upsert"))
            did = f"ny-{agy_id}"
            row = srv.decisions[did]
            self.assertEqual(row["kind"], "errand")
            self.assertIs(row["upsert"], True)
            self.assertEqual(row["session_id"], agy_id)
            self.assertFalse(row.get("parts"))
            self.assertEqual(row["title"], "verify agy upsert")
            self.assertEqual(row["context"], "Done.")
            self.assertEqual(self.published.call_count, 1)

            with mock.patch.object(ny.subprocess, "run"), redirect_stdout(io.StringIO()):
                self.assertEqual(ny.cmd_name("agy-lane"), 0)
            self.assertEqual(srv.decisions[did]["metadata"]["name"], "agy-lane")

            self.assertIsNone(self._run_hook(agy_id, "Clear.\n\n**Needs you:** nothing"))
            self.assertEqual(srv.decisions[did]["status"], "withdrawn")
            self.assertFalse((self.tmp / "sessions" / f"{agy_id}.json").exists())

    def test_migrate_aborts_cleanly_when_errand_unsupported(self):
        ny.write_entry({
            "session_id": "recent-2", "project": "demo", "cwd": "/repo",
            "items": ["item"], "summary": "Work", "orca_terminal": "",
            "name": "", "cache": None, "ts": time.time() - 3600, "acked": False,
        })
        srv = _FakeHearth(reject_errand=True)
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ny.main(["migrate"]), 1)
        self.assertIn("does not support errand", err.getvalue())
        self.assertTrue((self.tmp / "sessions" / "recent-2.json").exists())

    def test_errand_payload_has_no_parts_and_validates_against_requested_schema(self):
        jsonschema = __import__("jsonschema")
        schema = json.loads(
            (Path(__file__).parents[2] / "schemas/bus.hearth.decision.requested.v1.json").read_text()
        )
        validator = jsonschema.Draft202012Validator(schema)
        entry = {
            "session_id": "s-contract",
            "project": "demo",
            "cwd": "/repo",
            "items": ["merge PR #5", "tag release"],
            "summary": "Two items ready",
            "orca_terminal": "term_1",
            "name": "demo-branch",
            "cache": None,
            "ts": 1764180000.0,
            "acked": False,
        }
        payload = ny.entry_to_decision_payload(entry)
        self.assertFalse(payload.get("parts"), "errand payload must carry no parts")
        self.assertFalse(payload.get("options"), "errand payload must carry no options")
        self.assertIn("- merge PR #5", payload["context"])
        self.assertIn("- tag release", payload["context"])
        validator.validate({**payload, "correlation_id": payload["decision_id"]})

        # Fake server enforces Hearth's real 400 message when parts are sent on an errand.
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            client = ny._HearthClient()
            st, body = client.post("/api/decisions", {
                **payload,
                "parts": [{"id": "p1", "label": "merge PR #5"}],
            })
            self.assertEqual(st, 400)
            self.assertEqual(body, {"error": "errand must have no options and no parts"})

            st_ok, row = client.post("/api/decisions", payload)
            self.assertEqual(st_ok, 200)
            validator.validate(row)
            recovered = ny.decision_to_entry(row)
            self.assertEqual(recovered["items"], ["merge PR #5", "tag release"])

    def test_non_kind_4xx_logs_loudly_and_keeps_pending_sync(self):
        self.assertTrue(ny._is_kind_unsupported(400, {"error": "kind must be choice, errand, question or permission"}))
        self.assertTrue(ny._is_kind_unsupported(422, {"error": "unsupported kind: errand"}))
        self.assertFalse(ny._is_kind_unsupported(400, {"error": "errand must have no options and no parts"}))
        self.assertFalse(ny._is_kind_unsupported(422, {"error": "upsert not supported"}))
        self.assertFalse(ny._is_kind_unsupported(400, {}))

        srv = _FakeHearth(reject_upsert=True)
        self.addCleanup(srv.close)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}), \
                redirect_stderr(err):
            self.assertIsNone(self._run_hook("s-err422", "**Needs you:**\n- check error handling"))
        self.assertIn("422", err.getvalue())
        self.assertIn("upsert not supported", err.getvalue())
        cached = json.loads((self.tmp / "sessions" / "s-err422.json").read_text())
        self.assertTrue(cached["pending_sync"])
        self.assertFalse(cached["synced"])
        rec = json.loads((self.tmp / "hook.log").read_text().splitlines()[-1])
        self.assertNotEqual(rec["sync"], "fallback_kind")

    def test_tls_verification_disabled_only_for_localhost(self):
        import ssl
        for local_url in (
            "https://localhost:8421/api/decisions",
            "https://127.0.0.1:8421/api/decisions",
            "https://[::1]:8421/api/decisions",
        ):
            ctx = ny._ssl_context_for(local_url)
            self.assertEqual(ctx.verify_mode, ssl.CERT_NONE, local_url)
            self.assertFalse(ctx.check_hostname, local_url)
        for remote_url in (
            "https://hearth.example.com:8421/api/decisions",
            "https://10.0.0.5:8421/api/decisions",
        ):
            ctx = ny._ssl_context_for(remote_url)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED, remote_url)
            self.assertTrue(ctx.check_hostname, remote_url)


class ChoiceDetectionAndMedia(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.patches = [
            mock.patch.object(ny, "SESSIONS", self.tmp / "sessions"),
            mock.patch.object(ny, "HOME", self.tmp),
            mock.patch.object(ny, "NAMES", self.tmp / "names"),
            mock.patch.object(ny, "BINDINGS", self.tmp / "bindings"),
            mock.patch.object(ny, "publish"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _run_hook(self, sid: str, reply: str, turn_uuid: str = "u1"):
        data = {
            "session_id": sid,
            "cwd": str(self.tmp),
            "transcript_path": transcript(
                self.tmp, user("go", turn_uuid), tool_use(), tool_result(), text(reply)
            ),
        }
        return ny.hook(data)

    def _write_fake_hearth_ask(self, body: str) -> Path:
        bindir = self.tmp / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        script = bindir / "hearth-ask"
        script.write_text(f"#!{sys.executable}\n{body}\n")
        script.chmod(0o755)
        return bindir

    def _track_uploader(self):
        """Keep the real detached spawn, lift the child's own budgets, and hold its handle."""
        shim = self.tmp / "uploader.py"
        shim.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(Path(ny.__file__).resolve().parent)!r})\n"
            "import needs_you as ny\n"
            f"ny.CLI_TIMEOUT = {HANG_S}\n"
            f"ny.cmd_upload_media.__defaults__ = ({HANG_S},)\n"
            "sys.exit(ny.main(sys.argv[1:]))\n"
        )
        self.uploaders = []
        spawn = ny.spawn_media_upload

        def tracked(session_id):
            self.uploaders.append(spawn(session_id))
            return self.uploaders[-1]

        for p in (mock.patch.object(ny, "__file__", str(shim)),
                  mock.patch.object(ny, "spawn_media_upload", tracked)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._reap_uploaders)

    def _reap_uploaders(self):
        """After a failed assertion, end what is still running and release its handle."""
        for child in filter(None, self.uploaders):
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()

    def _join_uploader(self):
        self.assertEqual(self.uploaders[-1].wait(timeout=HANG_S), 0)
        self.uploaders.pop()  # only now: a wait that times out leaves it for the reaper

    def _gated(self, name: str) -> tuple[Path, str]:
        """A gate file, and the lines that hold a fake hearth-ask until the test creates it."""
        gate = self.tmp / name
        self.addCleanup(gate.touch)
        return gate, ("import os, time\n"
                      f"end = time.monotonic() + {HANG_S}\n"
                      f"while not os.path.exists({str(gate)!r}) and time.monotonic() < end:\n"
                      "    time.sleep(0.02)\n")

    def test_choice_detector_positives_and_negatives(self):
        positives = [
            'Visual style (plan item 12): reply "B" to ship the grey shading (my pick, the second still), or "A" for blue-grey.',
            'Reply "yes" to deploy now or "no" to hold until Monday.',
            "Reply A for compact layout or B for full table.",
            'Pick "dark" or "light" theme for the dashboard.',
            'Choose "Option 1" (fast) or "Option 2" (thorough) for the nightly run.',
            "Header layout: compact bar (my pick) vs stacked rows.",
            "Should we use 'strict' or 'lenient' parsing for the webhook?",
            'Palette: "warm", "cool", or "neutral" for the card background.',
            "Reply `v1` or `v2` for the staging endpoint.",
            "Merge #40 (src-tauri bump): reply A to ship or B to hold.",
        ]
        negatives = [
            "Merge PR #42 once CI is green.",
            "Pause or clear the goal.",
            "Pick a release name for next week.",
            'Rename "old_key" to "new_key" in the config.',
            "Run `gh auth login` in your terminal.",
            'Reply "ready" when the DNS record propagates.',
            "Review the staging preview at https://example.com/preview.",
            "Don't merge or can't ship until tests pass.",
            "Approve the deployment and tag v1.2.0.",
            "Reply to the reviewer on PR #12 or close it",
            "Pick up the signed lease from the office or tell me to reschedule",
            "Choose a date for the call or skip it",
            "Run `make deploy` or `make rollback` once you are back",
        ]
        for item in positives:
            self.assertTrue(ny.is_choice_shaped(item), f"expected choice-shaped: {item!r}")
        for item in negatives:
            self.assertFalse(ny.is_choice_shaped(item), f"expected NOT choice-shaped: {item!r}")

        self.assertTrue(ny.has_decision_id("Visual style: reply A or B (dec-abc123)"))
        self.assertTrue(ny.has_decision_id("Pick on src-lab-7"))
        self.assertTrue(ny.has_decision_id("Pick one <hearth://decisions/custom-42>"))
        self.assertFalse(ny.has_decision_id("Pick A or B <hearth://decisions/ny-s1>"))
        self.assertFalse(ny.has_decision_id('Reply "A" or "B"'))
        self.assertFalse(ny.has_decision_id("Merge #40 (src-tauri bump): reply A to ship or B to hold"))
        self.assertEqual(
            ny.link_item("Merge #40 (src-tauri bump): reply A to ship or B to hold"),
            "Merge #40 (src-tauri bump): reply A to ship or B to hold",
        )

    def test_choice_without_decision_id_sends_back_once_then_falls_back_with_media(self):
        img1 = self.tmp / "still_a.png"
        img2 = self.tmp / "renders" / "still_b.webp"
        img2.parent.mkdir(parents=True, exist_ok=True)
        img1.write_bytes(b"png-bytes")
        img2.write_bytes(b"webp-bytes")

        sha1 = "a" * 64
        sha2 = "b" * 64
        argv_log = self.tmp / "hearth_ask_argv.json"
        self._track_uploader()
        gate, hold = self._gated("release-choice")
        bindir = self._write_fake_hearth_ask(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"{hold}"
            f"uri_map = {{{str(img2.resolve())!r}: {sha2!r}, {str(img1.resolve())!r}: {sha1!r}}}\n"
            "rows = [\n"
            "    {'path': p, 'uri': f'hearth-media://{uri_map[p]}', 'sha256': uri_map[p], 'bytes': 10, 'mime': 'image/png'}\n"
            "    for p in sys.argv[2:] if p in uri_map\n"
            "]\n"
            "print(json.dumps({'media': rows}))\n"
        )
        reply = (
            f"Rendered two stills ({img1} and renders/still_b.webp) plus https://example.com/ignore.png.\n\n"
            "**Needs you:**\n"
            '- Visual style: reply "B" for grey (my pick, renders/still_b.webp), or "A" for blue.'
        )

        srv = _FakeHearth()
        self.addCleanup(srv.close)
        env = {
            "HEARTH_API_URL": srv.url,
            "HEARTH_API_TOKEN": "tok",
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(ny, "project_of", return_value="demo"):
            # First stop: sent back with two plain sentences naming hearth-ask post.
            out = self._run_hook("s-choice", reply, turn_uuid="turn-1")
            self.assertEqual(out["decision"], "block")
            self.assertIn("hearth-ask post --part ... --part-media PART=<local image path>", out["reason"])
            self.assertIn("decision id", out["reason"])
            sentences = [s for s in ny.re.split(r"(?<!\.)\.(?!\.)", out["reason"]) if s.strip()]
            self.assertEqual(len(sentences), 2)
            self.assertNotIn("ny-s-choice", srv.decisions)

            # Second stop in same turn: agent did not repost -> syncs without waiting for the
            # upload, which is held at the gate, then the detached worker re-posts with media.
            out2 = self._run_hook("s-choice", reply, turn_uuid="turn-1")
            self.assertIsNone(out2)
            self.assertIsNone(self.uploaders[-1].poll(), "the upload did not outlive the Stop hook")
            self.assertIn("ny-s-choice", srv.decisions)
            self.assertNotIn("media", srv.decisions["ny-s-choice"])

        gate.touch()
        self._join_uploader()
        row = srv.decisions["ny-s-choice"]
        self.assertEqual(row["kind"], "errand")
        self.assertIs(row["upsert"], True)
        self.assertEqual(row["media"], [f"hearth-media://{sha2}", f"hearth-media://{sha1}"])
        self.assertNotIn("media_error", row["metadata"])
        # Bullet media comes before reply-only media; https URL was not passed to hearth-ask media.
        recorded_argv = json.loads(argv_log.read_text())
        self.assertEqual(recorded_argv, ["media", str(img2.resolve()), str(img1.resolve())])

    def test_choice_with_decision_id_is_not_blocked(self):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        reply = 'Posted choice card.\n\n**Needs you:**\n- Visual style: reply "A" or "B" [card](hearth://decisions/dec-card-1)'
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}):
            out = self._run_hook("s-linked", reply, turn_uuid="turn-2")
        self.assertIsNone(out)
        self.assertIn("ny-s-linked", srv.decisions)

    def test_media_upload_missing_or_failing_posts_without_media_and_records_reason(self):
        img = self.tmp / "clip.mp4"
        img.write_bytes(b"mp4")
        reply = f"Captured clip at {img}.\n\n**Needs you:**\n- review clip.mp4"
        srv = _FakeHearth()
        self.addCleanup(srv.close)

        # Case 1: hearth-ask missing from PATH -> recorded immediately on initial sync
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": "tok"}), \
                mock.patch.object(ny.shutil, "which", return_value=None):
            self.assertIsNone(self._run_hook("s-missing", reply, turn_uuid="t1"))
        row = srv.decisions["ny-s-missing"]
        self.assertNotIn("media", row)
        self.assertIn("not found", row["metadata"]["media_error"])

        self._track_uploader()
        # Case 2: hearth-ask media exits 5 (Hearth unreachable) in detached worker -> re-posts error
        bindir = self._write_fake_hearth_ask(
            "import sys\n"
            "sys.stderr.write('hearth unreachable\\n')\n"
            "sys.exit(5)\n"
        )
        env = {
            "HEARTH_API_URL": srv.url,
            "HEARTH_API_TOKEN": "tok",
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(ny, "project_of", return_value="demo"):
            self.assertIsNone(self._run_hook("s-fail", reply, turn_uuid="t2"))
        self._join_uploader()
        row2 = srv.decisions["ny-s-fail"]
        self.assertNotIn("media", row2)
        self.assertIn("exited 5", row2["metadata"]["media_error"])

    def test_media_upload_keeps_full_hook_budget_expands_tilde_and_caps_at_8(self):
        paths = []
        for i in range(10):
            p = self.tmp / f"shot_{i}.jpg"
            p.write_bytes(b"jpg")
            paths.append(str(p))
        reply = "Stills: " + " ".join(paths) + "\n\n**Needs you:**\n- check the renders"

        collected = ny.collect_local_media_paths(["check the renders"], reply, str(self.tmp))
        self.assertEqual(len(collected), 8)

        # Tilde paths (~/x.png) are expanded and collected.
        tilde_img = self.tmp / "x.png"
        tilde_img.write_bytes(b"png")
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            tilde_collected = ny.collect_local_media_paths(["inspect ~/x.png"], "", str(self.tmp / "other"))
        self.assertEqual(tilde_collected, [str(tilde_img.resolve())])

        # The initial sync gets the whole HOOK_TIMEOUT while the upload is still held, so it
        # succeeds synchronously (not cached_offline), and the detached child re-posts media later.
        sha = "c" * 64
        self._track_uploader()
        gate, hold = self._gated("release-budget")
        bindir = self._write_fake_hearth_ask(
            "import json, sys\n"
            f"{hold}"
            f"print(json.dumps({{'media': [{{'path': sys.argv[2], 'uri': 'hearth-media://{sha}', 'sha256': '{sha}', 'bytes': 3, 'mime': 'image/png'}}]}}))\n"
        )
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        env = {
            "HEARTH_API_URL": srv.url,
            "HEARTH_API_TOKEN": "tok",
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(ny, "project_of", return_value="demo"), \
                mock.patch.object(ny, "sync_entry_to_hearth", wraps=ny.sync_entry_to_hearth) as sync:
            self.assertIsNone(self._run_hook("s-budget", f"See {tilde_img}\n\n**Needs you:**\n- check render", turn_uuid="t3"))
        self.assertEqual([c.kwargs["timeout"] for c in sync.call_args_list], [ny.HOOK_TIMEOUT])
        # Initial sync must have succeeded synchronously (not cached_offline), with the child still held.
        self.assertIn("ny-s-budget", srv.decisions)
        self.assertNotIn("media", srv.decisions["ny-s-budget"])
        rec = json.loads((self.tmp / "hook.log").read_text().splitlines()[-1])
        self.assertEqual(rec["sync"], "synced")
        gate.touch()
        self._join_uploader()
        self.assertEqual(srv.decisions["ny-s-budget"]["media"], [f"hearth-media://{sha}"])

    def test_say_is_ask_and_single_bullet_context_uses_summary(self):
        long_ask = (
            "Review the rendered comparison stills and approve the preferred surface palette "
            "before the scheduled release cut tomorrow morning at 09:00 UTC please."
        )
        self.assertGreater(len(long_ask), 140)
        entry = {
            "session_id": "s-say",
            "project": "demo",
            "cwd": "/repo",
            "items": [long_ask],
            "summary": "Rendered two hillshade stills and compared contrast.",
            "orca_terminal": "term_1",
            "name": "demo-lane",
            "cache": None,
            "ts": 1764180000.0,
            "acked": False,
        }
        payload = ny.entry_to_decision_payload(entry)
        self.assertEqual(payload["say"], long_ask[:140])
        self.assertNotEqual(payload["say"], entry["summary"][:140])
        self.assertEqual(payload["title"], long_ask)
        self.assertEqual(payload["context"], entry["summary"])

        # Round-trip back via decision_to_entry recovers the ask, not the summary.
        recovered = ny.decision_to_entry(payload)
        self.assertEqual(recovered["items"], [long_ask])

    def test_schema_validates_decision_level_media_and_rejects_bad_entries(self):
        jsonschema = __import__("jsonschema")
        schema = json.loads(
            (Path(__file__).parents[2] / "schemas/bus.hearth.decision.requested.v1.json").read_text()
        )
        validator = jsonschema.Draft202012Validator(schema)
        base = {
            "decision_id": "ny-s-media",
            "correlation_id": "ny-s-media",
            "project": "demo",
            "kind": "errand",
            "title": "Pick a look",
            "say": "Pick a look",
            "context": "Two stills attached.",
            "media": [
                f"hearth-media://{'0123456789abcdef' * 4}",
                "https://cdn.example.com/stills/look_b.png",
            ],
        }
        validator.validate(base)

        # Reject > 8 items
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({**base, "media": [f"hearth-media://{'a' * 64}"] * 9})
        # Reject local file path
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({**base, "media": ["/tmp/still.png"]})
        # Reject http:// (non-https)
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({**base, "media": ["http://example.com/still.png"]})
        # Reject malformed hearth-media digest
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({**base, "media": ["hearth-media://not-a-sha256"]})
        # Reject uppercase hex in hearth-media digest (N1)
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate({**base, "media": [f"hearth-media://{'A' * 64}"]})

DECISION_BULLETS = [
    "Ratify the open thread in `hub/index.html` under Threads: option A, which I recommend, or option B.",
    "Decide where this repo's remote lives. The commit is local only until one exists.",
    "Decide whether to publish the bundle. I built it and did not promote it.",
    "Rule on D23 before the lane lands: either its splash hits walls only, or creeps may damage towers (docs/DECISIONS.md:137).",
    "Does your company have more than 3 people? If so, the tool needs a paid licence.",
    "Should I disable the upstream workflows and replace them with one self-hosted workflow",
    "Pick the canonical branch: `wave-a` (has the rival code) or `wave-b` (has the fixes).",
    "Accept the measured median of 14,147, or add a third act.",
    "Three calls in `design.md` \u00a74 await a ruling: what the rival does, and how turn mode carries over.",
    "Is the interview still on 2026-11-23? The order assumes it is.",
    "Which bind should the service keep? The unit binds a LAN address.",
    "Choose the launch region.",
    "Tell me whether the old tree can go.",
    "**Decide** whether the service gets a larger memory limit.",
    "Merge #12 over the red check, or have me fix that test first: https://github.com/o/r/pull/12",
    "Approve the larger limit or keep the current one.",
    "Confirm that the old tree can go.",
    "Let me know if I should delete the old branch.",
    "Do you want the cheaper plan",
    "OK to delete the old branch",
    "Review the screenshot and say which layout you prefer.",
    "I need a call on the cache size before I continue.",
    "Two options are open and I recommend the first.",
    "Accept the measured median of 14.5, or add a third act.",
    "Approve config.yaml or keep the current one.",
    "Check `https://example.com/foo` is that right? See `bar`.",
    "Pick out the color scheme for the header.",
    "PR #42 needs a ruling on the timeout.",
]
ERRAND_BULLETS = [
    "Reset the GPU driver (reboot or reload the module, needs root, #1424).",
    "Press pause or an arrow on the phone remote during the show, so I can confirm the remote-key fix.",
    "Tell me when I can install the updated TV app (it cuts the stream for about 10 seconds).",
    "deploy #946 (merged), then check the atlas on desktop and phone.",
    "Look at `sheet-390.png` against `today-390.png`.",
    "Retype `mergeIntervals` from memory in the Arena tonight.",
    "For the live canary only: create `LIVE_APPROVED` in the sleeve folder and set `ALLOW_LIVE=1`.",
    "Accept the model licence: https://example.com/licence?tab=terms",
    "Sign in to the registrar once: https://example.com/login",
    "Approve the sandbox prompt in the terminal.",
    "Pick up the parcel at the door.",
    "Check `https://example.com/foo` and run `foo?bar`.",
    "Confirm the two-factor prompt on your phone.",
    "Let me know when the download finishes.",
    "Review the screenshot at `out/sheet.png`.",
    "Approve version 2.1 of the licence in the vendor portal.",
    "Open the door for the technician, or leave the key under the mat.",
    "Picking up the parcel at the door.",
    "Pickup the parcel at the door.",
    "Should install the updated TV app.",
    "OK today: reboot the router.",
    "Confirm iframe loads on mobile.",
    "Decided to keep the old branch; push when ready.",
    "Ratifying is done; restart the service.",
    "Rule one out and restart the service.",
    "Choosers screen on the TV is stuck.",
    "Whichever TV is free, restart it.",
    "Do youtube login on the TV.",
]
DECIDED_BULLETS = [
    "[Horde format](https://hearth.example/?view=decisions&decision=dec-0123abcd)",
    "Decide the repo home: https://hearth.example/?view=decisions&decision=dec-0123abcd",
    "[Repo home](https://hearth.example/?decision=dec-0123abcd) <hearth://decisions/dec-0123abcd>",
]
APP_LINK_BULLETS = [
    "Decide the repo home: hearth://decisions/dec-0123abcd",
    "[Repo home](hearth://decisions/dec-0123abcd)",
]
BARE_ID_BULLETS = [
    "dec-0123abcd",
    "Rule on the horde format: dec-0123abcd",
    "See dec-0123abcd and https://example.com/unrelated",
]
VIEWER = "https://hearth.example/?view=decisions&decision="


class DecisionShape(unittest.TestCase):
    def test_decision_bullets_are_shaped(self):
        for b in DECISION_BULLETS:
            with self.subTest(b=b):
                self.assertTrue(ny.is_decision_shaped(b))
                self.assertFalse(ny.has_decision_id(b))

    def test_errand_bullets_are_not_shaped(self):
        for b in ERRAND_BULLETS:
            with self.subTest(b=b):
                self.assertFalse(ny.is_decision_shaped(b))

    def test_named_decisions_do_not_block(self):
        for b in DECIDED_BULLETS:
            with self.subTest(b=b):
                self.assertTrue(ny.has_decision_id(b))


class DecisionHook(unittest.TestCase):
    setUp = Hook.setUp
    tearDown = Hook.tearDown
    run_hook = Hook.run_hook

    def stop(self, bullet, uid="u1"):
        return self.run_hook(user("go", uid), tool_use(), tool_result(),
                             text(f"**Needs you:**\n- {bullet}"))

    def test_decision_bullet_blocks_once_with_new_reason(self):
        out = self.stop(DECISION_BULLETS[11])
        self.assertEqual(out["decision"], "block")
        self.assertEqual(out["reason"], ny.DECISION_BLOCK_REASON)
        self.assertIn("hearth-ask post", out["reason"])
        self.assertIsNone(self.stop(DECISION_BULLETS[11]))
        self.assertEqual(ny.load()[0]["items"], [DECISION_BULLETS[11]])

    def test_choice_bullet_keeps_choice_reason(self):
        out = self.stop('reply "A" or "B"')
        self.assertEqual(out["reason"], ny.CHOICE_BLOCK_REASON)

    def test_errand_bullet_upserts_without_block(self):
        self.assertIsNone(self.stop(ERRAND_BULLETS[9]))
        self.assertEqual([e["items"] for e in ny.load()], [[ERRAND_BULLETS[9]]])

    def test_decision_with_id_passes(self):
        self.assertIsNone(self.stop(DECIDED_BULLETS[1]))

    def stop_many(self, *bullets):
        return self.run_hook(user("go"), tool_use(), tool_result(),
                             text("**Needs you:**\n" + "\n".join(f"- {b}" for b in bullets)))

    def test_id_bullet_beside_errand_passes(self):
        self.assertIsNone(self.stop_many(DECIDED_BULLETS[1], ERRAND_BULLETS[9]))

    def test_id_bullet_beside_bare_decision_blocks(self):
        out = self.stop_many(DECIDED_BULLETS[1], DECISION_BULLETS[11])
        self.assertEqual(out["reason"], ny.DECISION_BLOCK_REASON)

    def test_nothing_passes(self):
        self.assertIsNone(self.run_hook(user("go"), tool_use(), tool_result(),
                                        text("**Needs you:** nothing")))


class DecisionLink(unittest.TestCase):
    setUp = Hook.setUp
    tearDown = Hook.tearDown
    run_hook = Hook.run_hook
    stop = DecisionHook.stop
    stop_many = DecisionHook.stop_many

    def serve(self, **rows):
        srv = _FakeHearth()
        self.addCleanup(srv.close)
        for did, row in rows.items():
            srv.decisions[did] = {"decision_id": did, "kind": "choice", "status": "pending", **row}
        env = mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url, "HEARTH_API_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)
        # A busy host can exceed the real budget, which is not what these tests are about.
        budget = mock.patch.object(ny, "LOOKUP_TIMEOUT", 10.0)
        budget.start()
        self.addCleanup(budget.stop)
        return srv

    def test_each_bare_id_bullet_blocks_once_with_the_link_reason(self):
        for n, bullet in enumerate(BARE_ID_BULLETS):
            with self.subTest(bullet=bullet):
                out = self.stop(bullet, uid=f"bare{n}")
                self.assertEqual(out["decision"], "block")
                self.assertTrue(out["reason"].startswith(ny.LINK_BLOCK_REASON), out["reason"])
                self.assertIsNone(self.stop(bullet, uid=f"bare{n}"))

    def test_the_reason_holds_the_line_to_paste(self):
        self.serve(**{"dec-0123abcd": {"title": "Horde [v2]\nformat", "viewer_url": VIEWER + "dec-0123abcd"}})
        out = self.stop("dec-0123abcd")
        self.assertIn(f"\n- [Horde (v2) format]({VIEWER}dec-0123abcd)", out["reason"])

    def test_a_failed_lookup_gives_the_placeholder_form(self):
        out = self.stop("dec-0123abcd")  # setUp points Hearth at a closed port
        self.assertIn("\n- [<card title>](<viewer_url of dec-0123abcd>)", out["reason"])

    def test_each_linked_bullet_passes_and_is_dropped_while_pending(self):
        srv = self.serve(**{"dec-0123abcd": {}})
        for n, bullet in enumerate(DECIDED_BULLETS):
            with self.subTest(bullet=bullet):
                self.assertIsNone(self.stop(bullet, uid=f"linked{n}"))
                self.assertNotIn("ny-s1", srv.decisions)

    def test_a_viewer_link_to_any_card_id_counts_as_a_decision(self):
        srv = self.serve(**{"repo-home-7": {}})
        self.assertIsNone(self.stop(f"Decide the repo home: [Repo home]({VIEWER}repo-home-7)"))
        self.assertNotIn("ny-s1", srv.decisions)

    def test_a_link_to_another_decision_does_not_carry_the_id(self):
        out = self.stop(f"dec-0123abc [Other]({VIEWER}dec-0123abcd)")
        self.assertIn("viewer_url of dec-0123abc>", out["reason"])
        self.assertNotIn("dec-0123abcd>", out["reason"])

    def test_any_id_hearth_holds_blocks_until_the_bullet_links_its_card(self):
        card = {"title": "Repo home", "viewer_url": VIEWER + "repo-home-7"}
        self.serve(**{"repo-home-7": card, "shelf_layout": {**card, "status": "answered"}})
        for n, bullet in enumerate(("Answer `repo-home-7`.", "repo-home-7", "Rule on repo-home-7",
                                    "See `shelf_layout` https://example.com/x")):
            with self.subTest(bullet=bullet):
                out = self.stop(bullet, uid=f"held{n}")
                self.assertTrue(out["reason"].startswith(ny.LINK_BLOCK_REASON), out["reason"])
                self.assertIn(f"- [Repo home]({VIEWER}repo-home-7)", out["reason"])
        linked = f"[Repo home]({VIEWER}repo-home-7)"
        for n, bullet in enumerate((linked, f"repo-home-7: {linked}")):
            with self.subTest(bullet=bullet):
                self.assertIsNone(self.stop(bullet, uid=f"linked{n}"))

    def test_a_card_id_inside_a_longer_name_is_not_that_card(self):
        self.serve(**{"repo-home-7": {}})
        for n, bullet in enumerate(("Delete branch repo-home-70 by hand.", "Open docs/repo-home-7 and sign it.",
                                    "Print repo-home-7.pdf for the office.")):
            with self.subTest(bullet=bullet):
                self.assertIsNone(self.stop(bullet, uid=f"longer{n}"))

    def test_hearth_is_read_once_and_only_for_a_block_that_could_hold_an_id(self):
        srv = self.serve(**{"repo-home-7": {}, "dec-0123abcd": {}})
        reads = lambda: [p for m, p, _ in srv.requests if m == "GET"]
        self.assertIsNone(self.stop("Mint the token", uid="none"))
        self.assertEqual(reads(), [])
        self.stop_many("repo-home-7", "dec-0123abcd", f"[a]({VIEWER}repo-home-7)")
        self.assertEqual(reads(), ["/api/decisions"])

    def test_an_unreachable_hearth_keeps_only_the_prefix_rule(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertIsNone(self.stop("Merge branch repo-home-7 by hand.", uid="down1"))
        self.assertIn(ny.LOOKUP_WARNING, err.getvalue())
        self.assertEqual(self.stop("dec-0123abcd", uid="down2")["decision"], "block")

    def test_a_bare_prose_decision_keeps_the_decision_reason(self):
        out = self.stop_many(BARE_ID_BULLETS[0], DECISION_BULLETS[11])
        self.assertEqual(out["reason"], ny.DECISION_BLOCK_REASON)

    def test_a_linked_card_does_not_cover_a_prose_decision_beside_it(self):
        out = self.stop_many(DECIDED_BULLETS[0], DECISION_BULLETS[11])
        self.assertEqual(out["reason"], ny.DECISION_BLOCK_REASON)

    def assert_sent_back(self, *bullets):
        for bullet in bullets:
            with self.subTest(bullet=bullet):
                out = self.stop(bullet, uid=bullet)
                self.assertTrue(out and out["reason"].startswith(ny.LINK_BLOCK_REASON), out)

    def assert_passes(self, *bullets):
        for bullet in bullets:
            with self.subTest(bullet=bullet):
                self.assertIsNone(self.stop(bullet, uid=bullet))

    def test_an_app_link_alone_is_not_the_card_link(self):
        self.assert_sent_back(*APP_LINK_BULLETS)  # Hearth unreachable
        self.serve(**{"dec-0123abcd": {}, "repo-home-7": {}})
        self.assert_sent_back(*(f"{b} " for b in APP_LINK_BULLETS),
                              "[x](hearth://decisions/repo-home-7)")

    def test_hearth_up_an_id_it_does_not_hold_passes(self):
        self.serve(**{"repo-home-7": {}})
        self.assert_passes("Move src-v2 into lib by hand.", "Rename the dec-2026 folder by hand.",
                           "Run the dec-0123abcd script by hand.",
                           "Open hearth://decisions/dec-0123abcd on the tablet.")

    def test_an_assigned_id_older_than_the_list_still_counts(self):
        self.serve(**{"repo-home-7": {}})
        self.assert_sent_back("dec-" + "0123456789abcdef" * 2)

    def test_another_url_that_holds_the_id_is_not_the_card_link(self):
        self.serve(**{"repo-home-7": {"viewer_url": VIEWER + "repo-home-7"}, "dec-0123abcd": {}})
        self.assert_sent_back(
            "repo-home-7 [see](https://example.com/o/r/tree/repo-home-7)",
            "dec-0123abcd [see](https://example.com/issues?q=dec-0123abcd)",
            "repo-home-7 file:///srv/notes/repo-home-7.md")

    def test_the_cards_own_viewer_url_counts_whatever_its_shape(self):
        url = "https://hearth.example/cards/7"
        self.serve(**{"repo-home-7": {"viewer_url": url}})
        self.assert_passes(f"repo-home-7: [Repo home]({url})")

    def test_a_needs_you_card_is_never_asked_for(self):
        self.serve(**{"ny-other-session": {}})
        self.assert_passes("Clear ny-other-session by hand.",
                           "Open hearth://decisions/ny-other-session on the tablet.")

    def test_an_answer_without_a_list_is_no_answer(self):
        srv = _FakeHearth(list_payload={})
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url}), \
                mock.patch.object(ny, "LOOKUP_TIMEOUT", 10.0), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assert_sent_back("dec-0123abcd")
        self.assertIn(ny.LOOKUP_WARNING, err.getvalue())

    def test_an_app_link_written_as_markdown_keeps_its_title(self):
        self.assertEqual(ny.link_item("[Repo home](hearth://decisions/dec-9)"),
                         "Repo home <hearth://decisions/dec-9>")


class DrippingHearth(unittest.TestCase):
    """The real budgets, against a server that never trips a socket timeout."""

    setUp = Hook.setUp
    tearDown = Hook.tearDown
    run_hook = Hook.run_hook
    stop = DecisionHook.stop

    def timed_stop(self, bullet, **drip):
        srv = self.srv = _FakeHearth(**drip)
        self.addCleanup(srv.close)
        with mock.patch.dict(os.environ, {"HEARTH_API_URL": srv.url}), \
                mock.patch.object(ny, "HOOK_TIMEOUT", REAL_HOOK_TIMEOUT), \
                mock.patch.object(ny, "project_of", return_value="p"), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            start = time.monotonic()
            self.assertIsNone(self.stop(bullet))
            return time.monotonic() - start, err.getvalue()

    def test_a_dripping_list_is_given_up_at_the_lookup_budget(self):
        took, err = self.timed_stop("Merge branch repo-home-7 by hand.", drip="GET", drip_s=0.5)
        self.assertGreaterEqual(took, 1.4)
        self.assertFalse(self.srv.drip_done.is_set(), "the hook sat out the whole trickled body")
        self.assertIn(ny.LOOKUP_WARNING, err)

    def test_a_dripping_write_is_given_up_too(self):
        took, _ = self.timed_stop("Mint the token", drip="POST", drip_s=0.05)
        self.assertFalse(self.srv.drip_done.is_set(), "the hook sat out the whole trickled body")
        self.assertEqual([e["items"] for e in ny.load()], [["Mint the token"]])


class UploaderOvertaken(unittest.TestCase):
    """Something settles or replaces the card while the media uploader is at work."""

    URI = "hearth-media://" + "a" * 64

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.srv = _FakeHearth()
        self.addCleanup(self.srv.close)
        self.turns = 0
        for p in (
            mock.patch.object(ny, "SESSIONS", self.tmp / "sessions"),
            mock.patch.object(ny, "HOME", self.tmp),
            mock.patch.object(ny, "NAMES", self.tmp / "names"),
            mock.patch.object(ny, "BINDINGS", self.tmp / "bindings"),
            mock.patch.object(ny, "publish"),
            mock.patch.object(ny, "project_of", return_value="demo"),
            mock.patch.object(ny.shutil, "which", return_value="/bin/true"),
            mock.patch.dict(os.environ, {"HEARTH_API_URL": self.srv.url, "HEARTH_API_TOKEN": "tok"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        spawn = mock.patch.object(ny, "spawn_media_upload")
        self.spawned = spawn.start()
        self.addCleanup(spawn.stop)

    def _turn(self, needs: str):
        self.turns += 1
        data = {"session_id": "r1", "cwd": str(self.tmp), "transcript_path": transcript(
            self.tmp, user("go", f"u{self.turns}"), tool_use(), tool_result(),
            text(f"Done.\n\n**Needs you:**{needs}"))}
        self.assertIsNone(ny.hook(data))

    def _first_turn(self):
        (self.tmp / "shot.png").write_bytes(b"png")
        self._turn("\n- check shot.png")
        self.spawned.reset_mock()

    def _upload(self, during_upload=None, during_post=None):
        real, fired = ny.sync_entry_to_hearth, []

        def upload(paths, timeout):
            if during_upload:
                during_upload()
            return [self.URI], None

        def sync(entry, timeout, **kw):
            if during_post and entry.get("media") and not fired:  # the uploader's own post
                fired.append(True)
                during_post()
            return real(entry, timeout=timeout, **kw)

        with mock.patch.object(ny, "upload_local_media", upload), \
                mock.patch.object(ny, "sync_entry_to_hearth", sync):
            self.assertEqual(ny.cmd_upload_media("r1"), 0)

    def _card(self):
        return self.srv.decisions["ny-r1"]

    def _cache(self):
        path = self.tmp / "sessions" / "r1.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_an_undisturbed_upload_adds_the_media(self):
        self._first_turn()
        self._upload()
        self.assertEqual((self._card()["status"], self._card()["media"]), ("pending", [self.URI]))

    def test_a_nothing_turn_during_the_post_stays_withdrawn(self):
        self._first_turn()
        self._upload(during_post=lambda: self._turn(" nothing"))
        self.assertEqual(self._card()["status"], "withdrawn")
        self.assertIsNone(self._cache())

    def test_a_new_ask_during_the_post_replaces_the_old_one(self):
        self._first_turn()
        self._upload(during_post=lambda: self._turn("\n- plug in the drive"))
        self.assertEqual(self._card()["title"], "plug in the drive")
        self.assertEqual(self._cache()["items"], ["plug in the drive"])
        self.spawned.assert_not_called()

    def test_a_new_ask_with_media_during_the_post_gets_its_own_upload(self):
        self._first_turn()

        def again():
            self._turn("\n- compare shot.png")
            self.spawned.reset_mock()

        self._upload(during_post=again)
        self.assertEqual(self._cache()["items"], ["compare shot.png"])
        self.spawned.assert_called_once_with("r1")

    def _ack_during_the_post(self, answers):
        """The uploader is about to post when an ack arrives. The ack runs as far as it can:
        either its answer reaches Hearth and the post then lands, or it waits for the post."""
        self._first_turn()
        posting, go = threading.Event(), threading.Event()
        uploader = threading.Thread(
            target=lambda: self._upload(during_post=lambda: (posting.set(), go.wait(HANG_S))))
        respond, flock = ny.hearth_respond, fcntl.flock

        def responded(*args, **kwargs):
            out = respond(*args, **kwargs)
            go.set()
            uploader.join(HANG_S)
            return out

        def locking(f, op):
            if threading.current_thread() is not uploader:
                go.set()
            flock(f, op)

        uploader.start()
        self.assertTrue(posting.wait(HANG_S))
        with mock.patch.object(ny, "hearth_respond", responded), \
                mock.patch.object(fcntl, "flock", locking), redirect_stdout(io.StringIO()):
            self.assertEqual(ny.cmd_ack("r1", answers), 0)
        uploader.join(HANG_S)
        self.assertFalse(uploader.is_alive())
        self.assertEqual(self._card()["status"], "answered")
        self.assertIsNone(self._cache())

    def test_a_terminal_ack_during_the_post_stays_closed(self):
        self._ack_during_the_post(None)

    def test_an_answer_during_the_post_stays_closed(self):
        self._ack_during_the_post(["done"])

    def test_a_card_settled_elsewhere_during_the_upload_is_not_reopened(self):
        self._first_turn()
        self._upload(during_upload=lambda: self._card().update(status="answered"))
        self.assertEqual(self._card()["status"], "answered")
        self.assertNotIn("media", self._card())
        self.assertIsNone(self._cache())

    def _upload_after_settling(self, unreachable_for):
        self._first_turn()
        self._card()["status"] = "answered"
        real = ny._HearthClient.request

        def request(client, method, path, body=None):
            return (None, None) if method in unreachable_for else real(client, method, path, body)

        with mock.patch.object(ny._HearthClient, "request", request):
            self._upload()
        ny.list_entries()
        self.assertEqual(self._card()["status"], "answered")

    def test_an_unreachable_hearth_does_not_queue_a_reopening(self):
        self._upload_after_settling({"GET", "POST"})

    def test_an_unconfirmed_status_is_not_posted_over(self):
        self._upload_after_settling({"GET"})

    def test_a_failed_media_post_is_not_replayed_later(self):
        self._first_turn()
        real = ny._HearthClient.request

        def request(client, method, path, body=None):
            return (None, None) if method == "POST" else real(client, method, path, body)

        with mock.patch.object(ny._HearthClient, "request", request):
            self._upload()
        self.assertEqual((self._cache()["synced"], self._cache().get("pending_sync")), (True, False))

    def _answering(self, method, reply):
        """Hearth answers one method with reply and the others as usual."""
        real = ny._HearthClient.request

        def request(client, verb, path, body=None):
            return reply if verb == method else real(client, verb, path, body)

        return mock.patch.object(ny._HearthClient, "request", request)

    def test_a_rejected_media_post_is_not_replayed_later(self):
        self._first_turn()
        with self._answering("POST", (502, {"error": "bad gateway"})):
            self._upload()
        self._card()["status"] = "answered"
        ny.list_entries()
        self.assertEqual(self._card()["status"], "answered")

    def test_an_unreachable_status_check_keeps_the_cache(self):
        self._first_turn()
        before = self._cache()
        with self._answering("GET", (None, None)):
            self._upload()
        self.assertEqual(self._cache(), before)

    def test_a_newer_turn_survives_a_post_that_hearth_drops(self):
        self._first_turn()
        down = self._answering("POST", (None, None))

        def newer_turn_then_outage():
            self._turn("\n- plug in the drive")
            down.start()
            self.addCleanup(down.stop)

        self._upload(during_post=newer_turn_then_outage)
        down.stop()
        self.assertEqual((self._cache()["items"], self._cache()["synced"]),
                         (["plug in the drive"], True))
        self._card()["status"] = "answered"
        ny.list_entries()
        self.assertEqual(self._card()["status"], "answered")

    def test_a_card_hearth_never_got_stays_queued_with_its_media(self):
        for reply in ((None, None), (502, {"error": "bad gateway"})):
            with self.subTest(reply[0]):
                with self._answering("POST", reply):
                    self._first_turn()
                    self._upload()
                self.assertEqual((self._cache()["media"], self._cache()["pending_sync"]),
                                 ([self.URI], True))

    def test_a_second_uploader_for_the_same_turn_does_nothing(self):
        self._first_turn()
        ts = self._cache()["ts"]
        self._upload()
        sent = len(self.srv.requests)
        ny._post_media("r1", ts, [], "timed out")
        self.assertEqual(len(self.srv.requests), sent)
        self.assertNotIn("media_error", self._cache())

    def test_taking_the_lock_leaves_the_lock_file_alone(self):
        (self.tmp / "cards.lock").write_text("kept")
        with ny.card_lock():
            pass
        self.assertEqual((self.tmp / "cards.lock").read_text(), "kept")

    def test_listing_sweeps_only_old_intent_files(self):
        self._first_turn()
        old, new = (self.tmp / "sessions" / f"{n}.latest" for n in ("old", "new"))
        for f in (old, new):
            f.write_text("{}")
        past = time.time() - ny.LATEST_KEEP_S - 60
        os.utime(old, (past, past))
        ny.list_entries()
        self.assertEqual((old.exists(), new.exists()), (False, True))


if __name__ == "__main__":
    unittest.main()
