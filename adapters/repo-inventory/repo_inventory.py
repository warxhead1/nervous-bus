#!/usr/bin/env python3
"""repo-inventory: a regenerable map of every repo an owner has, for venture triage.

Deterministic facts come from blobless mirror clones (one per repo, refreshed with
`git fetch`), so they match GitHub rather than whatever stale checkout sits on disk.
Judgment lives in per-repo cards that agents write; each card records the commit it
was written at, so `stale` lists exactly the cards to refresh after new pushes.

Output stays in the private cache, never this public repo:
  $REPO_INVENTORY_HOME (default ~/.cache/nervous-bus/repo-inventory)
    facts/<repo>.json   deterministic facts
    cards/<repo>.md     agent-written venture card (front matter: repo, sha, written)
    digest.md           facts table + every card, sized for a chat-model upload

Commands:
  collect [--owner O] [--only a,b] [--no-fetch] [--local NAME=PATH ...]
                                                   refresh mirrors and facts
  stale                                            cards whose sha != mirror HEAD
  digest [--max-bytes N]                           assemble digest.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

HOME = Path(os.environ.get("REPO_INVENTORY_HOME", Path.home() / ".cache/nervous-bus/repo-inventory"))
MIRRORS = Path(os.environ.get("REPO_INVENTORY_MIRRORS", Path.home() / "data2/cache/repo-inventory/mirrors"))

# Path patterns that are evidence of a path to market. Matched against tracked file paths.
SIGNALS = {
    "billing": r"(stripe|checkout|billing|pricing|paddle|lemonsqueezy|subscription|invoice|refund)",
    "legal": r"(privacy|terms|tos|refund-policy|eula|legal)",
    "deploy": r"(dockerfile|docker-compose|fly\.toml|vercel\.json|netlify|systemd/|\.service$|caddyfile|nginx|deploy)",
    "mobile_store": r"(fastlane|play-store|playstore|appstore|app-store|androidmanifest\.xml|build\.gradle|\.xcodeproj)",
    "landing": r"(landing|index\.html$|pricing\.html|marketing|launch)",
    "ci": r"^\.github/workflows/",
    "tests": r"(^|/)(tests?|__tests__|spec)(/|$)|_test\.(go|py|rs)$|\.test\.(ts|js)$",
    "game": r"(\.gd$|\.tscn$|\.uproject$|bevy|godot|unity|sprite|tileset|level)",
    "gtm_docs": r"(gtm|go-to-market|market|revenue|monetiz|business|venture|customer|launch|pitch)",
}
EXT_LANG = {
    ".rs": "Rust", ".go": "Go", ".py": "Python", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".js": "JavaScript", ".jsx": "JavaScript", ".kt": "Kotlin", ".java": "Java", ".swift": "Swift",
    ".cpp": "C++", ".cc": "C++", ".h": "C/C++", ".c": "C", ".cs": "C#", ".gd": "GDScript",
    ".wgsl": "WGSL", ".glsl": "GLSL", ".html": "HTML", ".css": "CSS", ".sql": "SQL", ".sh": "Shell",
    ".dart": "Dart", ".lua": "Lua", ".zig": "Zig", ".md": "Markdown",
}


def git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
                       capture_output=True, text=True, errors="replace", timeout=600)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {repo}: {r.stderr.strip()[:300]}")
    return r.stdout


LIST_LIMIT = 500


def list_repos(owner: str) -> list[dict]:
    out = subprocess.run(
        ["gh", "repo", "list", owner, "--limit", str(LIST_LIMIT), "--json",
         "name,isPrivate,isFork,isArchived,pushedAt,createdAt,diskUsage,primaryLanguage,description,url,defaultBranchRef"],
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout
    return json.loads(out)


def mirror(owner: str, name: str, fetch: bool) -> Path:
    path = MIRRORS / f"{name}.git"
    if not path.exists():
        MIRRORS.mkdir(parents=True, exist_ok=True)
        subprocess.run(["gh", "repo", "clone", f"{owner}/{name}", str(path), "--",
                        "--bare", "--filter=blob:none", "--quiet"], check=True, timeout=1800)
    elif fetch:
        git(path, "fetch", "--quiet", "--prune", "origin", "+refs/heads/*:refs/heads/*")
        (path / "repo-inventory-fetched").touch()
    return path


def mirror_fetched(repo: Path) -> str | None:
    """When this mirror last matched its remote: last fetch, else the clone."""
    for marker in ("repo-inventory-fetched", "packed-refs", "HEAD"):
        if (repo / marker).exists():
            ts = (repo / marker).stat().st_mtime
            return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def find_local_checkouts(name: str) -> list[str]:
    """Working trees on disk whose origin points at this repo, freshest HEAD first."""
    home = Path.home()
    cands = [home / "projects" / name, home / "data2" / name]
    for parent in (home / "data2/worktrees" / name, home / "projects" / f"{name}.worktrees"):
        if parent.is_dir():
            cands += [p for p in parent.iterdir() if p.is_dir()]
    found = []
    for c in cands:
        if not (c / ".git").exists():
            continue
        try:
            url = git(c, "remote", "get-url", "origin").strip()
            when = int(git(c, "log", "-1", "--format=%ct").strip() or 0)
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            continue
        if re.search(rf"[/:][^/]+/{re.escape(name)}(\.git)?$", url):
            found.append((when, str(c)))
    return [p for _, p in sorted(found, reverse=True)]


def signals(paths: list[str]) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {}
    for key, pat in SIGNALS.items():
        rx = re.compile(pat, re.I)
        matched = [p for p in paths if rx.search(p) and "node_modules/" not in p and "vendor/" not in p]
        if matched:
            hits[key] = matched[:8] + ([f"... +{len(matched) - 8} more"] if len(matched) > 8 else [])
    return hits


def readme_head(repo: Path, ref: str, paths: list[str], lines: int = 25) -> str:
    for p in paths:
        if "/" not in p and p.lower().startswith("readme"):
            text = git(repo, "show", f"{ref}:{p}", check=False)
            return "\n".join(text.splitlines()[:lines])
    return ""


def local_meta(name: str, path: Path) -> dict:
    """Synthesize gh-shaped metadata for a repo that only lives on this box."""
    first = git(path, "log", "--reverse", "--format=%cI", "HEAD").split("\n", 1)[0]
    return {"name": name, "url": f"file://{path}", "isPrivate": True, "isFork": False, "isArchived": False,
            "pushedAt": git(path, "log", "-1", "--format=%cI", "HEAD").strip(), "createdAt": first,
            "diskUsage": 0, "primaryLanguage": None, "description": "(local only, no GitHub remote)",
            "defaultBranchRef": {"name": git(path, "symbolic-ref", "--short", "HEAD", check=False).strip()},
            "_path": str(path)}


def mark_not_current(name: str, error: str) -> None:
    """Keep the last good facts for a repo that failed, but say they are not current."""
    old = HOME / "facts" / f"{name}.json"
    if old.exists():
        f = json.loads(old.read_text())
        f["collect_error"] = error
        old.write_text(json.dumps(f, indent=2))


class EmptyRepo(Exception):
    """The repo has no commits, so there is nothing to describe."""


def facts_for(owner: str, meta: dict, fetch: bool) -> dict:
    name = meta["name"]
    repo = Path(meta["_path"]) if "_path" in meta else mirror(owner, name, fetch)
    branch = (meta.get("defaultBranchRef") or {}).get("name") or "main"
    ref, degraded = f"refs/heads/{branch}", False
    if not git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip():
        ref, degraded = "HEAD", True
        if not git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip():
            raise EmptyRepo(name)
    head = git(repo, "rev-parse", ref).strip()
    paths = [p for p in git(repo, "ls-tree", "-r", "-z", "--name-only", ref).split("\0") if p]
    now = dt.datetime.now(dt.timezone.utc)

    def count_since(days: int) -> int:
        since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%d")
        return int(git(repo, "rev-list", "--count", f"--since={since}", ref).strip())

    langs = Counter(EXT_LANG.get(Path(p).suffix.lower()) for p in paths)
    langs.pop(None, None)
    top_dirs = Counter(p.split("/", 1)[0] for p in paths if "/" in p)
    docs = [p for p in paths if p.lower().endswith(".md") and p.count("/") <= 2][:60]
    return {
        "repo": name,
        "url": meta["url"],
        "private": meta["isPrivate"],
        "fork": meta["isFork"],
        "archived": meta["isArchived"],
        "description": meta.get("description") or "",
        "github_language": (meta.get("primaryLanguage") or {}).get("name"),
        "disk_kb": meta["diskUsage"],
        "created": meta["createdAt"][:10],
        "pushed": meta["pushedAt"][:10],
        "default_branch": branch,
        "degraded": degraded,  # default branch missing from the mirror; facts describe its HEAD
        "mirror_fetched": mirror_fetched(repo),
        "head": head,
        "head_date": git(repo, "log", "-1", "--format=%cs", ref).strip(),
        "first_commit": git(repo, "log", "--reverse", "--format=%cs", ref).split("\n", 1)[0],
        "commits_total": int(git(repo, "rev-list", "--count", ref).strip()),
        "commits_30d": count_since(30),
        "commits_90d": count_since(90),
        "tracked_files": len(paths),
        "languages": dict(langs.most_common(6)),
        "top_dirs": dict(top_dirs.most_common(15)),
        "docs": docs,
        "signals": signals(paths),
        "readme_head": readme_head(repo, ref, paths),
        "mirror": str(repo),
        "local_checkouts": find_local_checkouts(name)[:3],
        "collected": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def cmd_collect(a) -> int:
    repos = list_repos(a.owner)
    listed = list(repos)
    locals_file = HOME / "locals.json"
    local_specs = json.loads(locals_file.read_text()) if locals_file.exists() else {}
    for spec in a.local or []:
        name, _, path = spec.partition("=")
        local_specs[name] = str(Path(path).expanduser())
    for name in a.forget or []:
        local_specs.pop(name, None)
    HOME.mkdir(parents=True, exist_ok=True)
    locals_file.write_text(json.dumps(local_specs, indent=2))
    ignore_file = HOME / "ignore.txt"  # dead repos, one name per line; # starts a comment
    ignored = {ln.split("#", 1)[0].strip() for ln in ignore_file.read_text().splitlines()} if ignore_file.exists() else set()
    ignored.discard("")
    repos = [r for r in repos if r["name"] not in ignored]
    only = set(filter(None, (a.only or "").split(",")))
    # Other people's work is not a venture. Naming a fork in --only or --local opts it back in.
    skipped_forks = sorted(r["name"] for r in repos if r.get("isFork") and not a.include_forks
                           and r["name"] not in only and r["name"] not in local_specs)
    repos = [r for r in repos if r["name"] not in skipped_forks]
    failed: list[dict] = []
    for name, path in local_specs.items():
        if name in ignored or not (not only or name in only or any(s.startswith(f"{name}=") for s in a.local or [])):
            continue
        try:
            meta = local_meta(name, Path(path))
        except (RuntimeError, subprocess.SubprocessError, OSError) as e:
            failed.append({"repo": name, "error": f"local {path}: {str(e)[:250]} (drop it with --forget {name})"})
            mark_not_current(name, failed[-1]["error"])
            continue
        repos = [r for r in repos if r["name"] != name] + [meta]
    if only:
        repos = [r for r in repos if r["name"] in only or "_path" in r]
    (HOME / "facts").mkdir(parents=True, exist_ok=True)
    index, empty = [], []
    for meta in sorted(repos, key=lambda r: r["pushedAt"], reverse=True):
        try:
            f = facts_for(a.owner, meta, fetch=not a.no_fetch)
            f["owner"] = a.owner
        except EmptyRepo:
            empty.append(meta["name"])
            continue
        except (RuntimeError, subprocess.SubprocessError, UnicodeError, ValueError) as e:
            failed.append({"repo": meta["name"], "error": str(e)[:300]})
            mark_not_current(meta["name"], str(e)[:300])
            continue
        (HOME / "facts" / f"{f['repo']}.json").write_text(json.dumps(f, indent=2))
        index.append({k: f[k] for k in ("repo", "pushed", "commits_30d", "commits_90d", "commits_total",
                                        "tracked_files", "fork", "private", "head")})
    listing_complete = len(listed) < LIST_LIMIT
    if not only and listing_complete:
        (HOME / "index.json").write_text(json.dumps(index, indent=2))
        keep = {r["repo"] for r in index} | {f["repo"] for f in failed}
        for fp in (HOME / "facts").glob("*.json"):
            owner = json.loads(fp.read_text() or "{}").get("owner")
            if fp.stem not in keep and (owner == a.owner or fp.stem in ignored):  # deleted, renamed, empty, or ignored
                fp.unlink()
                card = HOME / "cards" / f"{fp.stem}.md"
                if fp.stem in ignored and card.exists():
                    card.unlink()
    json.dump({"collected": len(index), "empty": empty, "skipped_forks": skipped_forks, "failed": failed, "home": str(HOME)}, sys.stdout, indent=2)
    print()
    return 1 if failed else 0


def card_sha(card: Path) -> str | None:
    m = re.search(r"""^sha:\s*["']?([0-9a-fA-F]{4,40})["']?\s*$""", card.read_text(), re.M)
    return m.group(1).lower() if m else None


def card_state(f: dict, card: Path) -> str | None:
    """None when the card matches HEAD, else why it needs a rewrite."""
    if not card.exists():
        return "missing"
    sha = card_sha(card)
    if sha is None:
        return "bad_sha"
    resolved = git(Path(f["mirror"]), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False).strip()
    if not resolved:
        return "bad_sha"
    return None if resolved == f["head"] else "moved"


def stale_cards() -> list[dict]:
    out = []
    for fp in sorted((HOME / "facts").glob("*.json")):
        f = json.loads(fp.read_text())
        card = HOME / "cards" / f"{f['repo']}.md"
        reason = card_state(f, card)
        if f.get("collect_error"):
            reason = reason or "facts_not_current"
        if reason:
            out.append({"repo": f["repo"], "card_sha": card_sha(card) if card.exists() else None,
                        "head": f["head"][:12], "reason": reason})
    return out


def cmd_stale(a) -> int:
    json.dump(stale_cards(), sys.stdout, indent=2)
    print()
    return 0


def facts_row(f: dict) -> str:
    sig = ",".join(sorted(f["signals"]))
    if f.get("collect_error"):
        sig += " (facts not current: last collect failed)"
    elif f.get("degraded"):
        sig += " (default branch missing from mirror)"
    lang = "/".join(list(f["languages"])[:2])
    return (f"| {f['repo']} | {f['pushed']} | {f['commits_30d']} | {f['commits_90d']} | "
            f"{f['commits_total']} | {f['tracked_files']} | {lang} | {sig} |")


def cmd_digest(a) -> int:
    facts = [json.loads(p.read_text()) for p in (HOME / "facts").glob("*.json")]
    facts.sort(key=lambda f: (f["commits_90d"], f["pushed"]), reverse=True)
    stale = {s["repo"]: s["reason"] for s in stale_cards()}
    ranking = HOME / "RANKING.md"
    parts = [ranking.read_text().strip() + "\n\n---\n"] if ranking.exists() else []
    parts += [f"# Repo inventory ({dt.date.today()})\n",
             "| repo | pushed | c30d | c90d | commits | files | langs | market signals |",
             "|---|---|---|---|---|---|---|---|"]
    parts += [facts_row(f) for f in facts]
    parts.append("")
    for f in facts:
        card = HOME / "cards" / f"{f['repo']}.md"
        if card.exists():
            flag = f" (card needs refresh: {stale[f['repo']]})" if f["repo"] in stale else ""
            parts.append(f"\n---\n<!-- {f['repo']}{flag} -->\n" + card.read_text().strip())
    text = "\n".join(parts) + "\n"
    if len(text.encode()) > a.max_bytes:
        text = text.encode()[: a.max_bytes].decode(errors="ignore") + "\n\n[truncated at max-bytes]\n"
    out = HOME / "digest.md"
    out.write_text(text)
    json.dump({"digest": str(out), "bytes": len(text.encode()), "cards": sum(1 for f in facts if (HOME / "cards" / f"{f['repo']}.md").exists()),
               "stale": sorted(stale)}, sys.stdout, indent=2)
    print()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="repo-inventory", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--owner", default=os.environ.get("REPO_INVENTORY_OWNER", "warxhead1"))
    c.add_argument("--only")
    c.add_argument("--no-fetch", action="store_true")
    c.add_argument("--include-forks", action="store_true", help="also map repos GitHub marks as forks")
    c.add_argument("--forget", action="append", metavar="NAME", help="stop collecting a saved --local repo")
    c.add_argument("--local", action="append", metavar="NAME=PATH",
                   help="add or override a repo from a local git dir (repeatable)")
    c.set_defaults(fn=cmd_collect)
    sub.add_parser("stale").set_defaults(fn=cmd_stale)
    d = sub.add_parser("digest")
    d.add_argument("--max-bytes", type=int, default=2_000_000)
    d.set_defaults(fn=cmd_digest)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
