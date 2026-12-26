"""What to look at, measure and try for each kind of finding. `stalls brief` puts it into the prompt.

BOOK[resource][op], with "*" for every other op: {"look", "measure", "try", "limit"}, each a list of lines.
Keep a line only while it still helps somebody. A fix that worked once is no line here: the verdicts hold it, and
`stalls brief` shows the verdicts of the same kind of work by itself.
"""

BROWSER_MEASURE = [
    "Page heap: over CDP, `Performance.getMetrics` and `Runtime.getHeapUsage` for the page and for each worker.",
    "Renderer memory by kind: `grep -E 'Rss|Swap' /proc/<renderer pid>/smaps_rollup`. An integrated GPU's memory shows "
    "only as `GPUActive` in /proc/meminfo.",
    "Take the peak, not the end: read it every 0.5 s while the script runs."]

BOOK = {
    "memory": {
        "browser": {
            "look": ["The script that opens the browser: how many pages, contexts and browsers it holds at one time, and whether it closes each one.",
                     "The page itself: WASM memories (they grow and never shrink), typed arrays kept after the upload to the GPU, workers that stay after their work.",
                     "The browser queue learns what each script needs from its last runs (`holds.jsonl`). A new script that needs more than 2.7 GB says so with `BROWSER_NEED_MB`."],
            "measure": BROWSER_MEASURE,
            "try": ["One browser and one page at a time, reused between shots. A new page per shot costs a whole renderer.",
                    "End a worker that holds a large WASM memory when it has been idle for some seconds, and start it again on demand.",
                    "Drop the CPU copy of vertex and texture data once the GPU has it. Share one buffer instead of one copy per worker.",
                    "Render at the size the check needs. Memory grows with the square of the side."],
            "limit": ["A heap snapshot or allocation list that names what holds the memory at the peak, and why each large item must be there at that moment."]},
        "blender": {
            "look": ["The script given with -P: evaluated meshes and BVH trees kept in lists, undo steps, images, one process for many cases."],
            "measure": ["Run one case alone and read VmHWM in /proc/<pid>/status. Then run two cases: growth per case means the script keeps the earlier one.",
                        "`tracemalloc` for Python lists and arrays; numpy arrays show there, Blender's own data does not."],
            "try": ["Free evaluated meshes (`to_mesh_clear`), purge orphans between cases, or give each case its own process.",
                    "float32 for float64, and chunks for all-pairs distance tables. A table of N x M vertices is the usual cause of a sudden 10 GB."],
            "limit": ["The size of the largest single array or mesh the result needs, computed from its counts, next to the measured peak."]},
        "build": {
            "look": ["How many compilers and linkers run at once, and which crate or package needs the most by itself."],
            "measure": ["Peak per compiler process, from the meter: op `build` in the `use` table of work.sqlite3."],
            "try": ["Split debug info or line tables only for test builds. A faster linker. Fewer code-generation units only where memory is the limit."],
            "limit": ["One compiler process of one crate above the rest, with its size, and that the crate cannot be split."]},
        "*": {
            "look": ["The command below: what it loads, and whether it keeps everything when a part would do."],
            "measure": ["VmHWM in /proc/<pid>/status for the peak. `smaps_rollup` for what is anonymous, shared or swapped."],
            "try": ["Stream or map the input. Free what is done. Smaller number types. One process that serves all lanes, where each lane now runs its own."],
            "limit": ["What holds the memory at the peak, by name and size, and why it must."]}},
    "disk": {
        "*": {
            "look": ["Where the bytes go: `stalls shared` and the folders in the evidence. Temporary files, browser profiles, raw frames and caches are the usual ones.",
                     "Which disk it is. A disk that is nearly full or out of write cache is slow for everybody, whatever this command does. See `disks` below."],
            "measure": ["`read_bytes` and `write_bytes` in /proc/<pid>/io before and after one run of the command.",
                        "Reads that repeat: the same file read by each lane, or read again because memory ran out in between."],
            "try": ["Write less: pipe frames to the encoder, keep raw data in memory, compress before writing, write a result only when it changed.",
                    "Write elsewhere: put what is thrown away within minutes on a disk with room and fast writes. /dev/shm only for small files, because it is memory.",
                    "Share: hard links or one read-only copy for inputs that every lane needs."],
            "limit": ["The bytes the result itself needs, next to the bytes moved. A command that moves little more than its result is at its limit."]}},
    "gpu": {
        "*": {
            "look": ["What the page draws while its script only waits. A page paints on every animation frame, at full size, also during a pause of 5 s.",
                     "Which chip it runs on. Pages of several lanes on the small chip wait for each other, also when the big card has room."],
            "measure": ["Its own graphics time: `drm-engine-gfx` in /proc/<pid>/fdinfo/<fd> of the browser's GPU process, before and after a run.",
                        "Frame time with and without each pass, at the size the check uses."],
            "try": ["Stop the page's loop between pictures and step it by hand: one step, one picture.",
                    "Draw at the size the check needs, without shadows and effects that the check does not judge.",
                    "Wait for a state of the page (`waitForFunction`), not for a number of seconds."],
            "limit": ["The graphics time of the pictures alone, next to the time of the whole run."]}},
    "cpu": {
        "browser": {
            "look": ["Whether the page renders in software (SwiftShader). Whether an open page paints when nothing changes."],
            "measure": ["`chrome://gpu` or the WebGL renderer string for the backend. A CPU profile over CDP for the page and each worker."],
            "try": ["Render on the GPU. Paint on demand, not on every animation frame. Close what is only held open."],
            "limit": ["A profile in which the work that the result needs is nearly all of the time."]},
        "*": {
            "look": ["Whether it works when nobody asked: polls, refresh loops, watchers, one per lane.",
                     "Whether each lane runs its own copy of the same server or scan."],
            "measure": ["`py-spy record`, `perf record -g -p <pid>` or `go tool pprof` on the running command, for 30 s. The meter gives cores in use over time."],
            "try": ["Work only when somebody reads the result. One scan for all lanes. Rest in proportion to what the last scan took. Remember what did not change."],
            "limit": ["A profile without a repeated or unread part, and the reason why the rest must run this often."]}},
    "time": {
        "test": {
            "look": ["Compile time against test time: the `ops` of the job in work.sqlite3. In a compiled language the compile is usually nearly all of it.",
                     "`test-lens top` for the slowest tests, `test-lens pick` for the tests that the change can reach."],
            "measure": ["The same command twice without a change: what remains is start-up, linking and the tests.",
                        "Time that is neither compile nor test is waiting: a lock, a sleep, a port, a shared database."],
            "try": ["In the lane, run only the tests the change can reach. The lead runs the whole suite once for all lanes together.",
                    "Replace sleeps with waits for the event. Make one fixture for the module. Split a test crate that links everything.",
                    "Share the compile between lanes: one build pool or compiler cache, same flags, same profile."],
            "limit": ["The time of an empty change (nothing to compile) plus the time of the tests themselves, both measured, and what is left over."]},
        "build": {
            "look": ["What is compiled again without a change: flags that differ between lanes or between `check`, `build` and `test`, build scripts that always run."],
            "measure": ["`cargo build --timings`, `go build -x`, or `make -d` for the longest chain. The number of cores in use during the build."],
            "try": ["The same flags and features everywhere. `check` in the lane, `build` once. A shared compiler cache. Split the crate at the end of the longest chain."],
            "limit": ["The longest chain of units that must follow one another, with its times."]},
        "*": {
            "look": ["Which steps of the gate need each other, and which only stand in a row. Which steps another gate already ran for this same tree."],
            "measure": ["A time for each step in the gate's own log."],
            "try": ["Run independent steps side by side. Skip a step whose inputs did not change. Reuse the receipt of a green run on the same tree."],
            "limit": ["The longest step alone, and why it cannot be split."]}},
    "repeat": {
        "*": {
            "look": ["Which lanes ran it (`stalls shared`), and whether their trees differed in what the command reads."],
            "measure": ["The commit and the changed files of each lane at the time, against the inputs of the command."],
            "try": ["The lead runs it once on the lanes' work together. A lane runs only what its own change can reach.",
                    "Key the result by its inputs, so the second lane reads the answer of the first. One build pool for all lanes."],
            "limit": ["The inputs differed each time, shown for a day of runs."]}},
    "space": {
        "build": {
            "look": ["Whether each lane keeps its own build folder. `stalls shared` lists the files that lie there more than once.",
                     "Whether a cleaner covers the folder, and whether it ran: see `cleaner` for each folder below."],
            "measure": ["`du -sh` of the folder, and the size after the cleaner's next run."],
            "try": ["Reuse: one build pool or compiler cache for all lanes. Reduce: no debug info in test builds, no incremental state in one-off builds.",
                    "Remove: a lane that landed takes its build folder with it."],
            "limit": ["The size of one full build, times the number that must exist at the same time."]},
        "scratch": {
            "look": ["Who writes it, and what of it anybody read again. Leftovers of programs that ended early have a common name prefix."],
            "measure": ["The size by age: what nobody touched for a day is not in use."],
            "try": ["Reduce: do not write it, or write it small. Reuse: one shared copy of inputs, linked into each lane.",
                    "Remove: a runner that empties its own folder when it ends, and a timer for what is left. Extend a cleaner that exists before you write one.",
                    "Check that nothing has it open, and that a finished result does not live there, before anything is deleted.",
                    "A folder marked to keep (`.reap-keep`) stays. Ask its owner whether all of it still needs the mark, or only one part."],
            "limit": ["What must stay and for whom, by folder."]},
        "*": {
            "look": ["The largest folders below, and the copies that `stalls shared` lists."],
            "measure": ["`du -sh`, and the date of the last change."],
            "try": ["Reuse: hard links or one shared copy. Reduce: compress what is only kept. Recycle: move what is kept but not used to the disk with room. Remove what nobody needs, after its owner agreed."],
            "limit": ["Who needs it, and since when it was last read."]}},
}


def advice(resource, op):
    book = BOOK[resource]
    return book.get(op) or book["*"]
