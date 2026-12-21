"""Offline tests for dr: recorded Orca snapshots, no browser, no network."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("dr", HERE / "dr.py")
dr = importlib.util.module_from_spec(spec)
sys.modules["dr"] = dr
spec.loader.exec_module(dr)

FIX = HERE / "fixtures" / "orca"


@pytest.fixture(autouse=True)
def _isolated_vault(tmp_path, monkeypatch):
    """No test writes the live kb vault: the kb sink's durable claims copy lands under tmp_path."""
    monkeypatch.setenv("KB_VAULT", str(tmp_path / "vault"))
PAGE = "page-1"
CFG = {"engine": "gemini-web", "poll_initial": 5.0, "poll_max": 30.0, "timeout": 100.0,
       "step_timeout": 30.0, "orca_bin": "orca"}


def snap(name, **sub):
    t = (FIX / f"{name}.txt").read_text().replace("PAGE", PAGE)
    for k, v in sub.items():
        t = t.replace(k, v)
    return t


SMALL_REPORT = ("# AAIF report\n\nAgent Skills was donated on 2026-10-22 to the AAIF by Anthropic ([src](https://example.org/a)).\n\n"
                "The AAIF hosts 10 projects now ([src](https://example.org/b)) ([a](https://example.org/a)).\n")


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s

    def now(self):
        return self.t


class FakeOrca:
    """Replays recorded snapshots. A click on the right element advances the phase."""

    FLOW = {  # (phase, clicked name regex) -> next phase
        ("composer", r"^Upload & tools"): "tools_menu",
        ("tools_menu", r"^Deep research"): "composer_dr",
        ("composer_sticky", r"^Open mode picker"): "mode_menu",
        ("tools_menu_collapsed", r"^More tools"): "tools_menu_more",
        ("tools_menu_more", r"^Deep research"): "composer_dr",
        ("mode_menu", r"^Auto\b"): "composer_auto",
        ("composer_auto", r"^Upload & tools"): "tools_menu",
        ("ready", r"^Send message"): "plan",
        ("plan", r"^Start research"): "running",
        ("done_collapsed", r"^$"): "done",  # the unnamed report card
        # 2026-12-19 agent layout
        ("agent_home", r"^Selected model"): "agent_model_menu",
        ("agent_model_menu", r"^Auto\b"): "agent_home_auto",
        ("agent_home_auto", r"^Open input menu"): "agent_tools_menu",
        ("agent_tools_menu", r"^More tools"): "agent_tools_menu_more",
        ("agent_tools_menu_more", r"^Deep research"): "agent_composer_dr",
        ("agent_canvas_on", r"^Deselect Canvas"): "agent_home_auto",
    }
    # Real signed-in captures (scrubbed); "failed" is the only synthetic one (no real failure was observed).
    SNAP = {"tools_menu_collapsed": "tools_menu_collapsed", "tools_menu_more": "tools_menu_more",
            "composer_sticky": "composer_sticky", "mode_menu": "mode_menu", "composer_auto": "composer_auto",
            "composer": "composer", "tools_menu": "tools_menu",
            "composer_dr": "composer_dr", "ready": "ready_to_send",
            "plan": "plan", "done": "done", "failed": "synthetic_failed",
            "running": "running", "done_collapsed": "done_collapsed",
            **{k: k for k in ("agent_home", "agent_model_menu", "agent_home_auto", "agent_tools_menu",
                              "agent_tools_menu_more", "agent_composer_dr",
                              "agent_canvas_on", "agent_menu_no_deep_research")}}

    def __init__(self, end="done", running_polls=2, first="composer", first_snap=None, report=None):
        self.report = report or SMALL_REPORT
        self.phase, self.end, self.running_polls, self.calls = first, end, running_polls, []
        self.first_snap, self.tabs_open = first_snap, 0
        self.filled = None
        self.dark = False  # True: the tab never paints (display asleep)

    def __call__(self, args):
        self.calls.append(list(args))
        cmd = args[0]
        if cmd == "tab" and args[1] == "create":
            self.tabs_open += 1
            return json.dumps({"ok": True, "result": {"browserPageId": PAGE}})
        if cmd == "tab" and args[1] == "switch":
            self.switched = args[args.index("--page") + 1]
            return json.dumps({"ok": True, "result": {}})
        if cmd == "tab" and args[1] == "close":
            self.tabs_open -= 1
            return json.dumps({"ok": True, "result": {}})
        assert "--page" in args and args[args.index("--page") + 1] == PAGE, args
        if cmd == "snapshot":
            return self._snapshot()
        if cmd == "screenshot":
            if getattr(self, "shot", None):
                return json.dumps({"ok": True, "result": {"path": str(self.shot)}})
            return json.dumps({"ok": False, "error": "no screenshot"})
        if cmd == "click":
            self._click(args[args.index("--element") + 1])
            return json.dumps({"ok": True, "result": {}})
        if cmd == "fill":
            self.filled = args[args.index("--value") + 1]
            self.phase = "ready"
            return json.dumps({"ok": True, "result": {}})
        if cmd == "eval":
            expr = args[args.index("--expression") + 1]
            if "walk" in expr:
                return json.dumps({"ok": True, "result": {"result": json.dumps({"markdown": self.report})}})
            if "getAttribute('aria-label')" in expr:  # DOM click by label
                pats = json.loads(re.search(r"\}\)\((\[.*\])\)$", expr).group(1))
                self.dom_clicks = getattr(self, "dom_clicks", []) + [pats]
                for pat in pats:
                    hit = next((r for role, name, r in dr.parse_snapshot(self._snapshot())
                                if role in ("button", "menuitem", "menuitemcheckbox", "menuitemradio")
                                and re.search(pat, name.strip())), None)
                    if hit:
                        self._click(hit)
                        break
                return json.dumps({"ok": True, "result": {"result": True}})
            if "requestAnimationFrame" in expr:  # paint probe
                return json.dumps({"ok": True, "result": {"result": "stalled" if self.dark else "painted"}})
            url = "https://gemini.google.com/app"
            if self.phase in ("plan", "running", "done", "done_collapsed", "failed"):
                url += "/abc123def"
            return json.dumps({"ok": True, "result": {"result": url}})
        raise AssertionError(f"unexpected orca call {args}")

    def _snapshot(self):
        if self.first_snap and self.phase == "composer":
            return self.first_snap
        if self.phase == "running":
            if self.running_polls <= 0:
                self.phase = self.end
            else:
                self.running_polls -= 1
        return snap(self.SNAP[self.phase])

    def _click(self, ref):
        cur = self._snapshot() if self.phase != "running" else snap("running")
        for role, name, r in dr.parse_snapshot(cur):
            if r == ref:
                for (ph, pat), nxt in self.FLOW.items():
                    if ph == self.phase and re.search(pat, name):
                        self.phase = nxt
                        return
                return
        raise AssertionError(f"click on unknown ref {ref}")


def run_it(tmp_path, end="done", running_polls=2, cfg=None, runner=None, **kw):
    fake = runner or FakeOrca(end=end, running_polls=running_polls)
    clk = Clock()
    eng = dr.GeminiWebEngine(cfg or CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "What is AAIF?", cfg or CFG, tmp_path, delete_remote=kw.get("delete_remote", False),
                         sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5)
    return run, fake, clk


# ------------------------------------------------------------ snapshot parsing

def test_real_signed_out_snapshot_is_recognised():
    s = (FIX / "signed_out_tools_menu.txt").read_text()
    assert dr.find_ref(s, "signed_out")
    assert dr.find_ref(s, "prompt") == "@e27"
    assert dr.find_ref(s, "deep_research") == "@e34"
    assert dr.find_ref(s, "tools") == "@e18"
    assert not dr.find_ref(s, "start_research")


def test_ui_table_is_the_only_place_with_labels():
    src = (HERE / "dr.py").read_text()
    body = src.split("class GeminiWebEngine")[1].split("def _expand")[0]
    assert "Start research" not in body and "Deep research" not in body


# ------------------------------------------------------------ engine / polling

def test_run_completes_and_persists(tmp_path):
    run, fake, clk = run_it(tmp_path)
    rdir = tmp_path / run["run_id"]
    assert run["status"] == "completed" and run["engine"] == "gemini-web"
    assert run["interaction_id"] == "abc123def"
    assert (rdir / "report.md").read_text().startswith("# AAIF report")
    assert json.loads((rdir / "interaction.json").read_text())["conversation"] == "abc123def"
    assert [c["url"] for c in run["citations"]] == ["https://example.org/a", "https://example.org/b", "https://example.org/a"]
    assert fake.filled == "What is AAIF?"
    assert fake.tabs_open == 0  # tab closed at the end


def test_a_collapsed_report_card_is_opened_then_read(tmp_path):
    # An unattended run finished with the report card collapsed: no report toolbar on the page.
    s = (FIX / "done_collapsed.txt").read_text()
    assert not dr.find_ref(s, "report_done") and dr.report_card_ref(s) == "@e199"
    run, fake, _ = run_it(tmp_path, end="done_collapsed")
    assert run["status"] == "completed"
    assert (tmp_path / run["run_id"] / "report.md").read_text().startswith("# AAIF report")
    last_click = [c for c in fake.calls if c[0] == "click"][-1]
    assert last_click[last_click.index("--element") + 1] == "@e199"


def test_no_card_click_while_research_runs():
    assert dr.report_card_ref((FIX / "running.txt").read_text()) is None


def test_start_follows_the_ui_order(tmp_path):
    _, fake, _ = run_it(tmp_path)
    clicks = [c for c in fake.calls if c[0] == "click"]
    assert [c[2] for c in clicks] == ["@e13", "@e31", "@e36", "@e179"]  # tools, deep research, send, start
    assert fake.calls[0][:3] == ["tab", "create", "--url"] and fake.calls[0][3].startswith("https://gemini.google.com")


def test_sticky_model_is_switched_to_auto_before_deep_research(tmp_path):
    """2026-11-29: Deep research on the picker's sticky deeper-analysis model never produced a plan, so dr picks Auto first."""
    fake = FakeOrca(first="composer_sticky")
    run_it(tmp_path, runner=fake)
    clicked = []
    for c in fake.calls:
        if c[0] == "click":
            clicked.append(c[2])
    assert clicked[:4] == ["@e74", "@e81", "@e71", "@e31"]  # picker, Auto, tools, deep research
    assert fake.phase in ("done", "running", "plan")


def test_auto_model_already_selected_is_not_touched():
    snap_auto = (FIX / "composer_auto.txt").read_text()
    assert dr.find_ref(snap_auto, "mode_picker")
    assert dr.find_ref((FIX / "mode_menu.txt").read_text(), "mode_auto")


def test_error_reply_instead_of_plan_exits_with_the_distinct_code(tmp_path):
    """2026-11-29: Gemini answered 'Sorry, something went wrong' to the send; dr waited out the step timeout."""
    class ErrorReply(FakeOrca):
        def _snapshot(self):
            if self.phase == "plan":
                return snap("plan_error")
            return super()._snapshot()
    clk = Clock()
    fake = ErrorReply()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError) as e:
        eng.start("What is AAIF?")
    assert e.value.code == dr.EXIT_NOPLAN == 6
    assert "something went wrong" in str(e.value).lower() and "research plan" in str(e.value)
    assert clk.t < 30  # no step-timeout wait
    assert sum(1 for c in fake.calls if c[:2] == ["tab", "create"]) == 3  # a send that drew an error is retried twice


def test_research_stuck_on_starting_is_failed_not_timed_out(tmp_path):
    """2026-11-29: a run sat on 'Starting research...' until the 3600s timeout."""
    class Stuck(FakeOrca):
        def _snapshot(self):
            if self.phase == "running":
                return snap("running").replace("Stop response", "Stop response") + '\n  - StaticText "Starting research..."\n'
            return super()._snapshot()
    fake = Stuck()
    run, _, clk = run_it(tmp_path, runner=fake, cfg=dict(CFG, start_stall=120.0))
    assert run["status"] == "failed"
    assert clk.t < 600
    assert "Starting research" in json.loads((tmp_path / run["run_id"] / "interaction.json").read_text())["reason"]


def test_deep_research_under_more_tools_submenu(tmp_path):
    """2026-11-29: the tools menu lists Deep research only under 'More tools'; the run timed out on the menu."""
    class Collapsed(FakeOrca):
        FLOW = {**FakeOrca.FLOW, ("composer", r"^Upload & tools"): "tools_menu_collapsed"}
    fake = Collapsed()
    run, _, _ = run_it(tmp_path, runner=fake)
    assert run["status"] == "completed"
    names = [c for c in fake.calls if c[0] == "click"]
    assert [c[2] for c in names][:3] == ["@e13", "@e33", "@e35"]  # tools, More tools, Deep research


def test_old_ui_table_has_no_more_tools_entry():
    assert dr.find_ref((FIX / "tools_menu_collapsed.txt").read_text(), "more_tools")
    assert not dr.find_ref((FIX / "tools_menu_collapsed.txt").read_text(), "deep_research")


def test_no_api_key_anywhere(tmp_path):
    _, fake, _ = run_it(tmp_path)
    assert not any("key" in " ".join(c).lower() for c in fake.calls)
    src = (HERE / "dr.py").read_text()
    assert "GEMINI_API_KEY" not in src and "generativelanguage" not in src and "x-goog-api-key" not in src


def test_backoff_grows_and_caps(tmp_path):
    _, _, clk = run_it(tmp_path, running_polls=8)
    polls = [s for s in clk.sleeps if s >= 5.0]
    assert polls[:3] == [5.0, 7.5, 11.25]
    assert max(polls) == 30.0 and polls == sorted(polls)


def test_timeout_closes_tab_and_marks_timeout(tmp_path):
    run, fake, _ = run_it(tmp_path, running_polls=10_000, cfg=dict(CFG, timeout=60.0))
    assert run["status"] == "timeout"
    assert fake.tabs_open == 0
    assert run["report_md"] == "" and not (tmp_path / run["run_id"] / "report.md").exists()


def test_failed_run_has_no_report(tmp_path):
    run, _, _ = run_it(tmp_path, end="failed")
    assert run["status"] == "failed" and run["citations"] == []
    assert (tmp_path / run["run_id"] / "interaction.json").exists()
    assert not (tmp_path / run["run_id"] / "report.md").exists()


def test_conversation_is_never_deleted(tmp_path):
    run, fake, _ = run_it(tmp_path, delete_remote=True)
    assert run["status"] == "completed" and run["remote_deleted"] is False
    assert not any(c[0] in ("delete", "dialog") for c in fake.calls)


def test_signed_out_is_a_login_error_not_a_hang(tmp_path):
    fake = FakeOrca(first_snap=(FIX / "signed_out_tools_menu.txt").read_text())
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError) as e:
        eng.start("q")
    assert e.value.code == dr.EXIT_LOGIN and "sign in" in str(e.value).lower()
    assert not any(c[0] == "fill" for c in fake.calls)  # nothing submitted
    assert fake.tabs_open == 0


def test_tab_that_never_paints_fails_fast_with_its_own_exit_code(tmp_path):
    fake = FakeOrca()
    fake.dark = True
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError) as e:
        eng.start("q")
    assert e.value.code == dr.EXIT_NOPAINT == 5 and "not painting" in str(e.value)
    assert not any(c[0] in ("snapshot", "fill") for c in fake.calls)  # never polled or submitted
    assert clk.t == 0 and fake.tabs_open == 0  # no waiting, tab closed


