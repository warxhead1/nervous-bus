"""repo-inventory end to end against a throwaway local git repo (no network)."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("ri", Path(__file__).with_name("repo_inventory.py"))


@pytest.fixture
def ri(tmp_path, monkeypatch):
    monkeypatch.setenv("REPO_INVENTORY_HOME", str(tmp_path / "home"))
    mod = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(mod)
    monkeypatch.setattr(mod, "list_repos", lambda owner: [])
    return mod


def make_repo(path: Path) -> Path:
    path.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(path), *a], check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    (path / "README.md").write_text("# Widget\nSells widgets.\n")
    (path / "web").mkdir()
    (path / "web" / "pricing.html").write_text("<p>$9</p>")
    (path / "main.go").write_text("package main\n")
    run("add", ".")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return path


def test_collect_stale_digest_cycle(ri, tmp_path, capsys):
    repo = make_repo(tmp_path / "widget")
    assert ri.main(["collect", "--local", f"widget={repo}"]) == 0
    facts = json.loads((ri.HOME / "facts" / "widget.json").read_text())
    assert facts["commits_total"] == 1
    assert facts["languages"]["Go"] == 1
    assert "web/pricing.html" in facts["signals"]["billing"]
    assert facts["readme_head"].startswith("# Widget")

    assert [s["reason"] for s in ri.stale_cards()] == ["missing"]
    (ri.HOME / "cards").mkdir()
    card = ri.HOME / "cards" / "widget.md"
    card.write_text(f"---\nrepo: widget\nsha: {facts['head'][:12]}\n---\n## Verdict\nShip it.\n")
    assert ri.stale_cards() == []

    card.write_text("---\nrepo: widget\nsha: deadbeef0000\n---\nold\n")
    assert [s["reason"] for s in ri.stale_cards()] == ["bad_sha"]

    (repo / "more.go").write_text("package main\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two"], check=True)
    card.write_text(f"---\nrepo: widget\nsha: \"{facts['head'][:12].upper()}\"\n---\nold\n")
    assert ri.main(["collect"]) == 0  # the --local repo is remembered
    assert [s["reason"] for s in ri.stale_cards()] == ["moved"]

    (ri.HOME / "RANKING.md").write_text("# Top 10\nwidget first\n")
    capsys.readouterr()
    assert ri.main(["digest"]) == 0
    digest = (ri.HOME / "digest.md").read_text()
    assert digest.startswith("# Top 10\nwidget first")
    assert "| widget |" in digest
    assert "widget (card needs refresh: moved)" in digest


def test_empty_repo_is_reported_not_failed(ri, tmp_path, monkeypatch, capsys):
    bare = tmp_path / "blank.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    meta = {"name": "blank", "defaultBranchRef": None, "_path": str(bare), "pushedAt": "2020-01-01T00:00:00Z"}
    monkeypatch.setattr(ri, "list_repos", lambda owner: [meta])
    capsys.readouterr()
    assert ri.main(["collect"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["empty"] == ["blank"] and out["failed"] == []


def test_odd_bytes_and_paths_do_not_break_collect(ri, tmp_path):
    repo = make_repo(tmp_path / "odd")
    (repo / "README.md").write_bytes(b"# Caf\xe9\n")
    (repo / "caf\u00e9").mkdir()
    (repo / "caf\u00e9" / "pricing.html").write_text("x")
    (repo / "\u00fcber.go").write_text("package main\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "odd"], check=True)
    assert ri.main(["collect", "--local", f"odd={repo}"]) == 0
    facts = json.loads((ri.HOME / "facts" / "odd.json").read_text())
    assert facts["readme_head"].startswith("# Caf")
    assert facts["languages"]["Go"] == 2
    assert "caf\u00e9/pricing.html" in facts["signals"]["billing"]


def test_full_collect_drops_facts_for_repos_that_are_gone(ri, tmp_path):
    (ri.HOME / "facts").mkdir(parents=True)
    (ri.HOME / "facts" / "renamed-away.json").write_text(json.dumps({"owner": "me"}))
    (ri.HOME / "facts" / "unowned.json").write_text("{}")
    assert ri.main(["collect", "--owner", "me"]) == 0
    assert (ri.HOME / "facts" / "unowned.json").exists()
    assert not (ri.HOME / "facts" / "renamed-away.json").exists()


def test_ignored_repo_drops_out_with_its_card(ri, tmp_path):
    repo = make_repo(tmp_path / "deadrepo")
    assert ri.main(["collect", "--local", f"deadrepo={repo}"]) == 0
    (ri.HOME / "cards").mkdir()
    (ri.HOME / "cards" / "deadrepo.md").write_text("---\nsha: abc1234\n---\n")
    (ri.HOME / "ignore.txt").write_text("deadrepo  # unused\n")
    assert ri.main(["collect"]) == 0
    assert not (ri.HOME / "facts" / "deadrepo.json").exists()
    assert not (ri.HOME / "cards" / "deadrepo.md").exists()


def test_moved_local_repo_fails_softly_and_can_be_forgotten(ri, tmp_path, capsys):
    repo = make_repo(tmp_path / "wanders")
    assert ri.main(["collect", "--local", f"wanders={repo}"]) == 0
    repo.rename(tmp_path / "elsewhere")
    capsys.readouterr()
    assert ri.main(["collect"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert [f["repo"] for f in out["failed"]] == ["wanders"]
    assert [x["reason"] for x in ri.stale_cards()] == ["missing"]
    assert "collect_error" in json.loads((ri.HOME / "facts" / "wanders.json").read_text())
    assert ri.main(["collect", "--forget", "wanders"]) == 0


def test_prune_spares_other_owners_and_truncated_listings(ri, tmp_path, monkeypatch):
    (ri.HOME / "facts").mkdir(parents=True)
    (ri.HOME / "facts" / "theirs.json").write_text(json.dumps({"owner": "someone-else"}))
    assert ri.main(["collect", "--owner", "me"]) == 0
    assert (ri.HOME / "facts" / "theirs.json").exists()
    (ri.HOME / "facts" / "mine.json").write_text(json.dumps({"owner": "me"}))
    monkeypatch.setattr(ri, "list_repos", lambda owner: [{"name": f"r{i}", "pushedAt": "2026-01-01"} for i in range(ri.LIST_LIMIT)])
    monkeypatch.setattr(ri, "facts_for", lambda *a, **k: (_ for _ in ()).throw(ri.EmptyRepo("x")))
    assert ri.main(["collect", "--owner", "me"]) == 0
    assert (ri.HOME / "facts" / "mine.json").exists()


def test_detached_head_local_repo_still_collects(ri, tmp_path):
    repo = make_repo(tmp_path / "detached")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--detach"], check=True)
    assert ri.main(["collect", "--local", f"detached={repo}"]) == 0
    facts = json.loads((ri.HOME / "facts" / "detached.json").read_text())
    assert facts["default_branch"] == "main" and facts["commits_total"] == 1


def test_github_forks_are_skipped_but_their_cards_kept(ri, tmp_path, monkeypatch, capsys):
    (ri.HOME / "facts").mkdir(parents=True)
    (ri.HOME / "cards").mkdir()
    (ri.HOME / "facts" / "upstreamcopy.json").write_text(json.dumps({"owner": "me"}))
    (ri.HOME / "cards" / "upstreamcopy.md").write_text("---\nsha: abc1234\n---\n")
    monkeypatch.setattr(ri, "list_repos", lambda owner: [{"name": "upstreamcopy", "isFork": True, "pushedAt": "2026-01-01"}])
    capsys.readouterr()
    assert ri.main(["collect", "--owner", "me"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_forks"] == ["upstreamcopy"]
    assert not (ri.HOME / "facts" / "upstreamcopy.json").exists()
    assert (ri.HOME / "cards" / "upstreamcopy.md").exists()  # only ignore.txt deletes cards


def test_naming_a_fork_opts_it_in(ri, tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "myfork")
    monkeypatch.setattr(ri, "list_repos", lambda owner: [{"name": "myfork", "isFork": True, "pushedAt": "2026-01-01"}])
    assert ri.main(["collect", "--local", f"myfork={repo}"]) == 0
    assert ri.main(["collect"]) == 0  # the saved --local keeps it in
    assert (ri.HOME / "facts" / "myfork.json").exists()
