---
name: repo-inventory
description: Keeps a regenerable map of every repo an owner has, for venture and roadmap triage. `collect` refreshes blobless mirrors and deterministic facts, agents write one card per repo from card-brief.md, `stale` lists cards older than their repo HEAD, and `digest` builds one Markdown file small enough to upload to a chat model. Use when asked where projects stand, which repos are closest to revenue, or to refresh that map after new pushes. Don't use for one repo's code questions (read the repo).
---

# repo-inventory

```bash
repo-inventory collect                          # all repos of $REPO_INVENTORY_OWNER (default warxhead1)
repo-inventory collect --only repo-a,repo-b     # refresh a few
repo-inventory collect --local name=/path/repo  # a repo with no GitHub remote
repo-inventory stale                            # cards to rewrite: missing or older than HEAD
repo-inventory digest --max-bytes 2000000       # facts table + all cards -> digest.md
```

GitHub forks are skipped unless `--include-forks`. Dead repos and detached copies of other people's
projects go in `~/.cache/nervous-bus/repo-inventory/ignore.txt`, one name per line. The next full
`collect` drops their facts and cards.

Output lives in `~/.cache/nervous-bus/repo-inventory/` (`facts/`, `cards/`, `digest.md`).
Mirrors live in `~/data2/cache/repo-inventory/mirrors/`. Neither belongs in this public repo:
cards describe private ventures.

Refresh loop: `collect`, then `stale`, then dispatch one haiku agent per 3-4 stale repos with
`card-brief.md` as the brief, then `digest`. Ranking across cards is judgment work for the lead.
