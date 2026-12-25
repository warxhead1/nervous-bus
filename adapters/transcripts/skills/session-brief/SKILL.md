---
name: session-brief
description: >
  Reads the transcript of a Claude Code, Codex or Antigravity (Gemini) session and prints what that
  session was asked, thought, changed, ran and handed over, and where it left off. The command is
  `transcripts brief`; it recognises the program by itself. Use before you pick up a stopped, paused
  or limited lane, before you review a hand-in or steer a running worker, when someone asks "what did
  that session do" or "where did it stop", and when you have to rebuild your own thread after a
  compaction. Don't use for a live mmx sandbox (use mmx-peek), for a hearth-loom loomie (use
  loomie-introspect), or to message a session (use peer or orca-cli).
---

# session-brief

    transcripts brief TARGET

No model reads the transcript: the output is computed, takes about a second, and is the same every time. One page
answers most questions, so start there and open the raw file only for something the lists below do not hold.

## Name the session

| TARGET | Meaning |
|---|---|
| nothing | the newest session of the current folder |
| `living-crowd` | a workspace or worktree by its name |
| `/path/to/folder` | the sessions that worked in it |
| `ctx_78dfb1ff7aaf` | an Orca dispatch |
| `01a2aaed`, or a whole id | a session of any of the three programs |
| `/path/to/file.jsonl` or `.db` | that file |

Several sessions can share a folder. The last section of the page lists the others: `--list` names all of them,
`--nth 2` reads the second newest.

## Read the page

| Section | What it holds |
|---|---|
| first four lines | program, model, folder, title, state (running, waiting, stopped by a limit or an error), context and quota use, file |
| ASKED | the prompts, each with its sender: `person`, `coordinator` (a dispatch or the session above a sub-agent), `peer` |
| STORY | the run in at most 14 chapters: what the agent said, then what it did until the next one |
| FILES | files its edit tool changed, `·` files that came in through its commits, and folders its shell commands wrote to |
| COMMANDS | programs by count, then each check once with its last result |
| HANDED OVER | commits, messages, sub-agents |
| LAST THOUGHTS, LATEST | its reasoning where the program stores it, and the last eight actions |
| LEFT OFF | its last words, the plan with its open steps, commands without an answer, jobs in the background, git state of the folder now |

Signs: `✓` passed, `✗` failed, `…` no result yet, `·` result unknown, `∅ ran no test` a filter that matched nothing.

## Ask for more

- `--since 30m`, `--since 19:00`, `--since 2026-12-24`: only what happened after that. Use it for a worker you looked at before.
- `--show prompts,says,thoughts,commands,failures,checks,files,mails,plan,story`: those lists in full.
- `--json`: everything, or with `--show` only those lists. Pipe it into `jq` or a script.

To take over a stopped lane, run `transcripts brief NAME`, then `--show plan,failures,checks`. Go through the open plan
steps, the `✗` and `∅` checks and the uncommitted files before you write its next brief.

## What it can't see

- **Codex stores most of its reasoning encrypted.** The page then gives the number of blocks. What the agent said is in STORY.
- **A script can write files without naming them in the command.** Those files show once they are committed. Before that, look at the uncommitted files under LEFT OFF.
- **A green check proves that this command passed when it ran.** It does not cover edits made after it, so compare the times.
- **"git now" describes the folder at this moment,** which another session may have changed since.

## Keep it private

Keys, tokens and mail addresses are replaced before anything is printed. Prompts, file contents in results and names are
not. Never hand the output of a private session to another provider's model, and never paste it into an issue or a commit.

The code is `adapters/transcripts/{timeline,brief}.py` in nervous-bus, with tests in `test_brief.py`. When a program changes its
format, fix the reader there: `timeline.py` has one function for each program.
