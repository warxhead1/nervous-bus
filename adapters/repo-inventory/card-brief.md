# Repo card brief (for the mapping agents)

You map repos for a venture triage. Your job is facts with receipts. Ranking and
pricing judgment happen later, in the lead session, so do not invent market sizes,
prices, or revenue figures. Report what the repo itself shows or claims.

## Inputs per repo

- Facts JSON: `$REPO_INVENTORY_HOME/facts/<repo>.json` (default home
  `~/.cache/nervous-bus/repo-inventory`). It holds the head SHA, commit activity,
  languages, top dirs, doc paths, market signals (paths matching billing, legal,
  deploy, store, landing patterns), the README head, and local checkouts.
- Code: read the first `local_checkouts` entry. If it is empty, or its HEAD differs
  from the facts `head`, read from the bare mirror instead:
  `git -C <mirror> show <head>:<path>` and `git -C <mirror> ls-tree -r --name-only <head> <dir>`.
- Read-only. Never edit, commit, fetch, or run builds in these repos.

## How to read a repo (budget about 25 tool calls)

1. Facts JSON, then README, then CLAUDE.md or AGENTS.md if present.
2. The docs that name a plan, roadmap, status, launch, GTM, pricing, or business.
   Prefer the newest by `git log -1 --format=%cs -- <path>`.
3. `git log --oneline -25 <head>` to see what is being built right now.
4. Spot-check the market signals: open one billing or deploy file and see if it is
   real (wired, tested) or a stub.

## Output: one file per repo at `$REPO_INVENTORY_HOME/cards/<repo>.md`

Use exactly this shape. Keep each card under 70 lines. Cite paths for every claim.

```
---
repo: <name>
sha: <first 12 chars of facts head>
written: <YYYY-MM-DD>
category: venture | game | product-tool | internal-devtool | infra | research | fork | dormant
stage: idea | prototype | working | deployed | earning
readiness: <1-5>   # 1 = sketch, 3 = works end to end locally, 5 = live with customers
---
## What it is
2-3 sentences: what it does and for whom, as the repo states it.

## What exists
Bullets of shipped, working pieces, each with a path. Mark stubs as stubs.

## Path to revenue (as the repo shows it)
Who would pay, for what, through which channel, citing the doc or code that says so.
Write "none stated" when the repo states none. List plausible paths separately under
"Unstated but visible:" and keep them tied to concrete assets.

## Gap to first dollar
Numbered remaining steps (payments, deploy, store listing, legal, content, accounts).
Name blockers that need the owner (accounts, money, legal sign-off).

## Recent momentum
What the last 25 commits are about, and the date of the last commit.

## Leverage and dependencies
What this repo gives other repos, and what it needs from them (name the repos).

## Risks
Platform, legal, compliance, or technical risks the repo itself documents or shows.
```

## Rules

- A negative claim ("no payments") lists the paths you searched.
- Never paste secrets, keys, tokens, customer data, or `.env` values into a card.
- Return a 3-line summary to the lead: repo, stage, one-line gap to first dollar.
