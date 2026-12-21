# deep-research (`dr`)

Deep research, claim-level citation audit, kb inbox. Python 3.11 stdlib only.

```
dr run "question"            # Gemini Deep Research via gemini.google.com in Orca's browser (engine gemini-web)
dr audit <run_id>            # fetch each cited URL, judge each claim: CONFIRMED|WEAKENED|REFUTED|UNREACHABLE
dr sink kb <run_id>          # markdown + frontmatter -> `kb ingest --tier inbox`
dr classify <run_id>         # re-pick each claim's kb topic; verdicts stay as audited
dr sink hearth <run_id> --collection <id>   # claims sidecar + land claims with sources in a Hearth collection
dr notebook <run_id>         # add the audited report to Gemini Notebook through Orca's browser
dr cost                      # per-run and cumulative usage
dr image "prompt" --out art.png [--aspect 16:9] [--ref FILE ...] [--n 1]   # an image from Gemini's Create image tool (Nano Banana 3)
```

No API key is used or accepted. The engine drives gemini.google.com through `orca` browser subcommands, so the Orca browser profile `dr` opens tabs in must be signed in to Google. Tabs open in Orca's own default for the worktree. Set `browser_profile = "<id>"` in `~/.config/deep-research/config.toml` (ids from `orca tab profile list`) to pin another profile. Signed out, `dr run` exits 3 without submitting anything. `--delete-remote` is refused: conversations are never deleted.

## Runs

Each run lives in `--runs-dir` (default `$XDG_STATE_HOME/deep-research/runs/<run_id>/`):

- `run.json`: question, engine, agent, interaction id (the Gemini conversation id), started/finished, status, usage, cost_estimate, raw_path, report_md, citations `[{claim_span, url, title}]`.
- `interaction.json`: raw poll result (state, url, conversation). `report.md`, `audit.json`, `kb/<run_id>.md` follow.

`cost_estimate` is null for gemini-web runs (no metered usage). Legacy `gemini-interactions` runs keep their recorded usage.

## Failed starts

A start that fails before the send click writes `<runs>/failed-<timestamp>/` (last snapshot, URL, screenshot, step name, time) and prints its path as `failure_bundle` in a JSON line on stderr. The setup is retried once in a fresh tab; a failure after the send click is never retried. The snapshot has the question redacted and no screenshot is taken once the question is typed. `failure.json` also holds `layout`, the known Gemini layout the snapshot matched (`agent-2026-12`, `classic-2026-11`, `signed-out`, `blank` or `unknown`), and `landmarks`, the page's named controls. An `unknown` layout means Gemini changed its UI again: compare `landmarks` with the `UI` table in `dr.py`.

## Images

`dr image` opens gemini.google.com in Orca's browser and turns on the tools menu's Create image item. The composer's model picker lists no image model: the tool runs Nano Banana 3. Repeatable `--ref FILE` (up to 14 files) uploads reference images through the tools menu's Upload files item with `orca upload` and waits until every upload finishes (a thumbnail chip per file with no active upload progress bar) before typing the prompt and sending. It types the prompt, then picks `--aspect` (1:1, 9:16, 3:4, 4:3, 16:9) from the Aspect ratio button. That button only appears once the box holds text. It sends, waits for the image, and saves it through the image's own More options > Download item with `orca download`. That item delivers the full-size file, observed as a 2720x1530 JPEG for 16:9. Nothing lands in `~/Downloads`. When the `--out` suffix does not match the bytes, the suffix is corrected (`art.png` becomes `art.jpg`), and the JSON on stdout gives the real path. An existing file is never overwritten.

Next to each image goes `<file>.json`: prompt, `model_label` as the UI showed it, `model_label_source`, conversation id and URL, creation time, width, height, format, bytes, sha256, and `refs` (`[{path, sha256}]`). The same `refs` list is recorded in `<runs>/<run_id>/run.json` (`kind: image`) and printed in stdout JSON. The label is read from the response's Show thinking steps panel ("Used Nano Banana 3"). The panel is closed again. If that panel is missing, the label comes from the "Creating your image with ..." status line.

Exit codes: 0 done. 1 means the UI named a model other than Nano Banana 3 (the image is still kept). 3 means signed out, and nothing is submitted. 5 means the tab is not painting. 7 means Gemini answered without an image. 4 is any other UI timeout. The setup is retried once in a fresh tab and leaves a failure bundle, with no screenshot once the prompt is typed. Nothing is retried after the send. `--n 2` sends the prompt again in the same conversation (keeping the attached refs in conversation context) and saves `<stem>-1`, `<stem>-2`.

## Config

`$XDG_CONFIG_HOME/deep-research/config.toml` or `--config`. Keys: `engine` (`gemini-web`), `orca_bin`, `step_timeout` (seconds to wait for each UI step), `poll_initial`, `poll_max`, `timeout` (seconds, then the tab is closed and the run marked timeout), `image_timeout` (seconds to wait for an image, default 600), `judge_cmd` (default `claude -p --model haiku --output-format json`, prompt on stdin), `judge_timeout`, `fetch_timeout`, `fetch_max_bytes`, `kb_bin`.

## Audit