def test_main_run_exits_5_when_display_is_dark(tmp_path, capsys):
    fake = FakeOrca()
    fake.dark = True
    base = ["--runs-dir", str(tmp_path)]
    assert dr.main(base + ["run", "q?"], runner=fake, lint=lambda q: []) == dr.EXIT_NOPAINT
    assert "not painting" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_notebook_import_and_attach_also_fail_fast_on_a_dark_tab(tmp_path):
    fake = FakeOrca()
    fake.dark = True
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError) as e:
        eng.poll("abc123def")  # --attach path opens its own tab
    assert e.value.code == dr.EXIT_NOPAINT and clk.t == 0 and fake.tabs_open == 0
    nb = FakeNotebook()
    nb.dark = True
    run, rdir = audited_two_urls(tmp_path)
    with pytest.raises(dr.DrError) as e:
        dr.notebook_import(run, rdir, nb, sleep=clk.sleep, clock=clk.now)
    assert e.value.code == dr.EXIT_NOPAINT and not any(c[0] == "snapshot" for c in nb.calls)


def test_dark_attach_leaves_no_run_file(tmp_path):
    fake = FakeOrca()
    fake.dark = True
    assert dr.main(["--runs-dir", str(tmp_path), "run", "--attach", "abc123def", "q?"],
                   runner=fake, lint=lambda q: []) == dr.EXIT_NOPAINT
    assert list(tmp_path.iterdir()) == [] and fake.tabs_open == 0


def test_attach_closes_its_tab_when_the_open_fails_midway(tmp_path):
    class BadSwitch(FakeOrca):
        def __call__(self, args):
            if args[:2] == ["tab", "switch"]:
                raise dr.DrError("switch failed", dr.EXIT_API)
            return super().__call__(args)
    fake = BadSwitch()
    eng = dr.GeminiWebEngine(CFG, runner=fake)
    with pytest.raises(dr.DrError):
        eng.attach("abc123def")
    assert fake.tabs_open == 0


def test_missing_ui_element_times_out_with_its_name(tmp_path):
    class Stuck(FakeOrca):
        def _snapshot(self):
            return snap("composer")  # tools click never opens a menu
        def _click(self, ref):
            pass
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=Stuck(), sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError, match="tools menu entry"):
        eng.start("q")


def test_pointer_clicks_that_miss_fall_back_to_a_dom_click(tmp_path):
    class Swallow(FakeOrca):
        def _click(self, ref):
            if getattr(self, "in_dom", False) or ref not in ("@e13", "@e31", "@e36", "@e179"):
                return super()._click(ref)

        def __call__(self, args):
            self.in_dom = args[0] == "eval"
            return super().__call__(args)
    _, fake, _ = run_it(tmp_path, runner=Swallow())
    flat = [p for pats in fake.dom_clicks for p in pats]
    assert any(p.startswith("^(Upload") for p in flat)
    assert fake.phase in ("done", "running")


def test_deep_research_already_selected_is_not_toggled_off(tmp_path):
    _, fake, _ = run_it(tmp_path, runner=FakeOrca(first="composer_dr"))
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert "@e13" not in clicks and "@e31" not in clicks


def test_orca_missing_binary_message():
    with pytest.raises(dr.DrError, match="not found"):
        dr.orca_runner("/nonexistent/orca-xyz")(["status"])


def test_cli_has_no_key_argument():
    helptext = dr.build_parser().format_help()
    assert "--key" not in helptext and "api-key" not in helptext


def test_signed_in_captures_map_to_every_ui_key():
    def has(name, key, table=None):
        return dr.find_ref(snap(name), key, table)
    assert has("composer", "prompt") and has("composer", "tools") and not has("composer", "signed_out")
    assert has("tools_menu", "deep_research")
    assert has("composer_dr", "deep_research_on") and not has("composer", "deep_research_on")
    assert has("ready_to_send", "send")
    assert has("plan", "start_research") and not has("plan", "running")
    assert has("running", "running") and not has("running", "report_done")
    assert has("done", "report_done") and has("done", "share_export") and not has("done", "running")


def test_drifted_2026_11_27_ui_is_found_by_role_and_name():
    """Captured 2026-11-27: no Deselect chip; Deep research mode shows a Sources button."""
    comp, menu = snap("composer"), snap("tools_menu")
    assert dr.find_ref(comp, "tools") == "@e13"
    assert dr.find_ref(comp, "prompt") == "@e20"
    assert dr.find_ref(menu, "deep_research") == "@e31"
    assert dr.find_ref(comp, "deep_research_on") is None
    assert dr.find_ref(snap("composer_dr"), "deep_research_on") == "@e34"
    assert dr.find_ref(snap("ready_to_send"), "send") == "@e36"
    assert dr.find_ref(snap("ready_to_send"), "deep_research_on") == "@e34"


def test_pre_drift_chip_is_still_recognised():
    legacy = snap("legacy_composer_dr")
    assert "Sources" not in legacy
    ref = dr.find_ref(legacy, "deep_research_on")
    assert ref == "@e38" and "Deselect" in next(n for _, n, r in dr.parse_snapshot(legacy) if r == ref)


def test_tools_button_matches_both_labels():
    for label in ("Upload & tools", "Tools"):
        s = f'- button "{label}" [expanded=false, ref=e1]'
        assert dr.find_ref(s, "tools") == "@e1"


def test_fixtures_carry_no_personal_data():
    banned = re.compile(r"Google Account|/home/|Neon|Retail options|Find the subject|Brainstorm consulting"
                        r"|[\w.+-]+@[\w-]+\.[a-z]{2,}", re.I)
    for f in FIX.iterdir():
        if f.suffix == ".json":
            continue  # report text is public document content
        assert not banned.search(f.read_text()), f.name


def test_menu_item_already_checked_is_not_clicked(tmp_path):
    class Checked(FakeOrca):
        def _snapshot(self):
            s = super()._snapshot()
            return s.replace('"Deep research" [checked=false', '"Deep research" [checked=true') \
                if self.phase == "tools_menu" else s
    assert dr.is_checked(snap("tools_menu").replace('"Deep research" [checked=false',
                                                    '"Deep research" [checked=true'), "deep_research")
    assert not dr.is_checked(snap("tools_menu"), "deep_research")
    _, fake, _ = run_it(tmp_path, runner=Checked())
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert "@e31" not in clicks and "@e36" in clicks and fake.filled


def test_start_research_click_that_never_lands_raises(tmp_path):
    class Dead(FakeOrca):
        def _click(self, ref):
            if ref != "@e179":
                super()._click(ref)

        def __call__(self, args):
            if args[0] == "eval" and "getAttribute('aria-label')" in args[args.index("--expression") + 1] \
                    and "Start research" in args[args.index("--expression") + 1]:
                return json.dumps({"ok": True, "result": {"result": True}})
            return super().__call__(args)
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=Dead(), sleep=clk.sleep, clock=clk.now)
    with pytest.raises(dr.DrError, match="research to start"):
        eng.start("q")


def test_slow_conversation_url_never_sends_twice(tmp_path):
    class SlowUrl(FakeOrca):
        urls = 0

        def __call__(self, args):
            if args[0] == "eval" and "location.href" in args[args.index("--expression") + 1]:
                self.urls += 1
                if self.urls < 25:  # the URL lags the click past the 8 s window
                    return json.dumps({"ok": True, "result": {"result": "https://gemini.google.com/app"}})
            return super().__call__(args)
    _, fake, _ = run_it(tmp_path, cfg=dict(CFG, step_timeout=120.0), runner=SlowUrl())
    sends = [c for c in fake.calls if c[0] == "click" and c[2] == "@e36"]
    sends += [c for c in fake.calls if c[0] == "eval" and "Send message" in " ".join(c)]
    assert len(sends) == 1


def test_tab_is_made_active_after_open(tmp_path):
    f = FakeOrca()
    b = dr.OrcaBrowser(f)
    b.open("https://gemini.google.com/app")
    assert f.switched == PAGE


def test_real_report_capture_runs_end_to_end(tmp_path):
    report = json.loads((FIX / "report_dom_result.json").read_text())["markdown"]
    fake = FakeOrca(report=report)
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "q", CFG, tmp_path, sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5)
    assert run["status"] == "completed"
    assert report.startswith("# CloudEvents Specification Required Attribute Set")
    assert len(run["citations"]) == 79 and len({c["url"] for c in run["citations"]}) == 20
    assert all(c["url"].startswith("https://") for c in run["citations"])
    assert all(not c["claim_span"].startswith("[") for c in run["citations"])


def test_attach_skips_submission(tmp_path):
    fake = FakeOrca(first="running")
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=fake, sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "q", CFG, tmp_path, sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5, attach="abc123def")
    assert run["status"] == "completed" and run["interaction_id"] == "abc123def"
    assert not any(c[0] in ("fill",) for c in fake.calls)
    assert fake.calls[0][:3] == ["tab", "create", "--url"] and fake.calls[0][3].endswith("/app/abc123def")


def test_browser_profile_is_passed_to_new_tabs(tmp_path):
    fake = FakeOrca()
    clk = Clock()
    eng = dr.GeminiWebEngine(dict(CFG, browser_profile="prof-1"), runner=fake, sleep=clk.sleep, clock=clk.now)
    eng.start("q")
    assert fake.calls[0][:5] == ["tab", "create", "--url", "https://gemini.google.com/app", "--profile"]
    assert fake.calls[0][5] == "prof-1"
    fake2 = FakeOrca()
    dr.GeminiWebEngine(CFG, runner=fake2, sleep=clk.sleep, clock=clk.now).start("q")
    assert "--profile" not in fake2.calls[0]


# ------------------------------------------------------------ citations / usage

def test_citation_claim_widens_to_its_line():
    cites = dr.extract_citations(SMALL_REPORT)
    assert cites[0]["claim_span"].startswith("Agent Skills was donated on 2026-10-22")
    assert cites[1]["claim_span"] == cites[2]["claim_span"]


def test_citation_long_link_yields_containing_sentence_with_label():
    md = (
        "First unrelated sentence.\n\n"
        "Widgets shipped 4200 units in Q3 2026 according to "
        "[Quarterly Widget Manufacturing Report 2026 - Example Org](https://example.org/reports/2026/q3/widgets-long-slug). "
        "Second sentence cites [Another Very Long Source Title Here](https://example.org/other/long/path).\n"
    )
    cites = dr.extract_citations(md)
    assert len(cites) == 2
    assert cites[0]["claim_span"] == (
        "Widgets shipped 4200 units in Q3 2026 according to "
        "Quarterly Widget Manufacturing Report 2026 - Example Org."
    )
    assert "https://" not in cites[0]["claim_span"]
    assert cites[1]["claim_span"] == "Second sentence cites Another Very Long Source Title Here."


def test_citation_multiple_links_in_one_sentence_share_claim_span():
    md = (
        "Both [First Long Source Title](https://example.org/one/long/url) and "
        "[Second Long Source Title](https://example.org/two/long/url) confirm the 42% gain. "
        "Trailing sentence."
    )
    cites = dr.extract_citations(md)
    assert len(cites) == 2
    assert cites[0]["claim_span"] == cites[1]["claim_span"]
    assert cites[0]["claim_span"] == "Both First Long Source Title and Second Long Source Title confirm the 42% gain."


def test_citation_bullet_and_maxlen_cap():
    long_body = "word " * 120
    md = (
        "- Short bullet claim [Report Label](https://example.org/bullet)\n"
        f"- {long_body}[Long Label](https://example.org/long).\n"
    )
    cites = dr.extract_citations(md)
    assert cites[0]["claim_span"] == "- Short bullet claim Report Label"
    assert len(cites[1]["claim_span"]) == 400
    assert cites[1]["claim_span"].startswith("- word word")


def test_citation_abbreviations_and_label_periods_do_not_split_sentence():
    md = (
        "1. In e.g. cold climates, [Dr. Smith. Field Study](https://example.org/study) measured 12 cm of frost. "
        "Next sentence."
    )
    cites = dr.extract_citations(md)
    assert len(cites) == 1
    assert cites[0]["claim_span"] == "1. In e.g. cold climates, Dr. Smith. Field Study measured 12 cm of frost."


def test_cost_lists_runs_without_prices(tmp_path):
    run_it(tmp_path)
    rep = dr.cost_report(tmp_path)
    assert rep["total"]["runs"] == 1 and rep["total"]["unpriced_runs"] == 1


def test_cost_empty_dir(tmp_path):
    assert dr.cost_report(tmp_path / "nope")["total"]["runs"] == 0


# ------------------------------------------------------------ audit

def completed_run(tmp_path):
    run, _, _ = run_it(tmp_path)
    return run, tmp_path / run["run_id"]


def fake_fetch(table):
    def f(url):
        v = table[url]
        if isinstance(v, Exception):
            raise v
        return 200, v
    return f


def test_aggregate_claim_rules():
    agg = dr.aggregate_claim
    assert agg(["CONFIRMED", "REFUTED"]) == "WEAKENED"
    assert agg(["CONFIRMED", "UNREACHABLE"]) == "CONFIRMED"
    assert agg(["WEAKENED", "REFUTED"]) == "WEAKENED"
    assert agg(["REFUTED", "UNREACHABLE"]) == "REFUTED"
    assert agg(["UNREACHABLE"]) == "UNREACHABLE"


def test_audit_verdicts_and_summary(tmp_path):
    run, rdir = completed_run(tmp_path)
    fetch = fake_fetch({"https://example.org/a": "page a", "https://example.org/b": dr.DrError("HTTP 404")})
    judged = []

    def judge(claim, page):
        judged.append((claim, page))
        return ("CONFIRMED", "ok") if "donated" in claim else ("WEAKENED", "meh")
    audit = dr.audit_run(run, rdir, judge, fetch)
    verdicts = [(i["url"], i["verdict"]) for i in audit["items"]]
    assert verdicts == [("https://example.org/a", "CONFIRMED"), ("https://example.org/b", "UNREACHABLE"),
                        ("https://example.org/a", "WEAKENED")]
    assert len(judged) == 2  # unreachable url is never judged
    s = audit["summary"]
    assert s["claims"] == {"CONFIRMED": 1, "WEAKENED": 1, "REFUTED": 0, "UNREACHABLE": 0}
    # claim 2 has b UNREACHABLE and a WEAKENED -> WEAKENED
    assert s["pairs"] == {"CONFIRMED": 1, "WEAKENED": 1, "REFUTED": 0, "UNREACHABLE": 1}
    assert json.loads((rdir / "audit.json").read_text())["summary"] == s


def test_audit_judge_failure_is_never_confirmed(tmp_path):
    run, rdir = completed_run(tmp_path)

    def judge(claim, page):
        raise dr.DrError("judge exited 1")
    audit = dr.audit_run(run, rdir, judge, fake_fetch({"https://example.org/a": "x", "https://example.org/b": "y"}))
    assert {i["verdict"] for i in audit["items"]} == {"UNREACHABLE"}
    assert all(i["reason"].startswith("unjudged") for i in audit["items"])


