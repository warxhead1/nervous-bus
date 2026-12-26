---
name: stalls
description: >
  Finds what makes this PC slow or fills its disks, by project, lane and command, and closes each cause
  with a verdict that the meter checks. Use when the machine is under load, a disk is nearly full, builds or
  tests feel slow, several lanes repeat each other's work, or before a fix that is meant to save memory, disk,
  CPU or time. Also use when a lane is dispatched to work on one of these causes. Don't use it to slow, limit
  or stop anything (host-governance owns priorities), or to choose tests for a change (use test-lens).
---

# stalls

`stalls` (nervous-bus `adapters/host-load/`) reads two recorders: `host-work.service`, every 2 s, and
`host-space.timer`, every 20 min. It gives one finding per cause, most cost first. JSON on stdout. It never
stops, slows or deletes anything.

| Question | Command |
|---|---|
| What costs the lanes the most right now? | `stalls list --hours 1` |
| Which one tool costs the most, over all it does? | `by_command` in the same output |
| What do I work on next? | `stalls next --by <lane>` prints the costliest open finding as a brief |
| The brief of one finding | `stalls brief <key>` |
| What do lanes do or keep twice? | `stalls shared` |
| What fills the disk? | `stalls list --resource space`, then `stalls brief space/<project>/<kind>` |
| Did the earlier fixes hold? | `stalls check` |

A key is `<resource>/<project>/<op>`, or that plus `/<command>`. Resources: memory, disk, cpu, gpu, time, repeat, space.

## Work on one finding

1. Read the brief. It has the commands, lanes, folders, worst minutes, where to look, and what earlier work on
   the same kind of cause found.
2. Reproduce the size with one run of the command. The brief names the unit.
3. Find what sets the size, and change that. The same result has to cost less. Fewer agents, a skipped check or
   a lower priority is no fix.
4. Run the same command again, land the change, and write the verdict:

```bash
stalls settle '<key>' fixed --did "<what changed>" --after <size> --commit <sha>
stalls settle '<key>' limit --why "<what sets the floor>" --best <size> --tried "<attempt: result; attempt: result>" --unless "<what would change this>"
stalls settle '<key>' wrong --why "<how you know>" --cause "<the real one>"
```

- `fixed` is a claim. The meter compares the days after it, and the finding opens again if the size returns.
- `limit` needs two attempts that were run, with their numbers. Nobody looks at it again until it gets worse.
- `wrong` is for a cost that was charged to the wrong command.

## Disk space: reduce, reuse, recycle, remove

Work in that order, because removed bytes come back with the next run:

1. **Reduce** what is written: pipe frames to the encoder, keep raw arrays in memory, write a result only when it changed.
2. **Reuse** what several lanes keep: `same_file` in `stalls shared` lists the copies. Hard-link read-only inputs from
   one place. A program that writes into a linked file changes it for every lane, so link only files that are replaced
   as a whole.
3. **Recycle**: move what is kept but idle to the disk with room (`disks` in `stalls list`).
4. **Remove** leftovers. The brief names the cleaner of each folder and any keep mark. Extend that cleaner before you
   write a new one. Before you delete, check `lsof +D`, and leave a folder with a `.reap-keep` file alone.
