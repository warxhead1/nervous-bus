"""Digest release collapse, Hearth delivery, daily cadence files and the shipped source caps."""

import configparser
import subprocess
from datetime import timedelta
from pathlib import Path

from fr import cli
from fr.digest import build_digest, deliver_to_hearth
from fr.parsers import Item
from fr.scoring import refresh_scores
from fr.sources import load_sources
from fr.store import Store
from helpers import NOW, src

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"


def triaged(store, source, url, title, action="trial", domain="harness", at=None):
    at = at or NOW - timedelta(hours=48)
    store.record_sighting(source, Item(url=url, title=title, published_at=at), at)
    store.update_event(url, status="triaged", lane="digest",
                       triage={"claim": f"{title} happened.", "why_it_matters": "It touches the harness.",
                               "domain": domain, "kind": "tool", "durability": "decaying", "action": action,
                               "confidence": 0.9})


def test_release_notes_from_one_vendor_collapse_into_one_digest_item_listing_versions():
    store = Store(":memory:")
    cc = src("claude-code-releases", "github-releases", "https://cc.test/r", "primary", signal=5)
    for i in range(5):
        triaged(store, cc, f"https://cc.test/v2.1.{350 + i}", f"v2.1.{350 + i}", action="watch" if i else "adopt")
    other = src("blog", "rss", "https://blog.test/f", "primary", signal=2)
    triaged(store, other, "https://blog.test/p", "A paper", domain="research")
    refresh_scores(store)
    groups = {"claude-code-releases": "Claude Code"}
    res = build_digest(store, NOW, 7, 7, out_dir=None, dry_run=True, release_groups=groups)
    assert len(res["items"]) == 2
    folded = next(e for e in res["items"] if e["primary_source"] == "claude-code-releases")
    assert folded["triage"]["claim"] == "Claude Code shipped 5 releases: v2.1.350, v2.1.351, v2.1.352, v2.1.353, v2.1.354."
    assert folded["triage"]["action"] == "adopt"
    assert len(folded["_members"]) == 5
    assert res["text"].count("\n- ") == 2


def test_collapsed_releases_free_digest_slots_and_every_member_is_marked_digested(tmp_path):
    store = Store(":memory:")
    cc = src("claude-code-releases", "github-releases", "https://cc.test/r", "primary", signal=5)
    for i in range(5):
        triaged(store, cc, f"https://cc.test/v{i}", f"v{i}")
    for i in range(2):
        triaged(store, src(f"b{i}", "rss", "https://b.test/f", "primary", signal=1), f"https://b.test/p{i}", f"P{i}")
    refresh_scores(store)
    res = build_digest(store, NOW, 7, 3, out_dir=tmp_path, release_groups={"claude-code-releases": "Claude Code"})
    assert len(res["items"]) == 3
    assert store.events("digested_at IS NULL AND lane='digest'") == []


def test_a_single_release_is_left_alone():
    store = Store(":memory:")
    cc = src("claude-code-releases", "github-releases", "https://cc.test/r", "primary", signal=5)
    triaged(store, cc, "https://cc.test/v1", "v1")
    res = build_digest(store, NOW, 7, 7, out_dir=None, dry_run=True, release_groups={"claude-code-releases": "Claude Code"})
    assert res["items"][0]["triage"]["claim"] == "v1 happened."
    assert "_members" not in res["items"][0]


def test_shipped_registry_groups_the_release_sources_and_caps_the_noisy_ones():
    by_id = {s.id: s for s in load_sources()}
    assert by_id["claude-code-releases"].release_group == "Claude Code"
    assert by_id["codex-releases"].release_group == by_id["codex-changelog"].release_group == "Codex"
    assert by_id["arxiv-cs-ai"].triage_cap_per_day > 0
    assert by_id["hf-daily-papers"].triage_cap_per_day > 0
    assert by_id["bsky-claude-skills"].triage_cap_per_day == 0
    assert by_id["simonwillison"].triage_cap_per_day == -1


class Recorder:
    def __init__(self, returncode=0, err=""):
        self.calls, self.returncode, self.err = [], returncode, err

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, stdout='{"id": "art1", "revision": 1}', stderr=self.err)


def test_deliver_to_hearth_promotes_the_file_as_markdown_under_a_dated_slug(tmp_path, monkeypatch):
    monkeypatch.delenv("FRONTIER_RADAR_HEARTH", raising=False)
    f = tmp_path / "digest-2026-11-26.md"
    f.write_text("# d")
    rec = Recorder()
    out = deliver_to_hearth(f, NOW, 4, run=rec)
    argv = rec.calls[0]
    assert argv[:3] == ["hearth-artifact", "promote", str(f)]
    assert argv[argv.index("--slug") + 1] == "frontier-radar-digest-2026-11-26"
    assert argv[argv.index("--kind") + 1] == "markdown" and argv[argv.index("--project") + 1] == "nervous-bus"
    assert "art1" in out


def seeded_db(tmp_path, n=2):
    db = tmp_path / "radar.db"
    store = Store(db)
    for i in range(n):
        triaged(store, src(f"v{i}", "rss", "https://v.test/f", "primary", signal=3), f"https://v.test/p{i}", f"Post {i}")
    refresh_scores(store)
    store.close()
    return db


def test_cli_digest_hearth_failure_exits_4_but_the_file_and_digested_marks_stay(tmp_path, monkeypatch, capsys):
    db = seeded_db(tmp_path)
    monkeypatch.setattr(cli, "deliver_to_hearth", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("hearth delivery failed: 404")))
    rc = cli.main(["--state", str(db), "digest", "--hearth", "--no-publish"], now=NOW)
    assert rc == cli.EXIT_HEARTH_FAILED == 4
    assert "hearth delivery failed" in capsys.readouterr().err
    assert (tmp_path / "digests" / "digest-2026-11-26.md").exists()
    assert Store(db).events("digested_at IS NULL AND lane='digest'") == []


def test_cli_digest_hearth_success_delivers_once_and_dry_run_never_delivers(tmp_path, monkeypatch):
    db = seeded_db(tmp_path)
    sent = []
    monkeypatch.setattr(cli, "deliver_to_hearth", lambda path, now, n: sent.append((path.name, n)) or "ok")
    assert cli.main(["--state", str(db), "digest", "--hearth", "--dry-run", "--no-publish"], now=NOW) == 0
    assert sent == []
    assert cli.main(["--state", str(db), "digest", "--hearth", "--no-publish"], now=NOW) == 0
    assert sent == [("digest-2026-11-26.md", 2)]


def unit(name):
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((DEPLOY / name).read_text())
    return cp


def exec_starts(name):
    return [l.split("=", 1)[1] for l in (DEPLOY / name).read_text().splitlines() if l.startswith("ExecStart=")]


def test_poll_service_runs_no_model_and_triage_has_its_own_daily_persistent_timer():
    poll = exec_starts("frontier-radar.service")
    assert len(poll) == 1 and poll[0].endswith("frontier-radar poll")
    tri = exec_starts("frontier-radar-triage.service")
    assert len(tri) == 1 and tri[0].endswith("frontier-radar triage")
    timer = unit("frontier-radar-triage.timer")
    assert timer["Timer"]["OnCalendar"] == "*-*-* 06:30:00"
    assert timer["Timer"]["Persistent"] == "true"
    assert "OnUnitActiveSec" not in timer["Timer"]
    assert unit("frontier-radar.timer")["Timer"]["OnUnitActiveSec"] == "6h"


def test_weekly_digest_service_delivers_to_hearth():
    (cmd,) = exec_starts("frontier-radar-digest.service")
    assert "digest" in cmd and "--hearth" in cmd