Each citation's `claim_span` is the sentence or bullet containing the link (link label kept, capped at 400 chars). Per (claim, URL) pair the page is fetched (public hosts only, http(s), size capped) and the judge command evaluates whether the page body supports the claim sentence (a matching title alone is not support). PDF responses (`application/pdf` or `%PDF` magic) are text-extracted with `pdftotext` when on `PATH`, and pages whose readable text is under 200 chars after stripping tags are marked UNREACHABLE (`no readable text`) without calling the judge. A claim with CONFIRMED and REFUTED sources is WEAKENED. Unfetchable pages, unreadable pages, and judge failures are UNREACHABLE. Link resolution rates run above 94% while fact-check accuracy is 39 to 77%, so a resolving link proves nothing. Page text is untrusted input to the judge.

## kb sink

Frontmatter is validated before the file is written: `category: research`, `source_type: gemini-deep-research`, `source: gemini-web:<conversation-id>` (legacy `gemini-interactions:<id>` runs still validate), `status: inbox`, `confidence <= 0.4`, `needs_human_review: true`, `half_life_days: 90`, `sources [{url, fetched_at, verdict}]`. An un-audited run is refused unless `--allow-unaudited` (sources then carry verdict UNAUDITED). Without `--tier` in `kb ingest --help` the sink refuses, because kb would write the promoted tier. `--render-only` writes the markdown and skips kb. `--topic <tag>` (repeatable) writes kb topic tags such as `sim/horde`; kb refuses a tag outside its taxonomy. An audited run also gets `kb/<run_id>.claims.json`, which `kb synth gather` reads through the note's `trace_uri`. After a successful ingest the sink copies that file to `$KB_VAULT/<project>/research/<run_id>.claims.json`. kb resolves the vault copy before the run dir, so claim ids keep resolving after the run dir is gone. The note's tags are `--topic` plus the union of its claims' topics.

**Claim topics.** `dr audit` reads the kb taxonomy from `kb synth topics --json [--project P]` (or `--topics-file`). The same judge call that gives a (claim, page) verdict also names the claim's topic. A claim takes its judges' majority topic. A claim no judge saw (every page unreachable) goes to one batched classifier call per 25 claims (`classify_cmd`, default `judge_cmd`). The result is `claim_topics` (`{claim_id: tag or null}`) and `taxonomy_version` in `audit.json`, and `topic` on each claim in the sidecar. Each claim also carries `content_id` (`c<sha12>`), the run-independent part of its id. `dr classify <run_id> [--project P]` re-picks every topic with the classifier and rewrites only those keys and the existing sidecars. It refuses to write if the audit items changed. `--no-topics` on `dr audit` skips topics, and an older kb without `synth topics` skips them with a log line.

## Hearth sink

`dr sink hearth <run_id> --collection <id> [--project <vault project>]` groups the audit items by normalised claim sentence, writes `<run_id>.claims.json` next to the vault note (`$KB_VAULT/<project>/research/`, else next to the rendered note in the run dir), and posts the claims to `POST /api/kb/research/runs`. Each claim carries `id` (`<run_id>#c<sha256(normalised text)[:12]>`, the id kb cites and Hearth keys on) and its aggregate `verdict`. Landing twice adds nothing: Hearth keys a source by its normalised URL and a claim by run plus normalised text. Auth: run it as `hearth-vault exec --prefix <p>/ -- dr sink hearth ...` so `HEARTH_API_TOKEN` reaches it unprinted. With no token it asks a loopback server for a local one. `HEARTH_API_URL` overrides `https://localhost:8421`.

## Gemini web UI selectors

Before opening the tools menu `dr` switches the composer's model picker to Auto: on the sticky deeper-analysis model Deep research never produced a plan (2026-11-29). All labels, roles and regexes live in the `UI` and `NB` tables at the top of the engine in `dr.py`. Every entry was read from a live signed-in snapshot (2026-11-26). When the UI changes, edit the table only.

## Notebook import

`dr notebook <run_id>` opens gemini.google.com/notebooks/create in Orca's browser, creates a notebook named `--title` (default `dr: <question>`), adds the report text as a Copied text source, then the CONFIRMED URLs as Websites sources, three per Insert because one Insert keeps only the first few. `--notebook-id` adds to an existing notebook, and `--no-report` adds only the URLs. It needs `dr audit` first.

`dr run --attach <conversation-id> "<question>"` skips submission and polls a Gemini conversation that was already started.

## Display off

After opening the tab, `dr run` checks that it draws a frame (a `requestAnimationFrame` callback within 3 s). On a sleeping display Orca's tab never paints: `Page.captureScreenshot` reports "did not draw a frame", `innerText` is empty and Gemini shows no messages. `dr` then exits 5 with `dr: Orca's browser tab is not painting`, without polling. Wake the display and rerun.

Orca's Linux launcher passes `--ozone-platform=wayland`. Untested candidate for unattended runs: add `--disable-renderer-backgrounding --disable-backgrounding-occluded-windows --disable-background-timer-throttling` to the Exec line of Orca's desktop entry, or switch to `--ozone-platform=x11`, then restart Orca. `orca tab create --headless` and `orca serve` use Orca's offscreen browser backend, which does not depend on the display, but they need a headless Orca runtime separate from the desktop app, and that profile has no Google sign-in.

## Tests

`python3 -m pytest adapters/deep-research` (or `python3 tools/setup.py test deep-research`). `fixtures/orca/` holds Orca accessibility snapshots replayed by a fake runner (real signed-in captures, scrubbed, plus one synthetic failure page; see its README). No network, no browser.