def test_audit_fetches_each_url_once(tmp_path):
    run, rdir = completed_run(tmp_path)
    n = []

    def fetch(url):
        n.append(url)
        return 200, "t"
    dr.audit_run(run, rdir, lambda c, p: ("CONFIRMED", ""), fetch)
    assert sorted(n) == ["https://example.org/a", "https://example.org/b"]


def test_parse_judge_output_claude_envelope_and_bare():
    env = json.dumps({"type": "result", "result": 'Sure.\n{"verdict": "refuted", "reason": "no"}'})
    assert dr.parse_judge_output(env) == ("REFUTED", "no")
    assert dr.parse_judge_output('{"verdict": "CONFIRMED", "reason": "yes"}') == ("CONFIRMED", "yes")


@pytest.mark.parametrize("out", ["no json", '{"verdict": "MAYBE"}', json.dumps({"result": "nothing"})])
def test_parse_judge_output_rejects(out):
    with pytest.raises(dr.DrError):
        dr.parse_judge_output(out)


def test_command_judge_runs_configured_command(tmp_path):
    script = tmp_path / "judge.sh"
    script.write_text('#!/bin/sh\ncat >/dev/null\necho \'{"verdict": "WEAKENED", "reason": "stub"}\'\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    assert dr.make_command_judge(str(script), 10)("claim", "page") == ("WEAKENED", "stub")


def test_command_judge_nonzero_exit(tmp_path):
    with pytest.raises(dr.DrError):
        dr.make_command_judge("false", 10)("c", "p")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x.org/a", "http://127.0.0.1/x", "http://localhost/x"])
def test_fetch_refuses_non_public_targets(url):
    with pytest.raises(dr.DrError, match="scheme|public address"):
        dr.fetch_page(url)


class _FakeResponse:
    def __init__(self, body, status=200, content_type="text/html; charset=utf-8"):
        self._body = body
        self.status = status
        self.headers = {"Content-Type": content_type}

    def read(self, n=-1):
        chunk = self._body if n < 0 else self._body[:n]
        self._body = self._body[len(chunk):]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _make_pdf(lines):
    """Build a minimal valid PDF 1.4 document containing the given ASCII lines."""
    ops = ["BT /F1 12 Tf 50 750 Td 16 TL"]
    for i, ln in enumerate(lines):
        esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({esc}) Tj" if i == 0 else f"T* ({esc}) Tj")
    ops.append("ET\n")
    stream = "\n".join(ops).encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offs = []
    for o in objs:
        offs.append(len(buf))
        buf.extend(o)
    xref = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offs:
        buf.extend(f"{off:010d} 00000 n \n".encode())
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(buf)


def _patch_http(monkeypatch, body, content_type="text/html; charset=utf-8", status=200):
    monkeypatch.setattr(dr, "public_host", lambda host: True)
    monkeypatch.setattr(dr.urllib.request, "urlopen",
                        lambda req, timeout=20.0: _FakeResponse(body, status=status, content_type=content_type))


def test_fetch_page_extracts_pdf_by_content_type_and_magic(monkeypatch):
    if not dr.shutil.which("pdftotext"):
        pytest.skip("pdftotext not installed")
    pdf = _make_pdf([
        "Annual Widget Manufacturing Summary for 2026.",
        "Total shipments reached 4200 units across all four regions in the third quarter.",
        "Independent auditors verified the production ledger and confirmed zero restatements.",
        "Regional warehouses reported steady inventory turnover throughout the fiscal period.",
    ])
    _patch_http(monkeypatch, pdf, content_type="application/pdf")
    status, text = dr.fetch_page("https://example.org/report.pdf")
    assert status == 200
    assert "4200 units" in text and len(text) >= dr.MIN_PAGE_TEXT

    # Also detected by %PDF magic even when served as octet-stream.
    _patch_http(monkeypatch, pdf, content_type="application/octet-stream")
    status2, text2 = dr.fetch_page("https://example.org/download")
    assert status2 == 200 and "4200 units" in text2


def test_fetch_page_pdf_without_pdftotext_is_unreachable(tmp_path, monkeypatch):
    pdf = _make_pdf(["Sample PDF line."])
    _patch_http(monkeypatch, pdf, content_type="application/pdf")
    monkeypatch.setattr(dr.shutil, "which", lambda name: None)
    run, rdir = completed_run(tmp_path)
    called = []
    audit = dr.audit_run(run, rdir, lambda c, p: called.append((c, p)) or ("CONFIRMED", ""), dr.fetch_page)
    assert not called
    assert {i["verdict"] for i in audit["items"]} == {"UNREACHABLE"}
    assert all("pdftotext" in i["reason"] for i in audit["items"])


def test_fetch_page_corrupt_pdf_is_unreachable(tmp_path, monkeypatch):
    if not dr.shutil.which("pdftotext"):
        pytest.skip("pdftotext not installed")
    _patch_http(monkeypatch, b"%PDF-1.4\nnot a real pdf payload", content_type="application/pdf")
    run, rdir = completed_run(tmp_path)
    called = []
    audit = dr.audit_run(run, rdir, lambda c, p: called.append((c, p)) or ("CONFIRMED", ""), dr.fetch_page)
    assert not called
    assert {i["verdict"] for i in audit["items"]} == {"UNREACHABLE"}
    assert all("PDF" in i["reason"] for i in audit["items"])


def test_fetch_page_empty_shell_html_is_unreachable_without_judging(tmp_path, monkeypatch):
    shell_html = (HERE / "fixtures" / "empty_shell.html").read_bytes()
    _patch_http(monkeypatch, shell_html, content_type="text/html; charset=utf-8")
    with pytest.raises(dr.DrError, match="^no readable text$"):
        dr.fetch_page("https://example.org/thread")
    run, rdir = completed_run(tmp_path)
    called = []
    audit = dr.audit_run(run, rdir, lambda c, p: called.append((c, p)) or ("CONFIRMED", ""), dr.fetch_page)
    assert not called
    assert {i["verdict"] for i in audit["items"]} == {"UNREACHABLE"}
    assert {i["reason"] for i in audit["items"]} == {"no readable text"}


def test_fetch_page_normal_html_above_floor_succeeds(monkeypatch):
    body = ("<html><head><title>Report</title><script>var x=1;</script></head><body><p>"
            + "Widgets shipped 4200 units in Q3 2026 across all four regions. " * 6
            + "</p></body></html>").encode()
    _patch_http(monkeypatch, body, content_type="text/html; charset=utf-8")
    status, text = dr.fetch_page("https://example.org/article")
    assert status == 200 and "4200 units" in text and "var x=1" not in text


def test_judge_prompt_targets_claim_sentence_and_rejects_title_only(tmp_path):
    assert "CLAIM sentence" in dr.JUDGE_PROMPT
    assert "title" in dr.JUDGE_PROMPT.lower() and "not support" in dr.JUDGE_PROMPT.lower()
    seen = tmp_path / "prompt.txt"
    script = tmp_path / "capture_judge.sh"
    script.write_text(f'#!/bin/sh\ncat > "{seen}"\necho \'{{"verdict": "REFUTED", "reason": "title only"}}\'\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    v, why = dr.make_command_judge(str(script), 10)("Widgets shipped 4200 units in Q3.", "Widget Report")
    assert (v, why) == ("REFUTED", "title only")
    prompt = seen.read_text()
    assert "CLAIM sentence" in prompt and "not support" in prompt
    assert "Widgets shipped 4200 units in Q3." in prompt


# ------------------------------------------------------------ kb sink

def fake_kb(tmp_path, with_tier=True, rc=0):
    """A kb stand-in: --help lists --tier or not; ingest appends its argv to a log."""
    log = tmp_path / "kb.log"
    help_text = "Options:\n      --tier <TIER>  tier\n" if with_tier else "Options:\n      --project <P>\n"
    p = tmp_path / ("kb_tier" if with_tier else "kb_old")
    p.write_text(f'#!/bin/sh\nif [ "$2" = "--help" ]; then printf "{help_text}"; exit 0; fi\n'
                 f'echo "$@" >> {log}\nexit {rc}\n')
    p.chmod(0o755)
    return str(p), log


def audited(tmp_path):
    run, rdir = completed_run(tmp_path)
    dr.audit_run(run, rdir, lambda c, p: ("CONFIRMED", "ok"), fake_fetch({"https://example.org/a": "a", "https://example.org/b": "b"}))
    return run, rdir


def parse_fm(path):
    lines = path.read_text().split("\n")
    assert lines[0] == "---"
    end = lines.index("---", 1)
    return {k: json.loads(v) for k, v in (ln.split(": ", 1) for ln in lines[1:end])}


def test_kb_sink_refuses_unaudited(tmp_path):
    run, rdir = completed_run(tmp_path)
    kb, _ = fake_kb(tmp_path)
    with pytest.raises(dr.DrError, match="un-audited"):
        dr.sink_kb(run, rdir, "research", False, kb)


def test_kb_sink_allow_unaudited_marks_sources(tmp_path):
    run, rdir = completed_run(tmp_path)
    kb, log = fake_kb(tmp_path)
    out, _ = dr.sink_kb(run, rdir, "research", True, kb)
    fm = parse_fm(out)
    assert fm["audit"] == "unaudited" and {s["verdict"] for s in fm["sources"]} == {"UNAUDITED"}
    assert "--tier inbox" in log.read_text()


def test_kb_sink_refuses_without_tier_flag(tmp_path):
    run, rdir = audited(tmp_path)
    kb, log = fake_kb(tmp_path, with_tier=False)
    with pytest.raises(dr.DrError, match="--tier"):
        dr.sink_kb(run, rdir, "research", False, kb)
    assert not log.exists() and not (rdir / "kb").exists()


def test_kb_sink_refuses_missing_kb_binary(tmp_path):
    run, rdir = audited(tmp_path)
    with pytest.raises(dr.DrError, match="--tier"):
        dr.sink_kb(run, rdir, "research", False, str(tmp_path / "nokb"))


def test_kb_sink_never_ingests_promoted(tmp_path):
    run, rdir = audited(tmp_path)
    kb, log = fake_kb(tmp_path)
    dr.sink_kb(run, rdir, "research", False, kb)
    args = log.read_text().split()
    assert args[:3] == ["ingest", "--tier", "inbox"]


def test_kb_sink_failed_run_refused(tmp_path):
    run, _, _ = run_it(tmp_path, end="failed")
    with pytest.raises(dr.DrError, match="failed"):
        dr.sink_kb(run, tmp_path / run["run_id"], "research", True, "kb")


def test_frontmatter_contract(tmp_path):
    run, rdir = audited(tmp_path)
    out, _ = dr.sink_kb(run, rdir, "myproj", False, "unused", render_only=True)
    fm = parse_fm(out)
    for k in dr.REQUIRED_FM:
        assert k in fm, k
    assert fm["project"] == "myproj" and fm["category"] == "research"
    assert fm["source_type"] == "gemini-deep-research"
    assert fm["source"] == "gemini-web:abc123def"
    assert fm["trace_uri"] == Path(run["raw_path"]).resolve().as_uri()
    assert Path(urllib.parse.urlparse(fm["trace_uri"]).path).exists()
    assert fm["run_id"] == run["run_id"] and fm["producer_model"] == "gemini-web-deep-research"
    assert fm["confidence"] <= 0.4 and fm["status"] == "inbox"
    assert fm["needs_human_review"] is True and fm["half_life_days"] == 90
    assert {s["url"] for s in fm["sources"]} == {"https://example.org/a", "https://example.org/b"}
    assert all(s["verdict"] == "CONFIRMED" and s["fetched_at"] for s in fm["sources"])
    assert out.read_text().split("---\n", 2)[2].lstrip().startswith("# AAIF report")


def test_render_only_never_calls_kb(tmp_path):
    run, rdir = audited(tmp_path)
    kb, log = fake_kb(tmp_path)
    dr.sink_kb(run, rdir, "research", False, kb, render_only=True)
    assert not log.exists()


def good_fm():
    return {"title": "t", "project": "research", "category": "research", "source_type": "gemini-deep-research",
            "source": "gemini-web:x", "trace_uri": "file:///p", "run_id": "r", "producer_model": "m",
            "confidence": 0.3, "status": "inbox", "needs_human_review": True, "sources": [], "half_life_days": 90}


@pytest.mark.parametrize("field,bad", [
    ("category", "reference"), ("source_type", "manual"), ("source", "x"), ("status", "promoted"),
    ("needs_human_review", False), ("confidence", 0.41), ("confidence", True), ("confidence", "0.3"),
    ("half_life_days", 30), ("trace_uri", ""), ("trace_uri", "/abs/path/without/scheme"), ("producer_model", ""), ("sources", [{"url": "u"}]),
])
def test_frontmatter_invariants_fail_on_violation(field, bad):
    dr.validate_frontmatter(good_fm())
    fm = good_fm()
    fm[field] = bad
    with pytest.raises(dr.DrError):
        dr.validate_frontmatter(fm)


@pytest.mark.parametrize("field", dr.REQUIRED_FM)
def test_frontmatter_missing_field_fails(field):
    fm = good_fm()
    del fm[field]
    with pytest.raises(dr.DrError, match="missing"):
        dr.validate_frontmatter(fm)


def test_build_frontmatter_clamps_confidence(tmp_path):
    run, rdir = audited(tmp_path)
    audit = json.loads((rdir / "audit.json").read_text())
    assert dr.build_frontmatter(run, audit, "p", confidence=0.9)["confidence"] == 0.4


# ------------------------------------------------------------ legacy runs

def legacy_run(tmp_path):
    rdir = tmp_path / "20260101T000000Z-0001"
    rdir.mkdir(parents=True)
    (rdir / "interaction.json").write_text("{}")
    (rdir / "report.md").write_text("# old\n\nA claim long enough to matter ([s](https://example.org/a)).\n")
    run = {"run_id": rdir.name, "question": "old q", "engine": "gemini-deep-research",
           "agent": "deep-research-preview-04-2026", "interaction_id": "int_old", "started": "t",
           "finished": "2026-01-01T00:00:00Z", "status": "completed", "usage": {"total_tokens": 7},
           "cost_estimate": 0.5, "raw_path": str(rdir / "interaction.json"),
           "report_md": (rdir / "report.md").read_text(), "citations": []}
    dr.write_json(rdir / "run.json", run)
    return rdir


def test_legacy_interactions_run_still_loads_audits_and_renders(tmp_path):
    rdir = legacy_run(tmp_path)
    run, _ = dr.load_run(tmp_path, rdir.name)
    run["citations"] = dr.extract_citations(run["report_md"])
    audit = dr.audit_run(run, rdir, lambda c, p: ("CONFIRMED", "ok"), lambda u: (200, "x"))
    assert audit["summary"]["claims"]["CONFIRMED"] == 1
    out, _ = dr.sink_kb(run, rdir, "research", False, "unused", render_only=True)
    assert parse_fm(out)["source"] == "gemini-interactions:int_old"
    assert dr.cost_report(tmp_path)["total"]["total_tokens"] == 7


def test_validate_accepts_both_source_prefixes_and_rejects_others():
    for ok in ("gemini-web:abc", "gemini-interactions:abc"):
        dr.validate_frontmatter(dict(good_fm(), source=ok))
    with pytest.raises(dr.DrError):
        dr.validate_frontmatter(dict(good_fm(), source="manual:abc"))


# ------------------------------------------------------------ notebook import

class FakeNotebook:
    """Replays the real Gemini Notebook captures; a click on the right element advances the phase."""

    SNAP = {"splash": "nb_splash", "create_form": "nb_create_form",
            "create_filled": "nb_create_form_filled", "empty": "nb_empty_notebook",
            "sources_menu": "nb_sources_menu", "text_dialog": "nb_text_dialog",
            "links_dialog": "nb_links_dialog", "with_sources": "nb_with_sources"}
    FLOW = {
        ("splash", r"^View my notebooks"): "create_form",
        ("create_filled", r"^Create notebook"): "empty",
        ("empty", r"^Add sources"): "sources_menu",
        ("with_sources", r"^\d+ Sources"): "sources_menu",
        ("sources_menu", r"^Copied text"): "text_dialog",
        ("sources_menu", r"^Add websites"): "links_dialog",
        ("text_dialog", r"^Add text"): "with_sources",
        ("links_dialog", r"^Insert"): "with_sources",
    }

    def __init__(self, signed_out=False, first="create_form"):
        self.calls, self.phase, self.signed_out = [], first, signed_out
        self.filled, self.tabs, self.created = [], 0, False

    def __call__(self, args):
        self.calls.append(list(args))
        cmd = args[0]
        if cmd == "tab" and args[1] == "create":
            self.tabs += 1
            return json.dumps({"ok": True, "result": {"browserPageId": PAGE}})
        if cmd == "tab" and args[1] == "switch":
            return json.dumps({"ok": True, "result": {}})
        if cmd == "tab":
            self.tabs -= 1
            return json.dumps({"ok": True, "result": {}})
        if cmd == "snapshot":
            if self.signed_out:
                return '- button "Sign in to Gemini" [ref=e40]\n'
            return snap(self.SNAP[self.phase])
        if cmd == "click":
            ref = args[args.index("--element") + 1]
            for role, name, r in dr.parse_snapshot(snap(self.SNAP[self.phase])):
                if r == ref:
                    for (ph, pat), nxt in self.FLOW.items():
                        if ph == self.phase and re.search(pat, name):
                            self.phase = nxt
                            self.created = self.created or nxt == "empty"
                            return json.dumps({"ok": True, "result": {}})
            raise AssertionError(f"click on unknown ref {ref} in {self.phase}")
        if cmd == "fill":
            self.filled.append((self.phase, args[args.index("--value") + 1]))
            if self.phase == "create_form":
                self.phase = "create_filled"
            return json.dumps({"ok": True, "result": {}})
        if cmd == "eval":
            if "requestAnimationFrame" in args[args.index("--expression") + 1]:
                return json.dumps({"ok": True, "result": {"result": "stalled" if getattr(self, "dark", False) else "painted"}})
            url = "https://gemini.google.com/notebook/00000000-0000-0000-0000-000000000000" \
                if self.created or self.phase not in ("create_form", "create_filled") else "https://gemini.google.com/notebooks/create"
            return json.dumps({"ok": True, "result": {"result": url}})
        raise AssertionError(args)


def test_notebook_requires_audit(tmp_path):
    run, rdir = completed_run(tmp_path)
    with pytest.raises(dr.DrError, match="un-audited"):
        dr.notebook_import(run, rdir, FakeNotebook())


def audited_two_urls(tmp_path):
    run, rdir = completed_run(tmp_path)
    dr.audit_run(run, rdir, lambda c, p: ("CONFIRMED", "") if "donated" in c else ("REFUTED", ""),
                 fake_fetch({"https://example.org/a": "a", "https://example.org/b": "b"}))
    return run, rdir


def test_notebook_creates_titled_notebook_then_adds_report_and_confirmed_urls(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    fake, clk = FakeNotebook(), Clock()
    got = dr.notebook_import(run, rdir, fake, sleep=clk.sleep, clock=clk.now, step_timeout=30, title="my title")
    assert got["urls_added"] == 1 and got["title"] == "my title"
    assert got["notebook_url"].startswith("https://gemini.google.com/notebook/")
    assert fake.filled[0] == ("create_form", "my title")
    assert fake.filled[1][0] == "text_dialog" and fake.filled[1][1].startswith("# AAIF report")
    assert fake.filled[2] == ("links_dialog", "https://example.org/a")
    assert fake.calls[0][:4] == ["tab", "create", "--url", "https://gemini.google.com/notebooks/create"]
    assert fake.tabs == 0


def test_notebook_default_title_comes_from_the_question(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    fake, clk = FakeNotebook(), Clock()
    dr.notebook_import(run, rdir, fake, sleep=clk.sleep, clock=clk.now, step_timeout=30)
    assert fake.filled[0][1] == "dr: What is AAIF?"


def test_notebook_first_visit_splash_is_dismissed(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    fake, clk = FakeNotebook(first="splash"), Clock()
    dr.notebook_import(run, rdir, fake, sleep=clk.sleep, clock=clk.now, step_timeout=30)
    assert fake.filled[0][0] == "create_form"


def test_notebook_existing_id_skips_creation_and_can_skip_report(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    fake, clk = FakeNotebook(first="with_sources"), Clock()
    got = dr.notebook_import(run, rdir, fake, notebook_id="abc", sleep=clk.sleep, clock=clk.now,
                             step_timeout=30, include_report=False)
    assert fake.calls[0][3] == "https://gemini.google.com/notebook/abc"
    assert [f[0] for f in fake.filled] == ["links_dialog"] and got["title"] is None


def test_notebook_links_go_in_small_space_separated_batches(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    urls = [f"https://example.org/p{i}" for i in range(7)]
    (rdir / "audit.json").write_text(json.dumps({"items": [{"url": u, "verdict": "CONFIRMED"} for u in urls]}))
    fake, clk = FakeNotebook(first="with_sources"), Clock()
    dr.notebook_import(run, rdir, fake, notebook_id="abc", sleep=clk.sleep, clock=clk.now,
                       step_timeout=30, include_report=False)
    batches = [v.split(" ") for ph, v in fake.filled]
    assert [len(x) for x in batches] == [3, 3, 1] and sum(batches, []) == urls
    assert not any("\n" in v for _, v in fake.filled)


def test_notebook_signed_out_is_a_login_error(tmp_path):
    run, rdir = audited_two_urls(tmp_path)
    fake, clk = FakeNotebook(signed_out=True), Clock()
    with pytest.raises(dr.DrError) as e:
        dr.notebook_import(run, rdir, fake, sleep=clk.sleep, clock=clk.now, step_timeout=30)
    assert e.value.code == dr.EXIT_LOGIN and not fake.filled and fake.tabs == 0


# ------------------------------------------------------------ cli

def test_cli_end_to_end_run_audit_render(tmp_path, capsys, monkeypatch):
    cfgp = tmp_path / "c.toml"
    judge = tmp_path / "judge.sh"
    judge.write_text('#!/bin/sh\ncat >/dev/null\necho \'{"verdict": "CONFIRMED", "reason": "s"}\'\n')
    judge.chmod(0o755)
    cfgp.write_text(f'poll_initial = 0.0\npoll_max = 0.0\njudge_cmd = "{judge}"\n')
    runs = tmp_path / "runs"
    base = ["--config", str(cfgp), "--runs-dir", str(runs)]
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    assert dr.main(base + ["run", "q?"], runner=FakeOrca()) == 0
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    monkeypatch.setattr(dr, "fetch_page", lambda url, t, m: (200, "page"))
    assert dr.main(base + ["audit", run_id]) == 0
    assert json.loads(capsys.readouterr().out)["claims"]["CONFIRMED"] == 2
    assert dr.main(base + ["sink", "kb", run_id, "--render-only"]) == 0
    assert Path(json.loads(capsys.readouterr().out)["file"]).exists()
    assert dr.main(base + ["notebook", run_id], runner=FakeNotebook()) == 0
    assert json.loads(capsys.readouterr().out)["urls_added"] == 2
    assert dr.main(base + ["cost"]) == 0
    assert json.loads(capsys.readouterr().out)["total"]["runs"] == 1


def test_cli_signed_out_exit_code(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    fake = FakeOrca(first_snap=(FIX / "signed_out_tools_menu.txt").read_text())
    rc = dr.main(["--runs-dir", str(tmp_path), "run", "q"], runner=fake, lint=lambda q: [])
    assert rc == dr.EXIT_LOGIN and "not signed in" in capsys.readouterr().err


def test_run_refuses_a_question_with_registry_terms(tmp_path, capsys):
    fake = FakeOrca()
    rc = dr.main(["--runs-dir", str(tmp_path), "run", "q"], runner=fake, lint=lambda q: ["Ember"])
    assert rc == dr.EXIT_FAIL and "Ember" in capsys.readouterr().err
    assert fake.filled is None  # nothing left the box


class _Done:
    def __init__(self, code, out=""):
        self.returncode, self.stdout = code, out


def test_outbound_terms_reads_lint_exit_codes():
    hit = lambda *a, **k: _Done(1, json.dumps({"ok": False, "terms": ["Ember"]}))
    assert dr.outbound_terms("x", run=hit) == ["Ember"]
    assert dr.outbound_terms("x", run=lambda *a, **k: _Done(0, "{}")) == []
    assert dr.outbound_terms("x", run=lambda *a, **k: _Done(2)) == []  # no ledger here

    def missing(*a, **k):
        raise FileNotFoundError("crucible")
    assert dr.outbound_terms("x", run=missing) == []


def test_cli_rejects_path_traversal_run_id(tmp_path, capsys):
    assert dr.main(["--runs-dir", str(tmp_path), "audit", "../x"]) == dr.EXIT_USAGE


def test_wrapper_script_help():
    p = subprocess.run([str(HERE / "dr"), "--help"], capture_output=True, text=True)
    assert p.returncode == 0 and "notebook" in p.stdout


def test_command_judge_turns_off_steering_hit_log():
    script = 'import os,sys,json; sys.stdin.read(); print(json.dumps({"verdict": "CONFIRMED", "reason": os.environ.get("AGENT_STEERING_LOG", "unset")}))'
    judge = dr.make_command_judge(f"{sys.executable} -c '{script}'", 30)
    assert judge("claim", "page") == ("CONFIRMED", "0")


def test_audit_rereads_claims_from_the_saved_report(tmp_path):
    run, rdir = completed_run(tmp_path)
    link = "[A long enough link label for the old bug](https://example.org/a)"
    (rdir / "report.md").write_text(f"Crowds read by value as well as hue, per {link}.\n")
    run["citations"] = [{"claim_span": link, "url": "https://example.org/a", "title": "x"}]
    seen = []
    dr.audit_run(run, rdir, lambda c, p: seen.append(c) or ("CONFIRMED", ""), fake_fetch({"https://example.org/a": "t"}))
    assert len(seen) == 1 and seen[0].startswith("Crowds read by value")


def test_fetch_page_reads_a_pdf_past_the_html_cap(monkeypatch):
    if not dr.shutil.which("pdftotext"):
        pytest.skip("pdftotext not installed")
    pdf = _make_pdf(["Crowd allegiance reads by value and silhouette before hue at strategic zoom distances."] * 4)
    _patch_http(monkeypatch, pdf, content_type="application/pdf")
    status, text = dr.fetch_page("https://example.org/big.pdf", max_bytes=len(pdf) // 2)
    assert "silhouette" in text


def test_fetch_page_rejects_a_pdf_over_its_cap(monkeypatch):
    monkeypatch.setattr(dr, "PDF_MAX_BYTES", 100)
    _patch_http(monkeypatch, b"%PDF-1.4\n" + b"0" * 500, content_type="application/pdf")
    with pytest.raises(dr.DrError, match="PDF larger"):
        dr.fetch_page("https://example.org/huge.pdf")


# ------------------------------------------------------------ start hardening (#286)

Q = "What is AAIF? (secret-question-text)"


def make_engine(tmp_path, runner):
    clk = Clock()
    return dr.GeminiWebEngine(CFG, runner=runner, sleep=clk.sleep, clock=clk.now, runs_dir=tmp_path), clk


class MenuEatsClick(FakeOrca):
    """The first click on the Deep research item closes the menu without selecting it."""
    eaten = 0

    def _click(self, ref):
        if self.phase == "tools_menu" and ref == "@e31" and self.eaten < self.eats:
            self.eaten += 1
            self.phase = "composer"
            return
        super()._click(ref)


class NeverSelects(FakeOrca):
    """Every click on the Deep research item is ignored, so the chip never appears."""

    ignoring = True

    def _click(self, ref):
        if self.ignoring and self.phase == "tools_menu" and ref == "@e31":
            return
        super()._click(ref)


def test_pre_submit_timeout_leaves_a_failure_bundle(tmp_path):
    fake = NeverSelects()
    shot = tmp_path / "shot-src.png"
    shot.write_bytes(b"png")
    fake.shot = shot
    runs = tmp_path / "runs"
    eng, _ = make_engine(runs, fake)
    with pytest.raises(dr.DrError, match="research-mode chip") as e:
        eng.start(Q)
    d = Path(e.value.bundles[-1])
    assert d.parent == runs and d.name.startswith("failed-")
    info = json.loads((d / "failure.json").read_text())
    assert info["step"] == "mode select" and info["url"].startswith("https://gemini.google.com")
    assert "at" in info and "research-mode chip" in info["error"]
    assert "Deep research" in (d / "snapshot.txt").read_text()
    assert (d / "screenshot.png").read_bytes() == b"png"
    assert fake.tabs_open == 0
    assert not any(Q in f.read_text() for f in d.iterdir() if f.suffix != ".png")


def test_bundle_never_holds_the_question_or_a_screenshot_after_fill(tmp_path):
    class DiesAfterFill(FakeOrca):
        def _snapshot(self):
            s = super()._snapshot()
            return s.replace("[ref=e", f"[ref=e", 1) + f'\n- textbox "Enter a prompt for Gemini" [ref=e999]: {Q}\n' \
                if self.phase == "ready" else s

        def __call__(self, args):
            if args[0] == "click" and self.phase == "ready":
                raise dr.DrError("orca click failed: boom", dr.EXIT_API)
            return super().__call__(args)
    fake = DiesAfterFill()
    fake.shot = tmp_path / "x.png"
    fake.shot.write_bytes(b"png")
    eng, _ = make_engine(tmp_path / "runs", fake)
    with pytest.raises(dr.DrError):
        eng.start(Q)
    d = Path(eng.failure_bundles[0])
    assert all(Q not in f.read_text() for f in d.iterdir())
    assert not (d / "screenshot.png").exists() and "skipped" in json.loads((d / "failure.json").read_text())["screenshot"]


def test_main_prints_the_bundle_path_in_the_error_json(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    cfg = tmp_path / "c.toml"
    cfg.write_text("step_timeout = 0.0\n")
    rc = dr.main(["--config", str(cfg), "--runs-dir", str(tmp_path), "run", Q], runner=NeverSelects(), lint=lambda q: [])
    err = capsys.readouterr().err.strip().splitlines()
    out = json.loads(err[-1])
    assert rc == dr.EXIT_API and Path(out["failure_bundle"]).is_dir() and "research-mode chip" in out["error"]
    assert Path(out["failure_bundle"]).parent == tmp_path


def test_closed_menu_is_reopened_before_the_retry_click(tmp_path):
    fake = MenuEatsClick()
    fake.eats = 1
    eng, _ = make_engine(tmp_path, fake)
    assert eng.start(Q) == "abc123def"
    assert fake.filled == Q and fake.tabs_open == 1
    tools = [c[2] for c in fake.calls if c[0] == "click"].count("@e13")
    assert tools == 2  # opened, then reopened after the menu closed; same tab, no setup retry
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 1


def test_reopened_menu_with_item_already_checked_is_not_clicked_again(tmp_path):
    class Toggled(MenuEatsClick):
        def _snapshot(self):
            s = super()._snapshot()
            return s.replace('"Deep research" [checked=false', '"Deep research" [checked=true') \
                if self.phase == "tools_menu" and self.eaten else s
    fake = Toggled()
    fake.eats = 1
    eng, clk = make_engine(tmp_path, fake)
    eng.start(Q)
    assert [c[2] for c in fake.calls if c[0] == "click"].count("@e31") == 1  # never toggled back off
    assert not any("Deep research" in p for c in getattr(fake, "dom_clicks", []) for p in c)


def test_whole_setup_is_retried_once_in_a_fresh_tab(tmp_path):
    class FirstTabIsDead(NeverSelects):
        def __call__(self, args):
            if args[:2] == ["tab", "create"] and self.tabs_open + 1 >= 1 and getattr(self, "made", 0) >= 1:
                self.ignoring = False
            if args[:2] == ["tab", "create"]:
                self.made = getattr(self, "made", 0) + 1
            return super().__call__(args)
    fake = FirstTabIsDead()
    runs = tmp_path / "runs"
    eng, _ = make_engine(runs, fake)
    assert eng.start(Q) == "abc123def"
    assert fake.tabs_open == 1 and fake.filled == Q
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 2
    assert len([c for c in fake.calls if c[0] == "fill"]) == 1
    assert len(list(runs.glob("failed-*"))) == 1  # the first attempt still left its evidence


def test_setup_gives_up_after_one_retry(tmp_path):
    fake = NeverSelects()
    eng, _ = make_engine(tmp_path, fake)
    with pytest.raises(dr.DrError):
        eng.start(Q)
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 2
    assert len(eng.failure_bundles) == 2


def test_failure_after_the_send_click_is_never_retried(tmp_path):
    class Dead(FakeOrca):
        def _click(self, ref):
            if ref != "@e179":
                super()._click(ref)

        def __call__(self, args):
            if args[0] == "eval" and "getAttribute('aria-label')" in args[args.index("--expression") + 1] \
                    and "Start research" in args[args.index("--expression") + 1]:
                return json.dumps({"ok": True, "result": {"result": True}})
            return super().__call__(args)
    fake = Dead()
    eng, _ = make_engine(tmp_path, fake)
    with pytest.raises(dr.DrError, match="research to start"):
        eng.start(Q)
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 1
    assert [c[2] for c in fake.calls if c[0] == "click"].count("@e36") == 1  # one send
    assert json.loads((Path(eng.failure_bundles[0]) / "failure.json").read_text())["step"] == "plan start"


def test_login_and_dark_tab_failures_are_not_retried(tmp_path):
    fake = FakeOrca(first_snap=(FIX / "signed_out_tools_menu.txt").read_text())
    eng, _ = make_engine(tmp_path, fake)
    with pytest.raises(dr.DrError) as e:
        eng.start(Q)
    assert e.value.code == dr.EXIT_LOGIN
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 1


# ---------------------------------------------------------------- hearth sink (synthetic fixtures)

def _audited_run(tmp_path):
    rdir = tmp_path / "20260101T000000Z-aaaa"
    rdir.mkdir()
    run = {"run_id": rdir.name, "status": "completed"}
    items = [
        {"claim_span": "Claim one holds.", "url": "https://example.org/a", "title": "A", "fetched_at": "2026-01-01T00:00:01Z",
         "http_status": 200, "verdict": "CONFIRMED", "reason": "page says so"},
        {"claim_span": "Claim one holds.", "url": "https://example.org/b", "title": "B", "fetched_at": None,
         "http_status": None, "verdict": "UNREACHABLE", "reason": "timeout"},
        {"claim_span": "Claim two.", "url": "https://example.org/a", "title": "A", "fetched_at": "2026-01-01T00:00:01Z",
         "http_status": 200, "verdict": "REFUTED", "reason": "page says otherwise"},
    ]
    (rdir / "audit.json").write_text(json.dumps({"run_id": run["run_id"], "audited_at": "2026-01-01T00:01:00Z",
                                                  "judge_cmd": "judge", "items": items, "summary": {}}))
    return run, rdir


def test_claims_group_by_sentence_and_keep_every_source():
    items = [{"claim_span": "C1", "url": "u1", "verdict": "CONFIRMED", "reason": "r1"},
             {"claim_span": "C1", "url": "u2", "verdict": "REFUTED", "reason": "r2"},
             {"claim_span": "C2", "url": "u1", "verdict": "WEAKENED", "reason": "r3"}]
    claims = dr.claims_from_audit({"items": items})
    assert [c["text"] for c in claims] == ["C1", "C2"]
    assert [s["url"] for s in claims[0]["sources"]] == ["u1", "u2"]
    assert claims[1]["sources"][0]["reason"] == "r3"


def test_claims_carry_kb_ids_and_aggregate_verdicts():
    items = [{"claim_span": "Units  hold a LINE.", "url": "u1", "verdict": "CONFIRMED"},
             {"claim_span": "units hold a line.", "url": "u2", "verdict": "UNREACHABLE"},
             {"claim_span": "C2", "url": "u1", "verdict": "CONFIRMED"},
             {"claim_span": "C2", "url": "u3", "verdict": "REFUTED"}]
    claims = dr.claims_from_audit({"run_id": "R1", "items": items})
    assert len(claims) == 2
    # kb's `claim_id` test pins the same digest: sha256("units hold a line.")[:12].
    sha = dr.hashlib.sha256(b"units hold a line.").hexdigest()[:12]
    assert claims[0]["id"] == f"R1#c{sha}"
    assert [c["verdict"] for c in claims] == ["CONFIRMED", "WEAKENED"]
    assert [s["url"] for s in claims[0]["sources"]] == ["u1", "u2"]


def test_sink_kb_writes_the_claims_sidecar_and_topic_tags(tmp_path):
    run, rdir = audited(tmp_path)
    out, _ = dr.sink_kb(run, rdir, "research", False, "unused", render_only=True, topics=["sim/horde"])
    assert parse_fm(out)["tags"] == ["sim/horde"]
    out, _ = dr.sink_kb(run, rdir, "research", False, "unused", render_only=True)
    assert "tags" not in parse_fm(out)
    sidecar = json.loads((rdir / "kb" / f"{run['run_id']}.claims.json").read_text())
    assert sidecar["run_id"] == run["run_id"]
    assert all(c["id"].startswith(run["run_id"] + "#c") and c["verdict"] for c in sidecar["claims"])


def test_sink_hearth_writes_sidecar_and_posts_claims(tmp_path):
    run, rdir = _audited_run(tmp_path)
    sent = []
    sidecar, res = dr.sink_hearth(run, rdir, "coll-1", "research",
                                  post=lambda p, b: sent.append((p, b)) or {"ok": 1},
                                  vault_root=tmp_path / "vault")
    assert sidecar == rdir / "kb" / f"{run['run_id']}.claims.json"
    on_disk = json.loads(sidecar.read_text())
    assert len(on_disk["claims"]) == 2 and on_disk["judge"] == "judge"
    path, body = sent[0]
    assert path == "/kb/research/runs" and body["collection_id"] == "coll-1"
    assert body["claims"] == on_disk["claims"]
    assert body["claims"][0]["sources"][1]["verdict"] == "UNREACHABLE"
    assert res == {"ok": 1}


def test_sidecar_goes_next_to_the_vault_note_when_it_exists(tmp_path):
    run, rdir = _audited_run(tmp_path)
    note_dir = tmp_path / "vault" / "research" / "research"
    note_dir.mkdir(parents=True)
    (note_dir / f"{run['run_id']}.md").write_text("note")
    sidecar, _ = dr.sink_hearth(run, rdir, "c", "research", post=lambda p, b: {}, vault_root=tmp_path / "vault")
    assert sidecar == note_dir / f"{run['run_id']}.claims.json"


def test_sink_hearth_refuses_unaudited_and_unfinished_runs(tmp_path):
    run, rdir = _audited_run(tmp_path)
    (rdir / "audit.json").unlink()
    with pytest.raises(dr.DrError, match="un-audited"):
        dr.sink_hearth(run, rdir, "c", "research", post=lambda p, b: {})
    with pytest.raises(dr.DrError, match="nothing to sink"):
        dr.sink_hearth(dict(run, status="failed"), rdir, "c", "research", post=lambda p, b: {})


def test_hearth_post_sends_the_env_token_and_never_prints_it(monkeypatch, capsys):
    seen = {}

    class Resp:
        def read(self):
            return b'{"landed": {}}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        return Resp()

    monkeypatch.setattr(dr.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("HEARTH_API_TOKEN", "SECRET-TOKEN")
    monkeypatch.setenv("HEARTH_API_URL", "https://hearth.invalid")
    assert dr.hearth_post("/kb/research/runs", {}) == {"landed": {}}
    assert seen["url"] == "https://hearth.invalid/api/kb/research/runs"
    assert seen["auth"] == "Bearer SECRET-TOKEN"
    out = capsys.readouterr()
    assert "SECRET-TOKEN" not in out.out + out.err


def test_hearth_http_errors_do_not_echo_the_token(monkeypatch):
    def boom(req, timeout=None, context=None):
        raise dr.urllib.error.HTTPError(req.full_url, 422, "bad", {}, __import__("io").BytesIO(b'{"error":"verdict"}'))

    monkeypatch.setattr(dr.urllib.request, "urlopen", boom)
    monkeypatch.setenv("HEARTH_API_TOKEN", "SECRET-TOKEN")
    monkeypatch.setenv("HEARTH_API_URL", "https://hearth.invalid")
    with pytest.raises(dr.DrError) as e:
        dr.hearth_post("/kb/research/runs", {})
    assert "422" in str(e.value) and "SECRET-TOKEN" not in str(e.value)


def test_cli_parses_sink_hearth():
    a = dr.build_parser().parse_args(["sink", "hearth", "r1", "--collection", "c1"])
    assert (a.sink, a.run_id, a.collection, a.project) == ("hearth", "r1", "c1", "research")


def test_audit_snapshots_the_page_text_by_sha(tmp_path):
    run = {"run_id": "r1", "citations": [{"claim_span": "C", "url": "https://example.org/a", "title": "A"}]}
    audit = dr.audit_run(run, tmp_path, lambda c, t: ("CONFIRMED", "ok"), lambda u: (200, "page body"))
    sha = audit["items"][0]["content_sha"]
    assert sha == __import__("hashlib").sha256(b"page body").hexdigest()
    assert (tmp_path / "snapshots" / f"{sha}.txt").read_text() == "page body"


def test_backfill_fetches_each_url_once_and_skips_unreachable(tmp_path):
    audit = {"items": [
        {"claim_span": "C1", "url": "https://example.org/a", "verdict": "CONFIRMED", "http_status": None},
        {"claim_span": "C2", "url": "https://example.org/a", "verdict": "WEAKENED", "http_status": None},
        {"claim_span": "C1", "url": "https://example.org/b", "verdict": "UNREACHABLE"},
    ]}
    calls = []
    dr.backfill_snapshots(audit, tmp_path, lambda u: calls.append(u) or (200, "body"))
    assert calls == ["https://example.org/a"]
    assert audit["items"][0]["content_sha"] == audit["items"][1]["content_sha"]
    assert "content_sha" not in audit["items"][2]
    again = []
    dr.backfill_snapshots(audit, tmp_path, lambda u: again.append(u) or (200, "body"))
    assert again == []


def test_sink_posts_consulted_sources_and_copies_snapshots_to_the_vault(tmp_path):
    run, rdir = _audited_run(tmp_path)
    run["consulted_sources"] = [{"url": "https://example.org/unused", "title": "U", "extra": 1}]
    note_dir = tmp_path / "vault" / "research" / "research"
    note_dir.mkdir(parents=True)
    (note_dir / f"{run['run_id']}.md").write_text("note")
    sent = []
    dr.sink_hearth(run, rdir, "c", "research", post=lambda p, b: sent.append(b) or {},
                   vault_root=tmp_path / "vault", fetch=lambda u: (200, f"text of {u}"))
    body = sent[0]
    assert body["consulted_sources"] == [{"url": "https://example.org/unused", "title": "U"}]
    shas = {s["content_sha"] for c in body["claims"] for s in c["sources"] if s["verdict"] != "UNREACHABLE"}
    assert shas and all((note_dir / "snapshots" / f"{h}.txt").is_file() for h in shas)
    unreachable = body["claims"][0]["sources"][1]
    assert unreachable["content_sha"] is None


def test_report_js_reads_both_source_lists():
    assert ".unused-sources" in dr.UNUSED_SOURCES_SELECTOR
    js = dr.REPORT_JS % ("[]", '"u"', '"x"')
    assert "consulted:items(unusedSel)" in js


# ---------------------------------------------------------------- dr image (real captures, 2026-12-13)

IMG_PROMPT = "A ring of iron nails hung in a ship's cradle (secret-image-prompt)"


def fake_jpeg(w=2720, h=1530):
    import struct
    return (b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            + b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, h, w, 3) + b"\x00" * 9 + b"\xff\xd9")


class FakeImage(FakeOrca):
    """Replays the image-tool captures. `download` writes a JPEG to the requested path."""

    FLOW = {
        ("composer", r"^Upload & tools"): "image_tools_menu",
        ("image_tools_menu", r"^Create image$"): "image_composer",
        ("image_ready", r"^Aspect ratio"): "image_aspect_menu",
        ("image_aspect_menu", r"^16:9$"): "image_aspect_set",
        ("image_ready", r"^Send message"): "image_generating",
        ("image_aspect_set", r"^Send message"): "image_generating",
        ("image_done", r"^More options$"): "image_more_menu",
        ("image_done", r"^Show more options$"): "image_response_menu",
        ("image_response_menu", r"^Show thinking steps$"): "image_thinking",
        ("image_thinking", r"^Close sidebar$"): "image_done",
    }
    SNAP = {k: k for k in ("image_tools_menu", "image_composer", "image_ready", "image_aspect_menu",
                           "image_aspect_set", "image_generating", "image_done", "image_more_menu",
                           "image_response_menu", "image_thinking")}
    SNAP["composer"] = "composer"

    def __init__(self, generating_polls=2, done="image_done", **kw):
        super().__init__(**kw)
        self.generating_polls, self.done = generating_polls, done
        self.sends, self.downloads = 0, []

    def __call__(self, args):
        cmd = args[0]
        if cmd == "fill":
            self.calls.append(list(args))
            self.filled = args[args.index("--value") + 1]
            self.phase = "image_ready"
            return json.dumps({"ok": True, "result": {}})
        if cmd == "download":
            self.calls.append(list(args))
            assert self.phase == "image_more_menu", self.phase
            ref = args[args.index("--selector") + 1]
            assert ref == "@e186"  # the image menu's Download item
            path = Path(args[args.index("--path") + 1])
            path.write_bytes(fake_jpeg())
            self.downloads.append(path)
            self.phase = "image_done"
            return json.dumps({"ok": True, "result": {"path": str(path)}})
        if cmd == "eval" and "location.href" in args[args.index("--expression") + 1]:
            self.calls.append(list(args))
            url = "https://gemini.google.com/app" + ("/abc123def" if self.sends else "")
            return json.dumps({"ok": True, "result": {"result": url}})
        return super().__call__(args)

    def _snapshot(self):
        if self.first_snap and self.phase == "composer":
            return self.first_snap
        if self.phase == "image_generating":
            if self.generating_polls <= 0:
                self.phase = self.done
            else:
                self.generating_polls -= 1
        return snap(self.SNAP[self.phase])

    def _click(self, ref):
        before = self.phase
        super()._click(ref)
        if before != self.phase and self.phase == "image_generating":
            self.sends += 1


def image_engine(tmp_path, fake, cfg=None):
    clk = Clock()
    return dr.GeminiWebEngine(cfg or CFG, runner=fake, sleep=clk.sleep, clock=clk.now, runs_dir=tmp_path / "runs"), clk


def make_image(tmp_path, fake=None, aspect="16:9", out=None, cfg=None):
    fake = fake or FakeImage()
    eng, clk = image_engine(tmp_path, fake, cfg)
    out = out or tmp_path / "art" / "nails.png"
    run = dr.execute_image(eng, IMG_PROMPT, out, cfg or CFG, tmp_path / "runs", aspect=aspect)
    return run, fake, clk


def test_image_chip_matches_renamed_deselect_create_images_label():
    s = '- button "Deselect Create images" [ref=e57]\n  - StaticText "Images"\n'
    assert dr.find_ref(s, "image_on") == "@e57"
    assert dr.find_ref('- button "Deselect Images" [ref=e9]\n', "image_on") == "@e9"


def test_image_prompt_matches_describe_your_image_box():
    s = '- textbox "Describe your image" [ref=e32]: x\n'
    assert dr.find_ref(s, "prompt") == "@e32"


def test_fill_image_prompt_without_box_raises_drerror():
    w = dr.GeminiWebEngine.__new__(dr.GeminiWebEngine)
    with pytest.raises(dr.DrError):
        w._fill_image_prompt("- button \"x\" [ref=e1]\n", "p", None)


def test_image_ready_matches_expand_image_button():
    s = ('- region "Gemini" [ref=e116]\n  - button "Expand image" [ref=e122]\n'
         '  - button "Edit image" [ref=e123]\n  - button "More options" [ref=e124]\n')
    assert dr.find_refs(s, "image_ready") == ["@e122"]
    assert dr.find_refs(s, "image_more") == ["@e124"]


def test_download_retries_once_on_stale_ref(tmp_path):
    class Stale(FakeImage):
        stale = 1

        def __call__(self, args):
            if args[0] == "download" and self.stale:
                self.stale -= 1
                return json.dumps({"ok": False, "error": {"code": "browser_stale_ref", "message": "Unknown ref: e186"}})
            return super().__call__(args)
    fake = Stale()
    eng, _ = image_engine(tmp_path, fake)
    run = dr.execute_image(eng, IMG_PROMPT, tmp_path / "s.png", CFG, tmp_path / "runs")
    assert run["status"] == "completed" and len(fake.downloads) == 1


def test_image_captures_map_to_every_image_ui_key():
    assert dr.find_ref(snap("image_tools_menu"), "create_image") == "@e36"
    assert not dr.is_checked(snap("image_tools_menu"), "create_image")
    comp = snap("image_composer")
    assert dr.find_ref(comp, "image_on") == "@e114" and dr.find_ref(comp, "prompt") == "@e28"
    assert dr.find_ref(comp, "aspect") is None  # the ratio button needs text in the box
    ready = snap("image_ready")
    assert dr.find_ref(ready, "aspect") == "@e144" and dr.aspect_label(ready) == "Aspect ratio"
    assert dr.find_ref(ready, "send") == "@e147"
    menu = snap("image_aspect_menu")
    assert [dr.find_ref(menu, "item", dr.aspect_spec(a)) for a in dr.ASPECTS] == \
        ["@e148", "@e149", "@e150", "@e151", "@e152"]
    assert dr.aspect_label(snap("image_aspect_set")) == "Aspect ratio, 16:9"
    gen = snap("image_generating")
    assert dr.find_ref(gen, "running") and not dr.find_refs(gen, "image_ready")
    done = snap("image_done")
    assert dr.find_refs(done, "image_ready") == ["@e183"] and not dr.find_ref(done, "running")
    assert dr.find_refs(done, "image_more") == ["@e185"]  # "Show more options" is the response menu, not this
    assert dr.find_refs(done, "response_more") == ["@e180"]
    assert dr.find_ref(snap("image_more_menu"), "image_download") == "@e186"
    assert dr.find_ref(snap("image_response_menu"), "thinking_steps") == "@e198"
    think = snap("image_thinking")
    assert dr.find_ref(think, "close_panel") == "@e208"
    assert re.findall(dr.UI["model_used"], think) == ["Nano Banana 3"]
    assert re.findall(dr.UI["model_status"], think) == ["Nano Banana 3"]
    assert re.search(dr.UI["image_model"], "Nano Banana 3")


def test_image_labels_live_only_in_the_ui_table():
    src = (HERE / "dr.py").read_text()
    body = src.split("def image_start")[1].split("\nMD_LINK =")[0]
    for label in ('"Create image"', "Nano Banana", '"Download"', '"More options"', '"Aspect ratio',
                  '"Show thinking steps"', '"Close sidebar"', "AI generated", "Deselect Images",
                  '"Upload files"', '"Remove '):
        assert label not in body, label


def test_image_end_to_end_saves_the_full_file_with_a_sidecar(tmp_path):
    run, fake, _ = make_image(tmp_path)
    img = tmp_path / "art" / "nails.jpg"  # Gemini sends JPEG, so the .png suffix is corrected
    assert img.read_bytes() == fake_jpeg() and not (tmp_path / "art" / "nails.png").exists()
    assert not list((tmp_path / "art").glob("*.part"))
    side = json.loads((tmp_path / "art" / "nails.jpg.json").read_text())
    assert side["prompt"] == IMG_PROMPT and side["model_label"] == "Nano Banana 3"
    assert side["model_label_source"] == "thinking steps"
    assert side["conversation_id"] == "abc123def"
    assert side["conversation_url"] == "https://gemini.google.com/app/abc123def"
    assert (side["width"], side["height"], side["format"]) == (2720, 1530, "jpeg")
    import hashlib
    assert side["sha256"] == hashlib.sha256(fake_jpeg()).hexdigest() and side["bytes"] == len(fake_jpeg())
    assert side["aspect"] == "16:9" and re.match(r"\d{4}-\d\d-\d\dT", side["created"])
    rec = json.loads((tmp_path / "runs" / run["run_id"] / "run.json").read_text())
    assert rec["status"] == "completed" and rec["kind"] == "image" and rec["model_ok"] is True
    assert rec["interaction_id"] == "abc123def" and rec["images"][0]["path"] == str(img)
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    # tools, Create image, aspect, 16:9, send, image menu, response menu, thinking steps, close panel
    assert clicks == ["@e13", "@e36", "@e144", "@e152", "@e147", "@e185", "@e180", "@e198", "@e208"]
    assert fake.filled == IMG_PROMPT and fake.sends == 1 and fake.tabs_open == 0


def test_image_without_aspect_leaves_the_ratio_alone(tmp_path):
    _, fake, _ = make_image(tmp_path, aspect=None)
    assert "@e144" not in [c[2] for c in fake.calls if c[0] == "click"]


def test_image_already_selected_tool_is_not_toggled_off(tmp_path):
    fake = FakeImage(first="image_composer")
    make_image(tmp_path, fake)
    assert "@e36" not in [c[2] for c in fake.calls if c[0] == "click"]


def test_image_never_overwrites_and_refuses_before_opening_a_tab(tmp_path):
    (tmp_path / "nails.jpg").write_bytes(b"old")
    fake = FakeImage()
    with pytest.raises(dr.DrError, match="overwrite") as e:
        make_image(tmp_path, fake, out=tmp_path / "nails.png")
    assert e.value.code == dr.EXIT_USAGE and fake.calls == []


def test_image_signed_out_exits_3_without_submitting(tmp_path):
    fake = FakeImage(first_snap=(FIX / "signed_out_tools_menu.txt").read_text())
    with pytest.raises(dr.DrError) as e:
        make_image(tmp_path, fake)
    assert e.value.code == dr.EXIT_LOGIN == 3
    assert not any(c[0] in ("fill", "download") for c in fake.calls) and fake.sends == 0
    assert fake.tabs_open == 0 and not list((tmp_path / "runs").glob("*/run.json"))


def test_image_dark_tab_exits_5(tmp_path, capsys):
    fake = FakeImage()
    fake.dark = True
    rc = dr.main(["--runs-dir", str(tmp_path / "runs"), "image", IMG_PROMPT, "--out", str(tmp_path / "x.png")],
                 runner=fake, lint=lambda q: [])
    assert rc == dr.EXIT_NOPAINT == 5 and "not painting" in capsys.readouterr().err
    assert not any(c[0] in ("snapshot", "fill") for c in fake.calls) and fake.tabs_open == 0


def test_image_setup_failure_before_typing_keeps_a_screenshot(tmp_path):
    class ToolNeverSelects(FakeImage):
        def _click(self, ref):
            if self.phase == "image_tools_menu" and ref == "@e36":
                return
            super()._click(ref)
    fake = ToolNeverSelects()
    fake.shot = tmp_path / "shot.png"
    fake.shot.write_bytes(b"png")
    with pytest.raises(dr.DrError, match="image-tool chip") as e:
        make_image(tmp_path, fake)
    d = Path(e.value.bundles[-1])
    info = json.loads((d / "failure.json").read_text())
    assert info["step"] == "image tool" and (d / "screenshot.png").is_file()
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 2  # setup retried once, fresh tab
    assert fake.tabs_open == 0 and fake.filled is None


def test_image_failure_after_typing_has_no_screenshot_and_no_prompt(tmp_path):
    class AspectMenuNeverOpens(FakeImage):
        def _click(self, ref):
            if ref == "@e144":
                return
            super()._click(ref)
    fake = AspectMenuNeverOpens()
    fake.shot = tmp_path / "shot.png"
    fake.shot.write_bytes(b"png")
    with pytest.raises(dr.DrError, match="aspect ratio menu") as e:
        make_image(tmp_path, fake)
    for b in e.value.bundles:
        d = Path(b)
        info = json.loads((d / "failure.json").read_text())
        assert info["step"] == "aspect" and "skipped" in info["screenshot"]
        assert not (d / "screenshot.png").exists()
        assert all(IMG_PROMPT not in f.read_text() for f in d.iterdir())
    assert fake.sends == 0 and fake.tabs_open == 0


def test_image_reply_without_an_image_exits_7_and_is_not_resent(tmp_path):
    class Refuses(FakeImage):
        def _snapshot(self):
            s = super()._snapshot()
            if self.phase == "image_done":
                return s.replace('button ", AI generated" [ref=e183]', 'StaticText "I can\'t make that image."')
            return s
    fake = Refuses()
    with pytest.raises(dr.DrError, match="without an image") as e:
        make_image(tmp_path, fake)
    assert e.value.code == dr.EXIT_NOIMAGE == 7 and "can't make that image" in str(e.value)
    assert fake.sends == 1 and not fake.downloads and fake.tabs_open == 0
    rec = json.loads(next((tmp_path / "runs").glob("2*/run.json")).read_text())
    assert rec["status"] == "failed" and rec["interaction_id"] == "abc123def" and Path(rec["failure_bundle"]).is_dir()


def test_image_generation_timeout_is_an_api_error_with_a_bundle(tmp_path):
    fake = FakeImage(generating_polls=10_000)
    with pytest.raises(dr.DrError, match="timed out waiting for the image") as e:
        make_image(tmp_path, fake, cfg=dict(CFG, image_timeout=60.0))
    assert e.value.code == dr.EXIT_API and e.value.bundles and fake.sends == 1


def test_image_model_label_falls_back_to_the_status_line(tmp_path):
    class NoPanel(FakeImage):
        def _snapshot(self):
            s = super()._snapshot()
            if self.phase == "image_generating":
                s += '\n  - StaticText "Creating your image with Nano Banana 3"\n'
            return s.replace('menuitem "Show thinking steps"', 'menuitem "Listen again"')
    run, _, _ = make_image(tmp_path, NoPanel())
    side = json.loads(Path(run["images"][0]["sidecar"]).read_text())
    assert side["model_label"] == "Nano Banana 3" and side["model_label_source"] == "status line"


def test_cli_image_exit_code_reports_a_different_model(tmp_path, capsys):
    class OtherModel(FakeImage):
        def _snapshot(self):
            return super()._snapshot().replace("Used Nano Banana 3", "Used Nano Banana 2")
    rc = dr.main(["--runs-dir", str(tmp_path / "runs"), "image", IMG_PROMPT, "--out", str(tmp_path / "a.png")],
                 runner=OtherModel(), lint=lambda q: [])
    out = json.loads(capsys.readouterr().out)
    assert rc == dr.EXIT_FAIL and out["model_label"] == "Nano Banana 2" and out["model_ok"] is False
    assert (tmp_path / "a.jpg").is_file()  # the image is still kept


def test_cli_image_happy_path_and_usage_errors(tmp_path, capsys):
    rc = dr.main(["--runs-dir", str(tmp_path / "runs"), "image", IMG_PROMPT, "--out", str(tmp_path / "a.png"),
                  "--aspect", "16:9"], runner=FakeImage(), lint=lambda q: [])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["status"] == "completed" and out["model_label"] == "Nano Banana 3"
    assert out["images"][0]["width"] == 2720
    assert dr.main(["image", "--out", str(tmp_path / "b.png")], runner=FakeImage(), lint=lambda q: []) == dr.EXIT_USAGE
    assert dr.main(["image", "x", "--out", str(tmp_path / "b.png"), "--n", "0"], runner=FakeImage(),
                   lint=lambda q: []) == dr.EXIT_USAGE
    with pytest.raises(SystemExit):
        dr.main(["image", "x", "--out", "b.png", "--aspect", "2:1"])
    assert dr.main(["--runs-dir", str(tmp_path / "runs"), "image", "x", "--out", str(tmp_path / "c.png")],
                   runner=FakeImage(), lint=lambda q: ["SECRET"]) == dr.EXIT_FAIL


def test_two_images_go_in_one_conversation_and_take_the_newest(tmp_path):
    class Two(FakeImage):
        refilled = False

        def __call__(self, args):
            if args[0] == "fill" and self.sends:  # second prompt, typed on the finished page
                self.calls.append(list(args))
                self.refilled = True
                return json.dumps({"ok": True, "result": {}})
            if args[0] == "click" and args[2] == "@e901":
                self.calls.append(list(args))
                self.phase = "image_more_menu"
                return json.dumps({"ok": True, "result": {}})
            return super().__call__(args)

        def _snapshot(self):
            s = super()._snapshot()
            if self.phase == "image_done" and self.refilled:
                s += '\n- button "Send message" [ref=e147]\n'
            if self.sends >= 2 and self.phase != "image_generating":
                s = s.replace('button ", AI generated" [ref=e183]',
                              'button ", AI generated" [ref=e183]\n- button ", AI generated" [ref=e900]')
                s = s.replace('button "More options" [expanded=false, ref=e185]',
                              'button "More options" [expanded=false, ref=e185]\n'
                              '- button "More options" [expanded=false, ref=e901]')
            return s

        def _click(self, ref):
            if self.phase == "image_done" and self.refilled and ref == "@e147":
                self.phase, self.sends, self.refilled, self.generating_polls = "image_generating", self.sends + 1, False, 1
                return
            super()._click(ref)
    fake = Two()
    eng, _ = image_engine(tmp_path, fake)
    run = dr.execute_image(eng, IMG_PROMPT, tmp_path / "n.png", CFG, tmp_path / "runs", n=2)
    assert run["status"] == "completed" and fake.sends == 2 and len(fake.downloads) == 2
    assert [Path(i["path"]).name for i in run["images"]] == ["n-1.jpg", "n-2.jpg"]
    assert json.loads((tmp_path / "n-2.jpg.json").read_text())["index"] == 2
    more = [c[2] for c in fake.calls if c[0] == "click" and c[2] in ("@e185", "@e901")]
    assert more == ["@e185", "@e901"]  # the second download comes from the newest image's menu
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 1 and fake.tabs_open == 0


def test_image_info_reads_each_format_and_rejects_others():
    import struct
    import zlib
    png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 640, 360, 8, 2, 0, 0, 0)
    png += struct.pack(">I", zlib.crc32(png[12:29]))
    assert dr.image_info(png) == ("png", 640, 360)
    assert dr.image_info(fake_jpeg(1024, 1024)) == ("jpeg", 1024, 1024)
    assert dr.image_info(b"GIF89a" + struct.pack("<HH", 30, 20)) == ("gif", 30, 20)
    vp8x = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + (1919).to_bytes(3, "little") + (1079).to_bytes(3, "little")
    assert dr.image_info(vp8x) == ("webp", 1920, 1080)
    with pytest.raises(dr.DrError, match="not a PNG"):
        dr.image_info(b"<html>sign in</html>")
    assert dr.final_image_path(Path("a.png"), "jpeg") == Path("a.jpg")
    assert dr.final_image_path(Path("a.jpeg"), "jpeg") == Path("a.jpeg")
    assert dr.final_image_path(Path("a.png"), "png") == Path("a.png")


class FakeRefImage(FakeImage):
    """Extends FakeImage with the tools-menu Upload files item, progressbars, and attached chips."""

    FLOW = {
        **FakeImage.FLOW,
        ("image_composer", r"^Upload & tools"): "image_tools_menu",
    }

    def __init__(self, upload_polls=1, drop_chips=(), stuck_upload=False, **kw):
        super().__init__(**kw)
        self.upload_polls, self.drop_chips, self.stuck_upload = upload_polls, set(drop_chips), stuck_upload
        self.uploads, self.attached_names = [], []

    def __call__(self, args):
        if args[0] == "upload":
            self.calls.append(list(args))
            assert self.phase == "image_tools_menu", self.phase
            ref = args[args.index("--element") + 1]
            assert ref == "@e32"  # Upload files menuitem in image_tools_menu.txt
            files = args[args.index("--files") + 1].split(",")
            self.uploads.append(files)
            self.attached_names = [Path(f).name for f in files]
            self.phase = "image_composer"
            return json.dumps({"ok": True, "result": {"uploaded": len(files)}})
        return super().__call__(args)

    def _snapshot(self):
        s = super()._snapshot()
        if self.phase == "image_composer" and self.attached_names:
            in_flight = self.stuck_upload or self.upload_polls > 0
            if self.upload_polls > 0:
                self.upload_polls -= 1
            chips = ['  - list "Attached files"']
            for i, name in enumerate(self.attached_names):
                if name in self.drop_chips:
                    continue
                chips.append(f'    - listitem [level=1]')
                chips.append(f'      - button "{name}" [ref=e80{i}]')
                chips.append(f'      - button "Remove {name}" [ref=e81{i}]')
                if in_flight:
                    chips.append(f'      - progressbar "Uploading {name}": 0')
            s += "\n" + "\n".join(chips) + "\n"
        return s


def test_image_ref_cli_wiring_and_validation(tmp_path, capsys):
    import hashlib
    r1 = tmp_path / "ref_a.png"
    r2 = tmp_path / "ref_b.png"
    r1.write_bytes(fake_jpeg(64, 64))
    r2.write_bytes(fake_jpeg(32, 32))
    parsed = dr.build_parser().parse_args(["image", "study", "--out", "o.png", "--ref", str(r1), "--ref", str(r2)])
    assert parsed.ref == [str(r1), str(r2)]

    fake = FakeRefImage(upload_polls=1)
    rc = dr.main(["--runs-dir", str(tmp_path / "runs"), "image", IMG_PROMPT,
                  "--ref", str(r1), "--ref", str(r2), "--out", str(tmp_path / "out.png"), "--aspect", "16:9"],
                 runner=fake, lint=lambda q: [])
    out = json.loads(capsys.readouterr().out)
    want_refs = [
        {"path": str(r1.resolve()), "sha256": hashlib.sha256(r1.read_bytes()).hexdigest()},
        {"path": str(r2.resolve()), "sha256": hashlib.sha256(r2.read_bytes()).hexdigest()},
    ]
    assert rc == 0 and out["status"] == "completed" and out["model_ok"] is True
    assert out["refs"] == want_refs
    assert fake.uploads == [[str(r1.resolve()), str(r2.resolve())]]
    rec = json.loads((tmp_path / "runs" / out["run_id"] / "run.json").read_text())
    assert rec["refs"] == want_refs
    side = json.loads(Path(out["images"][0]["sidecar"]).read_text())
    assert side["refs"] == want_refs

    # Validation fails with EXIT_USAGE before opening any browser tab.
    too_many = FakeRefImage()
    args_15 = ["image", "x", "--out", str(tmp_path / "many.png")]
    for _ in range(15):
        args_15 += ["--ref", str(r1)]
    assert dr.main(args_15, runner=too_many, lint=lambda q: []) == dr.EXIT_USAGE
    assert too_many.calls == []

    missing = FakeRefImage()
    assert dr.main(["image", "x", "--out", str(tmp_path / "m.png"), "--ref", str(tmp_path / "nope.png")],
                   runner=missing, lint=lambda q: []) == dr.EXIT_USAGE
    assert missing.calls == []


def test_image_ref_fails_clearly_when_chip_missing_or_uploading_stalls(tmp_path):
    r1 = tmp_path / "a.png"
    r2 = tmp_path / "b.png"
    r1.write_bytes(fake_jpeg(16, 16))
    r2.write_bytes(fake_jpeg(16, 16))

    eng, _ = image_engine(tmp_path, FakeRefImage(upload_polls=0, drop_chips={"b.png"}))
    with pytest.raises(dr.DrError, match=r"missing thumbnail chip for: b\.png") as e:
        dr.execute_image(eng, IMG_PROMPT, tmp_path / "drop.png", CFG, tmp_path / "runs", refs=[r1, r2])
    assert e.value.code == dr.EXIT_API

    eng2, _ = image_engine(tmp_path, FakeRefImage(stuck_upload=True))
    with pytest.raises(dr.DrError, match=r"still uploading: Uploading a\.png") as e2:
        dr.execute_image(eng2, IMG_PROMPT, tmp_path / "stuck.png", CFG, tmp_path / "runs", refs=[r1])
    assert e2.value.code == dr.EXIT_API


def test_image_ref_with_n_keeps_refs_in_one_conversation(tmp_path):
    class TwoRef(FakeRefImage):
        refilled = False

        def __call__(self, args):
            if args[0] == "fill" and self.sends:
                self.calls.append(list(args))
                self.refilled = True
                return json.dumps({"ok": True, "result": {}})
            if args[0] == "click" and args[2] == "@e901":
                self.calls.append(list(args))
                self.phase = "image_more_menu"
                return json.dumps({"ok": True, "result": {}})
            return super().__call__(args)

        def _snapshot(self):
            s = super()._snapshot()
            if self.phase == "image_done" and self.refilled:
                s += '\n- button "Send message" [ref=e147]\n'
            if self.sends >= 2 and self.phase != "image_generating":
                s = s.replace('button ", AI generated" [ref=e183]',
                              'button ", AI generated" [ref=e183]\n- button ", AI generated" [ref=e900]')
                s = s.replace('button "More options" [expanded=false, ref=e185]',
                              'button "More options" [expanded=false, ref=e185]\n'
                              '- button "More options" [expanded=false, ref=e901]')
            return s

        def _click(self, ref):
            if self.phase == "image_done" and self.refilled and ref == "@e147":
                self.phase, self.sends, self.refilled, self.generating_polls = "image_generating", self.sends + 1, False, 1
                return
            super()._click(ref)

    ref = tmp_path / "sheet.png"
    ref.write_bytes(fake_jpeg(32, 32))
    fake = TwoRef(upload_polls=0)
    eng, _ = image_engine(tmp_path, fake)
    run = dr.execute_image(eng, IMG_PROMPT, tmp_path / "multi.png", CFG, tmp_path / "runs", n=2, refs=[ref])
    assert run["status"] == "completed" and fake.sends == 2 and len(fake.uploads) == 1
    assert len([c for c in fake.calls if c[:2] == ["tab", "create"]]) == 1 and fake.tabs_open == 0
    assert json.loads((tmp_path / "multi-2.jpg.json").read_text())["refs"] == run["refs"]


# ------------------------------------------------------------ 2026-12-19 agent layout

def test_layout_detection_names_each_known_layout():
    assert dr.detect_layout(snap("agent_home_failed")) == "agent-2026-12"
    assert dr.detect_layout(snap("agent_composer_dr")) == "agent-2026-12"
    assert dr.detect_layout(snap("composer")) == "classic-2026-11"
    assert dr.detect_layout(snap("composer_sticky")) == "classic-2026-11"
    assert dr.detect_layout(snap("signed_out_tools_menu")) == "signed-out"
    assert dr.detect_layout("page: PAGE\n") == "blank"
    assert dr.detect_layout('- generic\n  - button "Something new" [ref=e1]\n') == "unknown"


def test_landmarks_list_named_controls():
    marks = dr.landmarks(snap("agent_home_failed"))
    assert "textbox: Ask Gemini" in marks and "tab: Task" in marks
    assert "button: Open input menu to select tools and upload types" in marks


def test_saved_failure_snapshot_now_has_a_prompt_box():
    """The 2026-12-19 failure bundles held this page: the box was there under a new name."""
    s = snap("agent_home_failed")
    assert dr.find_ref(s, "prompt") == "@e32"
    assert dr.find_ref(s, "tools") == "@e31"
    assert dr.find_ref(s, "mode_picker") == "@e29"
    assert not dr.find_ref(s, "signed_out")


def test_agent_layout_maps_ui_keys():
    assert dr.find_ref(snap("agent_tools_menu"), "more_tools") == "@e42"
    assert not dr.find_ref(snap("agent_tools_menu"), "deep_research")
    assert dr.find_ref(snap("agent_tools_menu_more"), "deep_research") == "@e53"
    assert dr.find_ref(snap("agent_tools_menu"), "create_image") == "@e38"
    comp = snap("agent_composer_dr")
    assert dr.find_ref(comp, "deep_research_on") == "@e59"
    assert dr.find_ref(comp, "prompt") == "@e32"
    assert dr.prompt_text(comp) == ""
    assert dr.find_ref(snap("agent_model_menu"), "mode_auto") == "@e61"


def test_agent_layout_run_selects_auto_then_deep_research(tmp_path):
    fake = FakeOrca(first="agent_home")
    run, fake, _ = run_it(tmp_path, runner=fake)
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert clicks[:5] == ["@e29", "@e61", "@e31", "@e42", "@e53"]  # picker, Auto, tools, More tools, Deep research
    assert fake.filled == "What is AAIF?"
    assert run["status"] == "completed"


def test_agent_layout_with_auto_leaves_the_picker_alone(tmp_path):
    _, fake, _ = run_it(tmp_path, runner=FakeOrca(first="agent_home_auto"))
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert "@e29" not in clicks and clicks[:3] == ["@e31", "@e42", "@e53"]


def test_prompt_box_timeout_records_the_layout(tmp_path):
    class Unknown(FakeOrca):
        def _snapshot(self):
            return '- generic\n  - heading "Meet the all-new Gemini" [level=1, ref=e1]\n  - button "Begin" [ref=e2]\n'
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=Unknown(), sleep=clk.sleep, clock=clk.now, runs_dir=tmp_path)
    with pytest.raises(dr.DrError, match=r"prompt box \(page layout: unknown\)"):
        eng.start("q")
    info = json.loads(next(tmp_path.glob("failed-*/failure.json")).read_text())
    assert info["layout"] == "unknown"
    assert info["landmarks"] == ["heading: Meet the all-new Gemini", "button: Begin"]


def test_agent_layout_finished_report_is_detected():
    """2026-12-19: the report toolbar reads Copy / Docs / Create; there is no Share & Export button."""
    done = snap("agent_done")
    assert dr.find_ref(done, "report_done") == "@e103"
    assert not dr.find_ref(done, "running")
    assert dr.COMPLETED_TEXT.search(done)
    assert dr.detect_layout(done) == "agent-2026-12"


def test_agent_layout_poll_reads_the_report_with_the_agent_extractor():
    class Done(FakeOrca):
        def _snapshot(self):
            return snap("agent_done")
    fake = Done(first="running")
    fake.report = (FIX / "agent_report_dom_result.json").read_text()
    evals = []
    orig = fake.__call__

    def call(args):
        if args[0] == "eval" and "side-panel-deep-research-content" in args[args.index("--expression") + 1]:
            evals.append("agent")
            return json.dumps({"ok": True, "result": {"result": fake.report}})
        return orig(args)
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=call, sleep=clk.sleep, clock=clk.now)
    eng.browser.page = PAGE
    raw = eng.poll("abc123def")
    assert evals == ["agent"] and raw["state"] == "completed"
    text, _, cites = eng.parse(raw)
    assert text.startswith("# Keeping Enemy Attack Telegraphs Readable")
    assert len(cites) >= 20 and all(c["url"].startswith("https://") for c in cites)
    assert len(raw["consulted"]) == 30


def test_agent_report_js_uses_stable_test_ids():
    js = dr.AGENT_REPORT_JS % (json.dumps(dr.AGENT_REPORT_SELECTOR), json.dumps(dr.AGENT_SOURCE_CARD_SELECTOR))
    assert "side-panel-deep-research-content" in js and "source-card-" in js
    assert "thought-accordion" in js and "deep-research-report-title" in js


def test_agent_layout_collapsed_report_card_is_found():
    """A fresh load of a finished conversation shows the report as an "Open <title> in Canvas" button."""
    collapsed = snap("agent_done_collapsed")
    assert dr.report_card_ref(collapsed) == "@e49"
    assert not dr.find_ref(collapsed, "report_done")
    assert dr.report_card_ref(snap("done_collapsed"))  # the older clickable status still works


def test_canvas_chip_is_found_in_the_failure_bundle_dom():
    """failed-20261220T034116Z: a stray Canvas toggle renamed the box, so the prompt step timed out."""
    s = snap("agent_canvas_on")
    assert dr.find_ref(s, "canvas_on") == "@e30"
    assert dr.find_ref(s, "prompt") == "@e31"
    assert dr.detect_layout(s) == "agent-2026-12"
    assert not dr.find_ref(snap("agent_home_auto"), "canvas_on")


def test_menu_without_deep_research_is_the_collapsed_agent_menu():
    """failed-20261220T033219Z: Deep research is not top-level; Canvas sits right above More tools."""
    s = snap("agent_menu_no_deep_research")
    assert not dr.find_ref(s, "deep_research") and dr.find_ref(s, "more_tools") == "@e42"
    assert re.search(r"menuitemcheckbox \"Canvas\" \[checked=false", s)


def test_start_turns_off_canvas_left_on_by_an_earlier_run(tmp_path):
    fake = FakeOrca(first="agent_canvas_on")
    run, fake, _ = run_it(tmp_path, runner=fake)
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert clicks[0] == "@e30" and run["status"] == "completed" and fake.filled == "What is AAIF?"


def test_stray_canvas_toggle_in_the_tools_menu_is_undone_and_the_menu_reopened(tmp_path):
    class Stray(FakeOrca):
        struck = False

        def _click(self, ref):
            before = self.phase
            super()._click(ref)
            if before == "agent_tools_menu" and self.phase == "agent_tools_menu_more" and not self.struck:
                self.struck, self.phase = True, "agent_canvas_on"  # the click landed on Canvas instead
    fake = Stray(first="agent_home_auto")
    run, fake, _ = run_it(tmp_path, runner=fake)
    clicks = [c[2] for c in fake.calls if c[0] == "click"]
    assert "@e30" in clicks and run["status"] == "completed" and fake.filled == "What is AAIF?"


def test_dom_label_click_matches_menu_items_that_start_with_an_icon_ligature():
    """Real menu items read "more_horiz\\nMore tools\\nkeyboard_arrow_right" in innerText."""
    seen = []
    b = dr.OrcaBrowser(lambda a, **k: seen.append(a) or json.dumps({"ok": True, "result": {"result": True}}), page=PAGE)
    b.click_by_name([r"^More tools"])
    js = seen[0][seen[0].index("--expression") + 1]
    assert "split('\\n')" in js


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_dom_label_click_runs_against_a_ligature_item(tmp_path):
    seen = []
    b = dr.OrcaBrowser(lambda a, **k: seen.append(a) or json.dumps({"ok": True, "result": {"result": True}}), page=PAGE)
    b.click_by_name([r"^More tools"])
    js = seen[0][seen[0].index("--expression") + 1]
    harness = ("var clicked=null;var item={disabled:false,innerText:'more_horiz\\nMore tools\\nkeyboard_arrow_right',"
               "getAttribute:function(){return null;},click:function(){clicked='more';}};"
               "var document={querySelectorAll:function(){return [item];}};"
               "var r=" + js + ";console.log(r+':'+clicked);")
    f = tmp_path / "h.js"
    f.write_text(harness)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True).stdout.strip()
    assert out == "true:more"


def test_stub_report_detection():
    assert dr.is_stub_report("progress_activityStarting research...")
    assert dr.is_stub_report("Starting research...") and dr.is_stub_report("") and dr.is_stub_report(None)
    assert not dr.is_stub_report(SMALL_REPORT)
    assert not dr.is_stub_report("# Title\n\nA finding. [a](https://example.org/a)")


def _done_engine(reports):
    """Engine on the finished-conversation snapshot whose report panel yields `reports` in turn."""
    class Done(FakeOrca):
        def _snapshot(self):
            return snap("agent_done")
    fake = Done(first="running")
    orig = fake.__call__
    queue = list(reports)

    def call(args):
        if args[0] == "eval" and "side-panel-deep-research-content" in args[args.index("--expression") + 1]:
            md = queue.pop(0) if len(queue) > 1 else queue[0]
            return json.dumps({"ok": True, "result": {"result": json.dumps({"markdown": md})}})
        return orig(args)
    clk = Clock()
    eng = dr.GeminiWebEngine(CFG, runner=call, sleep=clk.sleep, clock=clk.now)
    eng.browser.page = PAGE
    return eng


def test_docs_button_before_the_report_exists_is_not_completion():
    """2026-12-19: the Docs toolbar showed with the panel still on 'Starting research...'."""
    eng = _done_engine(["progress_activityStarting research..."])
    assert eng.poll("abc123def")["state"] == "in_progress"
    eng = _done_engine(["progress_activityStarting research...", SMALL_REPORT])
    assert eng.poll("abc123def")["state"] == "in_progress"
    assert eng.poll("abc123def")["state"] == "completed"


def test_a_stub_report_is_recorded_as_failed_never_completed(tmp_path):
    class Stub(dr.GeminiWebEngine):
        def start(self, q):
            return "abc123def"

        def poll(self, ident):
            return {"state": "completed", "markdown": "progress_activityStarting research...", "consulted": []}
    clk = Clock()
    eng = Stub(CFG, runner=FakeOrca(), sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "q", CFG, tmp_path, sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5)
    assert run["status"] == "failed" and "stub" in run["error"]
    assert not (tmp_path / run["run_id"] / "report.md").exists()


PLAN_STAGE = (FIX / "plan_stage_report.md").read_text()  # run 20261220T195649Z-068b, nav titles removed


def test_plan_and_link_list_is_not_a_finished_report():
    """#358: the capture is many lines, so the one-line stub test passed it."""
    assert dr.is_stub_report(PLAN_STAGE)
    panel_only = PLAN_STAGE.split("# Conversation with Gemini\n", 1)[1]  # no page chrome left
    assert "assembling" in dr.unfinished_reason(panel_only)
    no_caption = re.sub(r"[^\n]*putting the final report together[^\n]*", "", panel_only)
    assert "source list" in dr.unfinished_reason(no_caption)
    finished = json.loads((FIX / "agent_report_dom_result.json").read_text())["markdown"]
    assert dr.unfinished_reason(finished) is None


def test_whole_page_capture_with_side_nav_is_rejected():
    assert "chrome" in dr.unfinished_reason("Gemini side_navGeminispark_outline\n\nbody [a](https://example.org/a)")
    assert "main" not in dr.REPORT_SELECTORS


def test_toolbar_with_plan_text_keeps_polling_and_keeps_the_partial():
    eng = _done_engine([PLAN_STAGE.split("# Conversation with Gemini\n", 1)[1]])
    raw = eng.poll("abc123def")
    assert raw["state"] == "in_progress" and "Research question" in raw["partial"]
    assert _done_engine([PLAN_STAGE]).poll("abc123def")["partial"] == ""  # chrome text is dropped


def test_run_stuck_on_the_plan_ends_timeout_with_partial_text(tmp_path):
    class Stuck(dr.GeminiWebEngine):
        def start(self, q):
            return "abc123def"

        def poll(self, ident):
            return {"state": "in_progress", "partial": "# Title\n\nthe plan"}
    clk = Clock()
    eng = Stuck(CFG, runner=FakeOrca(), sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "q", CFG, tmp_path, sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5)
    assert run["status"] == "timeout" and run["report_md"] == "" and run["partial_md"] == "# Title\n\nthe plan"
    assert not (tmp_path / run["run_id"] / "report.md").exists()


def test_a_completed_state_with_the_plan_text_is_never_completed(tmp_path):
    class Early(dr.GeminiWebEngine):
        def start(self, q):
            return "abc123def"

        def poll(self, ident):
            return {"state": "completed", "markdown": PLAN_STAGE, "consulted": []}
    clk = Clock()
    eng = Early(CFG, runner=FakeOrca(), sleep=clk.sleep, clock=clk.now)
    run = dr.execute_run(eng, "q", CFG, tmp_path, sleep=clk.sleep, clock=clk.now, rng=lambda: 0.5)
    assert run["status"] != "completed"


# ---------------------------------------------------------------- claim topics

TAGS = ["sim/horde", "audio", "ux"]


def test_parse_judge_output_with_topics():
    out = '{"verdict": "CONFIRMED", "reason": "ok", "topic": "audio"}'
    assert dr.parse_judge_output(out, TAGS) == ("CONFIRMED", "ok", "audio")
    assert dr.parse_judge_output(out.replace("audio", "render/fog"), TAGS)[2] is None
    assert dr.parse_judge_output(out.replace("audio", "none"), TAGS)[2] is None
    assert dr.parse_judge_output(out) == ("CONFIRMED", "ok")  # no taxonomy: the old 2-tuple


def test_judge_prompt_names_the_topics(tmp_path):
    seen = tmp_path / "prompt.txt"
    judge_sh = tmp_path / "judge.sh"
    judge_sh.write_text(f'#!/bin/sh\ncat > {seen}\necho \'{{"verdict": "WEAKENED", "reason": "r", "topic": "ux"}}\'\n')
    judge_sh.chmod(0o755)
    judge = dr.make_command_judge(str(judge_sh), 10, TAGS)
    assert judge("Markers need 3:1 contrast.", "page") == ("WEAKENED", "r", "ux")
    assert "TOPICS: sim/horde, audio, ux" in seen.read_text()


def test_parse_classify_output():
    env = json.dumps({"type": "result", "result": 'Here:\n{"topics": {"1": "audio", "2": "none", "3": "bogus"}}'})
    assert dr.parse_classify_output(env, 3, TAGS) == ["audio", None, None]
    with pytest.raises(dr.DrError):
        dr.parse_classify_output("no json", 1, TAGS)


def test_audit_takes_claim_topics_from_the_judge_and_classifies_the_rest(tmp_path):
    run, rdir = completed_run(tmp_path)
    fetch = fake_fetch({"https://example.org/a": "page a", "https://example.org/b": dr.DrError("HTTP 404")})
    asked = []

    def judge(claim, page):
        return "CONFIRMED", "ok", "sim/horde"

    def classify(texts):
        asked.extend(texts)
        return ["audio"] * len(texts)
    audit = dr.audit_run(run, rdir, judge, fetch, classify=classify, taxonomy_version=1)
    topics = audit["claim_topics"]
    assert set(topics.values()) == {"sim/horde"}  # every claim had a judged pair
    assert asked == []
    assert audit["taxonomy_version"] == 1
    # A claim whose only page was unreachable has no judge vote: the classifier picks its topic.
    fetch = fake_fetch({"https://example.org/a": dr.DrError("HTTP 500"), "https://example.org/b": dr.DrError("HTTP 404")})
    audit = dr.audit_run(run, rdir, judge, fetch, classify=classify, taxonomy_version=1)
    assert set(audit["claim_topics"].values()) == {"audio"} and len(asked) == len(audit["claim_topics"])


def test_majority_vote_breaks_ties_by_first_seen():
    assert dr.majority(["ux", "audio", "audio", None]) == "audio"
    assert dr.majority(["ux", "audio"]) == "ux"
    assert dr.majority([None]) is None


def test_classify_run_changes_no_verdicts_and_refreshes_sidecars(tmp_path):
    run, rdir = _audited_run(tmp_path)
    vault = tmp_path / "vault"
    (vault / "arpg" / "research").mkdir(parents=True)
    side = vault / "arpg" / "research" / f"{run['run_id']}.claims.json"
    side.write_text("{}")
    (rdir / "kb").mkdir()
    (rdir / "kb" / f"{run['run_id']}.claims.json").write_text("{}")
    before = json.loads((rdir / "audit.json").read_text())
    res = dr.classify_run(run, rdir, lambda texts: ["ux", "audio"][:len(texts)], 1, project="arpg",
                          vault_root=vault)
    after = json.loads((rdir / "audit.json").read_text())
    assert after["items"] == before["items"] and after["summary"] == before["summary"]
    assert res["topics"] == {"ux": 1, "audio": 1} and len(res["sidecars"]) == 2
    claims = json.loads(side.read_text())["claims"]
    assert [c["topic"] for c in claims] == ["ux", "audio"]
    assert [c["verdict"] for c in claims] == ["CONFIRMED", "REFUTED"]


def test_claims_carry_a_run_independent_content_id():
    a = dr.claims_from_audit({"run_id": "R1", "items": [{"claim_span": "Same  sentence.", "url": "u", "verdict": "CONFIRMED"}]})
    b = dr.claims_from_audit({"run_id": "R2", "items": [{"claim_span": "same sentence.", "url": "v", "verdict": "REFUTED"}]})
    assert a[0]["content_id"] == b[0]["content_id"] and a[0]["id"] != b[0]["id"]
    assert a[0]["id"] == "R1#" + a[0]["content_id"]


def test_kb_sink_tags_are_the_union_of_claim_topics_and_the_claims_file_lands_in_the_vault(tmp_path):
    run, rdir = audited(tmp_path)
    ap = rdir / "audit.json"
    audit = json.loads(ap.read_text())
    audit["claim_topics"] = {cid: t for cid, t in zip(
        {dr.claim_id(run["run_id"], it["claim_span"]) for it in audit["items"]}, ["audio", None, "ux"])}
    ap.write_text(json.dumps(audit))
    kb, _ = fake_kb(tmp_path)
    out, _ = dr.sink_kb(run, rdir, "arpg", False, kb, topics=["sim/horde"])
    tags = parse_fm(out)["tags"]
    assert tags[0] == "sim/horde" and set(tags) == {"sim/horde"} | {t for t in audit["claim_topics"].values() if t}
    durable = tmp_path / "vault" / "arpg" / "research" / f"{run['run_id']}.claims.json"
    assert json.loads(durable.read_text())["run_id"] == run["run_id"]
    # Render-only never touches the vault.
    durable.unlink()
    dr.sink_kb(run, rdir, "arpg", False, kb, render_only=True)
    assert not durable.exists()


def test_sink_claims_only_writes_the_vault_copy(tmp_path):
    run, rdir = audited(tmp_path)
    out = dr.sink_claims(run, rdir, "arpg")
    assert out == tmp_path / "vault" / "arpg" / "research" / f"{run['run_id']}.claims.json"
    assert len(json.loads(out.read_text())["claims"]) == 2
    rdir2 = tmp_path / "unaudited"
    rdir2.mkdir()
    with pytest.raises(dr.DrError, match="un-audited"):
        dr.sink_claims(run, rdir2, "arpg")

def test_normalise_text_splits_on_rust_white_space_only():
    # [input, Rust `split_whitespace().join(" ").to_lowercase()`] pairs, produced by the Rust side.
    cases = json.loads((HERE / "fixtures" / "claim_norm_cases.json").read_text())
    assert ["a\x1cb", "a\x1cb"] in cases
    bad = [(c, dr.normalise_text(c), want) for c, want in cases if dr.normalise_text(c) != want]
    assert bad == []
