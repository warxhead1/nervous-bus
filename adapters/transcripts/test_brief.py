"""brief: one invented session per program, in the real on-disk shape. No fixture comes from a real transcript."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import brief  # noqa: E402
import timeline  # noqa: E402
from test_agy_store import T0, ld, make_db, tool_meta, ts_meta, vi  # noqa: E402

KEY = "sk-" + "ant-" + "a1B2c3D4e5F6g7H8i9J0k1L2"      # put together here, so that no scanner takes it for a key
MAIL = "someone" + "@example.org"
SECRETS = f"use {KEY} and write to {MAIL}"


def at(sec):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(T0 + sec))


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(path)


def claude(tmp, cwd="/work/proj", name="c.jsonl", more=()):
    base = {"sessionId": "c", "cwd": cwd, "gitBranch": "lane"}
    n = iter(range(1000))

    def user(sec, content, **kw):
        return {**base, "type": "user", "uuid": f"u{next(n)}", "timestamp": at(sec), "message": {"role": "user", "content": content}, **kw}

    def said(sec, *blocks, stop="tool_use"):
        i = next(n)
        return {**base, "type": "assistant", "uuid": f"a{i}", "timestamp": at(sec), "message": {
            "id": f"m{i}", "model": "claude-x", "stop_reason": stop, "content": list(blocks), "usage": {"input_tokens": 5, "output_tokens": 7}}}

    def call(i, tool, **inp):
        return {"type": "tool_use", "id": i, "name": tool, "input": inp}

    def result(sec, i, text, bad=False, res=None):
        return user(sec, [{"type": "tool_result", "tool_use_id": i, "content": text, "is_error": bad}], toolUseResult=res or {})
    return jsonl(tmp / name, [
        user(0, f"Make the door open. {SECRETS}", origin={"kind": "human"}),
        said(1, {"type": "thinking", "thinking": "The hinge is on the wrong side."}, call("t1", "Edit", file_path=f"{cwd}/door.rs", old_string="a", new_string="b")),
        result(2, "t1", "ok", res={"filePath": f"{cwd}/door.rs", "structuredPatch": [{"lines": ["-a", "+b", "+c", " d"]}]}),
        said(3, call("t2", "Bash", command=f"cargo test -p door --lib && echo {KEY}")),
        result(4, "t2", f"Exit code 101\ntest result: FAILED. 0 passed; 1 failed\n{SECRETS}", bad=True),
        {**base, "type": "attachment", "uuid": "q1", "timestamp": at(5), "attachment": {
            "type": "queued_command", "prompt": "<pasted_content id=\"1\">log</pasted_content> And the window too", "origin": {"kind": "human"}}},
        user(6, "<command-name>/compact</command-name><command-message>compact</command-message><command-args></command-args>"),
        said(7, call("t3", "Bash", command="cargo build", run_in_background=True)),
        result(8, "t3", "Command running in background with ID: j1", res={"backgroundTaskId": "j1"}),
        said(9, {"type": "text", "text": "The door opens, one test is red."}, stop="end_turn"),
        *more])


def codex(tmp, cwd="/work/proj"):
    def item(sec, **i):
        return {"timestamp": at(sec), "type": "event_msg", "payload": {"type": "item_completed", "item": i}}

    def run(sec, cmd, code, out):
        return item(sec, type="CommandExecution", command=["bash", "-lc", cmd], cwd=cwd, exit_code=code, aggregated_output=out)
    return jsonl(tmp / "rollout-2026-01-01T00-00-00-0aaaaaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee.jsonl", [
        {"timestamp": at(0), "type": "session_meta", "payload": {"id": "x", "cwd": cwd}},
        {"timestamp": at(0), "type": "turn_context", "payload": {"model": "gpt-x", "effort": "max"}},
        {"timestamp": at(0), "type": "event_msg", "payload": {"type": "task_started"}},
        item(1, type="UserMessage", content=[{"type": "text", "text": f"Make the door open. {SECRETS}"}]),
        item(2, type="Reasoning", summary_text=["**The hinge is on the wrong side.**"]),
        item(3, type="FileChange", status="completed", changes={f"{cwd}/door.rs": {"type": "update", "unified_diff": "@@ -1 +1,2 @@\n-a\n+b\n+c\n"}}),
        run(4, f"cargo test -p door --lib && echo {KEY}", 101, f"test result: FAILED. 0 passed; 1 failed\n{SECRETS}"),
        run(5, "cargo test -p door nothing_here", 0, "test result: ok. 0 passed; 0 failed"),
        item(6, type="AgentMessage", content=[{"type": "text", "text": "The door opens, one test is red."}])])


def codex_first_format(tmp):
    def text(role, t):
        return {"type": "message", "role": role, "content": [{"type": "input_text", "text": t}]}
    patch = "*** Begin Patch\n*** Update File: door.rs\n@@\n-a\n+b\n+c\n*** End Patch"
    return jsonl(tmp / "rollout-2025-09-01T00-00-00-0aaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee.jsonl", [
        {"id": "x", "timestamp": at(0), "instructions": "house rules", "git": {"branch": "lane"}},
        {"record_type": "state"},
        text("user", "<user_instructions>\nhouse rules</user_instructions>"),
        text("user", "<environment_context>\n  <cwd>/work/proj</cwd>\n</environment_context>"),
        text("user", f"Make the door open. {SECRETS}"),
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "**Door**\n\nThe hinge is on the wrong side."}]},
        {"type": "function_call", "name": "shell", "call_id": "1", "arguments": json.dumps({"command": ["apply_patch", patch]})},
        {"type": "function_call_output", "call_id": "1", "output": json.dumps({"output": "ok", "metadata": {"exit_code": 0}})},
        {"type": "function_call", "name": "shell", "call_id": "2", "arguments": json.dumps({"command": ["bash", "-lc", f"cargo test -p door --lib && echo {KEY}"]})},
        {"type": "function_call_output", "call_id": "2", "output": json.dumps(
            {"output": f"test result: FAILED. 0 passed; 1 failed\n{SECRETS}", "metadata": {"exit_code": 101}})},
        text("assistant", "The door opens, one test is red.")])


def agy(tmp):
    d = tmp / "antigravity-cli" / "conversations"
    d.mkdir(parents=True)

    def tool(i, name, args, sec, out="", status=3, extra=b""):
        return (i, 132, status, tool_meta(name, json.dumps(args), T0 + sec), None, vi(1, 132) + ld(140, ld(2, ld(1, out) + extra)))
    counts = ld(6, ld(2, ld(4, vi(1, 2) + vi(2, 1))))
    make_db(d / "aaaaaaaa-1111-2222-3333-444444444444.db", [
        (0, 14, 3, ts_meta(T0), None, vi(1, 14) + ld(19, ld(2, f"Make the door open. {SECRETS}"))),
        (1, 15, 3, ts_meta(T0 + 1), None, vi(1, 15) + ld(20, ld(3, "The hinge is on the wrong side.") + ld(7, ld(2, "edit_file")))),
        tool(2, "edit_file", {"Path": "/work/proj/door.rs"}, 2, "Edited", extra=counts),
        tool(3, "run_command", {"CommandLine": f"cargo test -p door --lib && echo {KEY}", "Cwd": "/work/proj"}, 3,
             f"The command exited with code: 101\ntest result: FAILED. 0 passed; 1 failed\n{SECRETS}"),
        (4, 15, 3, ts_meta(T0 + 4), None, vi(1, 15) + ld(20, ld(1, "The door opens, one test is red."))),
        (5, 17, 3, ts_meta(T0 + 5), None, vi(1, 17) + ld(24, ld(3, ld(1, "RESOURCE_EXHAUSTED (429): quota reached"))))])
    return str(d / "aaaaaaaa-1111-2222-3333-444444444444.db")


def facts(path):
    return brief.build(timeline.read(path), os.path.getmtime(path))


MAKERS = {"claude": claude, "codex": codex, "codex, first format": codex_first_format, "agy": agy}


@pytest.mark.parametrize("name", MAKERS)
def test_every_program_gives_the_same_story(tmp_path, name):
    path = MAKERS[name](tmp_path)
    assert timeline.detect(path) == name.split(",")[0]
    b = facts(path)
    assert b["cwd"] == "/work/proj"
    assert b["prompts"][0]["from"] == "person" and b["prompts"][0]["text"].startswith("Make the door open.")
    assert "wrong side" in b["thoughts"][-1]["text"]
    assert [(f["path"].rsplit("/", 1)[-1], f["plus"], f["minus"]) for f in b["files"]] == [("door.rs", 2, 1)]
    check = b["checks"][0]
    assert check["check"].startswith("cargo test -p door --lib") and check["last"] == "failed"
    assert b["failures"][0]["code"] == 101
    assert b["left_off"]["said"] == "The door opens, one test is red."


@pytest.mark.parametrize("name", MAKERS)
def test_no_key_and_no_mail_address_comes_out(tmp_path, name):
    b = facts(MAKERS[name](tmp_path))
    out = json.dumps(b) + brief.render(b, [], time.time())
    assert KEY not in out and MAIL not in out
    assert "<key>" in out and "<mail>" in out


def test_a_key_at_the_cut_of_a_long_result_is_hidden_too():
    for spare in range(0, len(KEY) + 1):
        text = "x " * 2000 + KEY + "y"[:0] + " " + "z" * (timeline.OUT_TAIL - spare)
        assert KEY[4:][-12:] not in timeline.tail(text)


def test_claude_prompts_read_as_they_were_typed_and_a_job_stays_open(tmp_path):
    b = facts(claude(tmp_path))
    assert [p["text"] for p in b["prompts"][1:]] == ["[pasted] log And the window too", "/compact"]
    assert [o["what"] for o in b["left_off"]["background"]] == ["cargo build"]
    assert "background job with no end in the record" in brief.render({**b, "state": "waiting"}, [], time.time())


def test_the_first_prompt_of_a_sub_agent_comes_from_the_session_above(tmp_path):
    b = facts(claude(tmp_path, name="s/subagents/agent-1.jsonl"))
    assert b["prompts"][0]["from"] == "coordinator"


def test_codex_open_turn_and_a_filter_that_matched_no_test(tmp_path):
    b = facts(codex(tmp_path))
    assert b["state"] in ("running", "stopped") and b["checks"][-1]["last"] == "no tests"


def test_agy_quota_stop_is_named(tmp_path):
    b = facts(agy(tmp_path))
    assert "quota" in b["state_text"] or "limit" in b["state_text"]


def test_only_file_names_count_as_written_by_the_shell():
    cmd = "python3 -c 'print(1 if a > 9 else b)'; awk '$1 > x[34]' f; echo hi > out/log.txt; D=/tmp/k; sort f > $D/a.csv; date >/dev/null 2>&1"
    assert brief.shell_writes(cmd, "/work") == ["/work/out/log.txt", "/tmp/k/a.csv"]


def test_commits_of_the_session_name_files_a_script_wrote_and_a_merge_brings_none(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a],
                              check=True, capture_output=True, text=True, env=env).stdout
    git("init", "-qb", "main")
    (repo / "base.txt").write_text("1\n")
    git("add", "."), git("commit", "-qm", "base"), git("switch", "-qc", "other")
    (repo / "from_other.txt").write_text("1\n")
    git("add", "."), git("commit", "-qm", "other"), git("switch", "-q", "main")
    (repo / "made_by_script.json").write_text("1\n2\n")
    git("add", ".")
    commit = git("commit", "-m", "Add the table")
    merge = git("merge", "--no-ff", "-m", "Merge other", "other")

    def pair(i, cmd, out):
        return [{"type": "assistant", "uuid": f"x{i}", "sessionId": "c", "cwd": str(repo), "timestamp": at(20 + i), "message": {
                    "id": f"x{i}", "content": [{"type": "tool_use", "id": f"g{i}", "name": "Bash", "input": {"command": cmd}}]}},
                {"type": "user", "uuid": f"y{i}", "sessionId": "c", "cwd": str(repo), "timestamp": at(21 + i), "message": {
                    "content": [{"type": "tool_result", "tool_use_id": f"g{i}", "content": out}]}}]
    b = facts(claude(tmp_path, cwd=str(repo), more=[*pair(1, "git commit -m 'Add the table'", commit), *pair(3, "git merge other", merge)]))
    assert [c["subject"] for c in b["commits"]] == ["Add the table"]
    assert [os.path.basename(f["path"]) for f in b["in_commits"]] == ["made_by_script.json"]


def test_other_files_are_refused(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"a": 1}\n')
    with pytest.raises(ValueError):
        timeline.detect(str(p))
