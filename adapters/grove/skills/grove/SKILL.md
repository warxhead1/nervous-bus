---
name: grove
description: Lets the parallel branches of one repository learn from each other, and lets the trunk take in what helped them. Shows who works beside you and on which of the same files, hands a shared fault or a reusable tool to the trunk once, measures where the lanes waited and what several of them hit or wrote twice, and lists what to prune. Use at the start of a branch or lane, when you hit a fault that another branch could hit too, when you are about to write a helper script, before a dispatch, and as the lead after a landing wave ("what slowed the lanes", "what should we merge back", "which worktrees can go"). Don't use to message an agent (use peer) or to track work items (use beads).
---

# grove

A branch is a git worktree, whoever works in it: Claude, Codex, Neon or a session Eric opened. Nothing registers. Git shows the files, and the Claude transcripts show the waits.

A repository takes part once it names its trunk:

    git config grove.trunk origin/<branch>
    git config grove.project <name>

## In a branch

1. **Start:** `grove near --text`. A hook already gives this to Claude sessions and subagents. Codex and Neon run it themselves.
   - A branch that changes the same file as you is a merge conflict to avoid now. Agree with it, or take the other part of the work first.
   - A known fault has a fix or a way round. Use it, and do not investigate it again.
   - Under "Fixed", merge the trunk before you go on when the line names one of its commits. The other lines are live already.
2. **Before you write a helper script,** look under "Ready to use" in the same output.
3. **When something shared costs you time,** hand it up once and go on with your own work:

       grove up --kind fault --area card --say "Jobs that fit wait behind whole-card jobs." \
         --evidence "gpu.lock.ledger.jsonl: 1,396 s wait with 5.5 GB free" --cost-min 23

   `--kind helped` is for what made you faster, `hurt` for what made you slower, `tool` for a script that others can use as it is. Give the path of the tool in `--evidence`. If the fault is already listed, add your branch to it with `--same les_…`: the count shows the trunk what to fix first.
   - Hand up what another branch could meet. Your own bug belongs in your commit.
   - `--evidence` is a number, a path or a commit. A guess says that it is a guess.

## On the trunk

Run `grove trunk --text` after each landing wave and before each dispatch. Then work through it from the top:

1. **The largest wait** comes first. It costs every lane, so one fix there beats a faster lane. Measure its cause before you change anything.
2. **A fault that several branches hit** gets a fix on the trunk at the highest rung: make it impossible, else automate it, else write one rule. A rule is the last resort.
3. **A script that three lanes wrote** becomes one tool in the repository, or a flag on a tool that exists.
4. **A file that several open branches change** is overgrowth. Land one of them now and let the others merge it, or split the file.
5. **Prune:** `git worktree remove` for merged, clean and idle branches. Protect one that only looks idle with `git worktree lock`. Finish or drop what is unmerged and older than a day.
6. **Settle** each thing you took in: `grove settle les_… --by "commit abc1234"`. From then on `near` announces it to every branch that lacks the commit. A rule, or a fix in another repository, is announced for one day.

Start new branches from the trunk after that, so they inherit the fix.

## What it cannot see

Codex and Neon branches show files, commits and notes, but not their waits. A wait shorter than a minute is not counted. "Hit by several branches" compares error lines without paths and numbers, so read one of them before you call it one fault.

Quiet the hook for one session with `GROVE_HOOK_DISABLE=1`, or for a repository with `git config --unset grove.trunk`.
