#!/usr/bin/env python3
"""needs-you: one cross-project queue of what agent sessions need from the operator.

The operator stops reading full turn output. Every Claude Code turn ends with a
'Needs you' block; this script is both the Stop hook that harvests it and the CLI
that reads the queue.

  needs_you.py hook          Stop hook (stdin = hook JSON). Upserts an errand
                             decision (ny-<session_id>) in Hearth, publishes
                             agent.attention.v1, and blocks the stop ONCE if a
                             turn that used tools ended without the block.
  needs_you.py [list]        Open errand decisions from Hearth (offline cache
                             fallback). --all includes settled entries.
  needs_you.py ack <n|all|session-id|decision-id> [--via SURFACE] [--answer TEXT]...
                             Settle entry n (from list), a session's entry, or
                             every entry via POST /api/decisions/{id}/respond
                             (done: true, via: terminal). Each --answer sends
                             text; if hearth does not take the answer, exit 3
                             and the ask stays open.
  needs_you.py migrate [--dry-run]
                             One-time migration: post open local session files
                             (<= 7 days old) as errand decisions and withdraw
                             local entries older than 7 days.
  needs_you.py --json        Raw open entries.
  needs_you.py bind          SessionStart hook (stdin = hook JSON): record which
                             terminal this session runs in. The Stop hook does the
                             same every turn.
  needs_you.py name [slug]   Name this session (CLAUDE_CODE_SESSION_ID) with a short
                             slug that phone, Slack and Orca show instead of a uuid.
                             No slug: print the current name.

Cache: one file per session under $NEEDS_YOU_HOME (default
~/.local/state/needs-you/sessions/), used as an offline cache and pruned once
its decision settles.
Headless runs (CLAUDE_CODE_ENTRYPOINT=sdk-*, i.e. `claude -p` and the Agent SDK)
are skipped: their output is parsed by scripts, and no human reads the turn.
Kill switch: NEEDS_YOU_DISABLE=1.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("NEEDS_YOU_HOME", Path.home() / ".local/state/needs-you"))
SESSIONS = HOME / "sessions"
NAMES = HOME / "names"
# Session -> terminal bindings, read by hearth-api to route answers (it cannot read
# /proc/<pid>/environ from its ProtectHome sandbox; the session can write its own).
BINDINGS = Path(os.environ.get("HEARTH_BINDINGS_DIR",
                               Path.home() / ".local/state/hearth/session-bindings"))
SLUG_MAX = 32
HOOK_TIMEOUT = 0.2
CLI_TIMEOUT = 2.0
MEDIA_UPLOAD_TIMEOUT = 15.0
LOOKUP_TIMEOUT = 1.5  # one read of the whole decision list, longer than a single row takes
LATEST_KEEP_S = MEDIA_UPLOAD_TIMEOUT + 3600  # no uploader that could read it lives longer
MIGRATE_MAX_AGE_DAYS = 7.0

HEADER_RE = re.compile(
    r"^\s*(?:#+\s*)?\**\s*needs\s+you\s*(?:\*\*)?\s*(?:\([^)]{0,120}\))?\s*(?:\*\*\s*:|:\s*\*\*|:)\s*(.*)$",
    re.I,
)
BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)$")
STRETCH_RE = re.compile(r"\{\{([^{}|]*)\|([^{}]*)\}\}")
NOTHING_RE = re.compile(r"^(nothing|none|n/a|—)(\W|$)", re.I)
TRAILING_LINK_RE = re.compile(r" <hearth://[^\s<>]+>$")
INLINE_LINK_RE = re.compile(r"<?(hearth://[^\s<>)\]]+)>?")
DECISION_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])"
    r"((?:dec-[A-Za-z0-9][A-Za-z0-9_-]*|src-[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*))"
    r"(?![A-Za-z0-9_/-])"
)
DECISION_LINK_RE = re.compile(r"hearth://decisions/(?!ny-)[^\s<>]+", re.I)
# A card's viewer_url. Its id need not start with dec- or src-.
VIEWER_LINK_RE = re.compile(
    r"https?://[^\s<>()\[\]]*[?&]decision=(?!ny-)([A-Za-z0-9][A-Za-z0-9_.%-]*)", re.I)
APP_LINK_ID_RE = re.compile(r"hearth://decisions/([A-Za-z0-9][A-Za-z0-9_.%-]*)", re.I)
# The shape Hearth itself assigns. It stays an id when its card is older than the list.
ASSIGNED_ID_RE = re.compile(r"dec-[0-9a-f]{32}")
# A closed code fence. What it quotes is an example, not this turn's block.
FENCE_RE = re.compile(
    r"^[ \t]*(?P<fence>(?P<c>[`~])(?P=c){2,})[^`\n]*$.*?^[ \t]*(?P=fence)(?P=c)*[ \t]*$",
    re.M | re.S)
# Words joined as every card id is. A block without one is not worth a lookup.
ID_SHAPED_RE = re.compile(r"[A-Za-z0-9][-_][A-Za-z0-9]")
LOOKUP_WARNING = ("needs-you: Hearth did not answer, so only dec- and src- ids were "
                  "checked for links")
_MD_APP_LINK_RE = re.compile(r"\[([^\]\n]*)\]\((hearth://[^\s()<>]+)\)")
PROSE_PATH_RE = re.compile(r"hearth\s*(?:→|->)", re.I)
PROSE_PATH_HINT = ("needs-you: name the exact tap path or file a decision; "
                   "project slugs are not screens")

MAX_DECISION_MEDIA = 8
_MY_PICK_RE = re.compile(r"\(\s*my\s+pick\b", re.I)
_QUOTED_TOKEN = (
    r"""(?:"[^"\n]{1,40}"|(?<!\w)'[^'\n]{1,40}'(?!\w)|\u201c[^\u201d\n]{1,40}\u201d)"""
)
_REPLY_TOKEN = (
    r"""(?:"[^"\n]{1,20}"|(?<!\w)'[^'\n]{1,20}'(?!\w)|`[A-Za-z0-9_-]{1,12}`|\u201c[^\u201d\n]{1,20}\u201d|(?-i:\b[A-Z][A-Z0-9]{0,2}\b))"""
)
_REPLY_OR_RE = re.compile(
    rf"\breply\s+{_REPLY_TOKEN}[^.!?\n]{{0,120}}\bor\s+(?:reply\s+)?{_REPLY_TOKEN}",
    re.I,
)
_PICK_OR_RE = re.compile(
    rf"\b(?:pick|choose)\s+{_QUOTED_TOKEN}[^.!?\n]{{0,80}}\bor\b[^.!?\n]{{0,80}}{_QUOTED_TOKEN}",
    re.I,
)
_QUOTED_OR_RE = re.compile(
    rf"{_QUOTED_TOKEN}[^.!?\n]{{0,80}}\bor\b[^.!?\n]{{0,80}}{_QUOTED_TOKEN}",
    re.I,
)
_LOCAL_MEDIA_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/~-])"
    r"(?:file://)?"
    r"((?:(?:/|~/|\.\.?/|[A-Za-z0-9._-]+/)[^\s\"'`<>()\[\]{}|,;]*?|[A-Za-z0-9._-]+)"
    r"\.(?:png|jpe?g|webp|gif|mp4))"
    r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
    re.I,
)
_MEDIA_URI_RE = re.compile(r"^(?:hearth-media://[0-9a-f]{64}|https://\S+)$")

BLOCK_REASON = (
    "This turn used tools but the reply has no 'Needs you' block. End the reply with "
    "'**Needs you:**' followed by one bullet per decision or action only the user can "
    "take, or '**Needs you:** nothing'. Keep it outside any {{stretch}}. Do not redo "
    "the work or repeat the summary; add the block only."
)
CHOICE_BLOCK_REASON = (
    "This Needs-you item asks for a choice, so post it as a choice card with "
    "`hearth-ask post --part ... --part-media PART=<local image path>` "
    "(hearth-ask uploads local files). Then write the card's title in the "
    "'**Needs you:**' block as a markdown link to its `viewer_url` "
    "(`hearth-ask get <id>` returns it), never a bare decision id."
)
DECISION_BLOCK_REASON = (
    "This Needs-you item asks for a ruling in prose, so the phone queue shows it with "
    "no buttons. Post it with `hearth-ask post` as a card with options and your "
    "recommendation, or as a question card. Then write the card's title in the "
    "'**Needs you:**' block as a markdown link to its `viewer_url` "
    "(`hearth-ask get <id>` returns it), never a bare id. An action only the user "
    "can do stays as plain text."
)
LINK_BLOCK_REASON = (
    "This Needs-you item names a decision by id, and a phone terminal cannot open an "
    "id. In the '**Needs you:**' block write the card's title as a markdown link to "
    "its `viewer_url` (`hearth-ask get <id>` returns both):"
)


def unstretch(text: str) -> str:
    """Resolve cc-stretch {{short|long}} markup to its long form, innermost first."""
    prev = None
    while prev != text:
        prev, text = text, STRETCH_RE.sub(r"\2", text)
    return text


def link_item(item: str) -> str:
    """C5: an item ends with ` <hearth://...>`. An inline hearth:// URL moves to the
    end; a bare decision id (dec-/src-) gets /decisions/{id}. Prose is left alone."""
    if TRAILING_LINK_RE.search(item):
        return item
    item = _MD_APP_LINK_RE.sub(r"\1 \2", item)  # or moving the URL would leave "[title]()"
    m = INLINE_LINK_RE.search(item)
    if m:
        url = m.group(1).rstrip(".,;:")
        rest = INLINE_LINK_RE.sub("", item)
        rest = re.sub(r"\s{2,}", " ", rest).strip()
        return f"{rest} <{url}>"
    m = DECISION_ID_RE.search(item)
    if m:
        return f"{item} <hearth://decisions/{m.group(1).rstrip('-_')}>"
    return item


def has_decision_id(item: str) -> bool:
    """True when an item names a Hearth decision: a dec-/src- id, a hearth://decisions/
    link or a card's viewer link."""
    return bool(DECISION_ID_RE.search(item) or DECISION_LINK_RE.search(item)
                or VIEWER_LINK_RE.search(item))


def app_link_ids(item: str) -> list[str]:
    return [urllib.parse.unquote(m.group(1).rstrip(".")) for m in APP_LINK_ID_RE.finditer(item)]


def named_ids(item: str, cards: dict[str, dict] | None) -> list[str]:
    """The decision ids a bullet writes out or app-links. When Hearth answered, only
    ids it holds or assigns count. When it did not, any dec-/src- shape does."""
    prose = _URL_RE.sub(" ", item)
    app = app_link_ids(item)
    refs = [m.group(1).rstrip("-_") for m in DECISION_ID_RE.finditer(prose)]
    refs += [r for r in app if DECISION_ID_RE.fullmatch(r)]
    if cards is not None:
        refs = [r for r in refs if r in cards or ASSIGNED_ID_RE.fullmatch(r)]
        refs += [
            ref for ref in cards
            if ref in app or ref in prose
            and re.search(rf"(?<![A-Za-z0-9_/-]){re.escape(ref)}(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])", prose)
        ]
    return [r for r in dict.fromkeys(refs) if not r.startswith("ny-")]


def unlinked_ids(item: str, cards: dict[str, dict] | None) -> list[str]:
    """The ids a bullet names without their card's viewer link. No other URL that
    happens to hold the id opens the card, and neither does an app link."""
    urls = _URL_RE.findall(item)
    linked = {urllib.parse.unquote(m.group(1).rstrip(".")) for m in VIEWER_LINK_RE.finditer(item)}
    out = []
    for ref in named_ids(item, cards):
        viewer = ((cards or {}).get(ref) or {}).get("viewer_url")
        if ref not in linked and viewer not in urls:
            out.append(ref)
    return out


def is_choice_shaped(item: str) -> bool:
    """True when a Needs-you bullet offers two or more quoted reply tokens or options."""
    return bool(
        _MY_PICK_RE.search(item)
        or _REPLY_OR_RE.search(item)
        or _PICK_OR_RE.search(item)
        or _QUOTED_OR_RE.search(item)
    )


_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
_URL_RE = re.compile(r"(?:https?|hearth|file)://[^\s<>)\]]+", re.I)
_DECISION_LEAD_RE = re.compile(
    r"^\W*(?:decide|ratify|rule\s+on|pick(?!\s+up\b)|choose|"
    r"tell\s+me\s+whether|should\s+(?:i|we)|whether|which|"
    r"(?:do|does|did|would|will|can|could)\s+(?:you|we)|"
    r"(?:ok|okay)\s+to|confirm\s+(?:that|whether|if))\b",
    re.I,
)
_AWAITS_RULING_RE = re.compile(r"\bawaits?\s+(?:a|an|your)\s+(?:ruling|decision)\b", re.I)
_VERDICT_OR_RE = re.compile(
    r"^\W*(?:accept|approve|merge)\b(?:[^.!?\n]|\.(?=\S))*\bor\b", re.I)
_ASKS_ANSWER_RE = re.compile(
    r"\b(?:(?:say|tell\s+me|let\s+me\s+know)\s+(?:which|whether|if|what)|"
    r"needs?\s+(?:a|your)\s+(?:call|ruling|decision|answer|verdict)|"
    r"i\s+recommend)\b",
    re.I,
)


def is_decision_shaped(item: str) -> bool:
    """True when a Needs-you bullet asks the owner to rule on something: a choice,
    a question, or a decision verb. URLs and code spans are ignored, so a query
    string or an inline token never counts as a question."""
    if is_choice_shaped(item):
        return True
    text = _URL_RE.sub(" ", _CODE_SPAN_RE.sub(" ", item)).replace("*", "")
    return bool(
        "?" in text
        or _DECISION_LEAD_RE.search(text)
        or _AWAITS_RULING_RE.search(text)
        or _VERDICT_OR_RE.search(text)
        or _ASKS_ANSWER_RE.search(text)
    )


_TICKED_ID_RE = re.compile(r"`([A-Za-z0-9][A-Za-z0-9_.-]*-[A-Za-z0-9_.-]+)`")
MAX_LINK_LINES = 6


def decision_refs(item: str) -> list[str]:
    """Decision ids an item names: dec-/src- ids, hearth://decisions/ links, and
    backticked hyphenated tokens (`growth-gap-adc1d857`). ny- ids are excluded."""
    refs = [m.group(1).rstrip("-_") for m in DECISION_ID_RE.finditer(item)]
    refs += app_link_ids(item)
    refs += [urllib.parse.unquote(m.group(1).rstrip(".")) for m in VIEWER_LINK_RE.finditer(item)]
    refs += _TICKED_ID_RE.findall(item)
    out: list[str] = []
    for r in refs:
        if r and not r.startswith("ny-") and r not in out:
            out.append(r)
    return out


def fetch_cards(client) -> dict[str, dict] | None:
    """Hearth's recent decisions by id, in one request; None when it cannot say."""
    st, body = client.get("/api/decisions")
    rows = body.get("decisions") if st == 200 and isinstance(body, dict) else None
    if not isinstance(rows, list):
        return None
    return {str(r["decision_id"]): r for r in rows
            if isinstance(r, dict) and r.get("decision_id")}


def link_reason(refs: list[str], cards: dict[str, dict] | None) -> str:
    """The link block reason, with the line to paste for each bare id."""
    lines = []
    for ref in refs[:MAX_LINK_LINES]:
        row = (cards or {}).get(ref) or {}
        title = " ".join(str(row.get("title") or "").replace("[", "(").replace("]", ")").split())
        url = str(row.get("viewer_url") or "")
        if title and url.startswith(("https://", "http://")):
            lines.append(f"- [{title}]({url})")
        else:
            lines.append(f"- [<card title>](<viewer_url of {ref}>)")
    return "\n".join([LINK_BLOCK_REASON, *lines])


def drop_pointer_items(items: list[str], cards: dict[str, dict] | None) -> list[str]:
    """Drop items that only point at decisions already pending in Hearth. Those
    decisions are their own cards in the queue, so an errand that names them is a
    second card with no buttons. An item stays unless every id it names resolves to
    a pending decision."""
    kept: list[str] = []
    for item in items:
        refs = decision_refs(item)
        if not refs or any(((cards or {}).get(r) or {}).get("status") != "pending" for r in refs):
            kept.append(item)
    return kept


def collect_local_media_paths(items: list[str], reply: str, cwd: str) -> list[str]:
    """Collect up to MAX_DECISION_MEDIA existing local media file paths from bullets and reply."""
    base = Path(cwd) if cwd else Path.cwd()
    seen: set[str] = set()
    paths: list[str] = []
    for text in (*items, unstretch(reply)):
        if not text:
            continue
        for m in _LOCAL_MEDIA_PATH_RE.finditer(text):
            raw = m.group(1)
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = base / p
            try:
                resolved = str(p.resolve())
                if resolved in seen or not p.is_file():
                    continue
            except OSError:
                continue
            seen.add(resolved)
            paths.append(resolved)
            if len(paths) >= MAX_DECISION_MEDIA:
                return paths
    return paths


def upload_local_media(paths: list[str], timeout: float) -> tuple[list[str], str | None]:
    """Upload local media files via `hearth-ask media`. Returns (uris, error_reason)."""
    if not paths:
        return [], None
    binary = shutil.which("hearth-ask")
    if not binary:
        return [], "hearth-ask not found on PATH"
    try:
        proc = subprocess.run(
            [binary, "media", *paths[:MAX_DECISION_MEDIA]],
            capture_output=True,
            text=True,
            timeout=max(0.01, timeout),
        )
    except subprocess.TimeoutExpired:
        return [], f"hearth-ask media timed out after {timeout:.2f}s"
    except OSError as exc:
        return [], f"hearth-ask media failed to start: {exc}"
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = lines[-1][:120] if lines else ""
        suffix = f": {tail}" if tail else ""
        return [], f"hearth-ask media exited {proc.returncode}{suffix}"
    try:
        parsed = json.loads(proc.stdout or "")
    except ValueError:
        return [], "hearth-ask media returned invalid JSON"
    rows = parsed.get("media") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        return [], "hearth-ask media returned invalid payload"
    uris: list[str] = []
    seen: set[str] = set()
    for row in rows:
        uri = row.get("uri") if isinstance(row, dict) else None
        if isinstance(uri, str) and _MEDIA_URI_RE.match(uri) and uri not in seen:
            seen.add(uri)
            uris.append(uri)
            if len(uris) >= MAX_DECISION_MEDIA:
                break
    if not uris:
        return [], "hearth-ask media returned no valid URIs"
    return uris, None


def spawn_media_upload(session_id: str) -> subprocess.Popen | None:
    """Upload pending local media in a detached child so the Stop hook keeps its full budget."""
    env = {**os.environ, "NEEDS_YOU_HOME": str(HOME)}
    try:
        return subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "upload-media", session_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except OSError:
        return None


def cmd_upload_media(session_id: str, timeout: float = MEDIA_UPLOAD_TIMEOUT) -> int:
    """Detached worker: upload pending_media via `hearth-ask media` and re-post ny-<sid>."""
    path = SESSIONS / f"{session_id}.json"
    try:
        entry = json.loads(path.read_text())
    except (OSError, ValueError):
        return 0
    pending = [p for p in (entry.get("pending_media") or []) if isinstance(p, str) and p]
    if not pending or not entry.get("items") or entry.get("acked"):
        return 0
    ts = entry.get("ts")
    media_uris, media_error = upload_local_media(pending, timeout=timeout)
    with card_lock():
        _post_media(session_id, ts, media_uris, media_error)
    return 0


def _post_media(session_id: str, ts: float | None, media_uris: list[str], media_error: str | None) -> None:
    path = SESSIONS / f"{session_id}.json"
    try:
        current = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if current.get("ts") != ts or not current.get("items") or current.get("acked"):
        return
    if not current.get("pending_media"):  # another uploader already finished this turn
        return
    if current.get("synced"):  # answered or dismissed on another surface: do not reopen it
        did = urllib.parse.quote(decision_id_for(session_id), safe="")
        st, row = _HearthClient(timeout=CLI_TIMEOUT).get(f"/api/decisions/{did}")
        status = row.get("status") if st == 200 and isinstance(row, dict) else None
        if status != "pending":  # unconfirmed is not pending: a post could reopen the card
            if status and (read_latest(session_id) or current).get("ts") == ts:
                prune_entry(session_id)
            return
    if (read_latest(session_id) or current).get("ts") != ts:
        return
    updated = {k: v for k, v in current.items() if k != "pending_media"}
    if media_uris:
        updated["media"] = media_uris
        updated.pop("media_error", None)
    elif media_error:
        updated["media_error"] = media_error
    posted = sync_entry_to_hearth(updated, timeout=CLI_TIMEOUT, queue=False)
    if posted != "synced":
        # Hearth was not overwritten, so nothing is put back. A card it already has is not
        # queued, because a replay could reopen it. One it never got keeps its media.
        if (posted != "fallback_kind" and not current.get("synced")
                and (read_latest(session_id) or current).get("ts") == ts):
            write_entry({**updated, "decision_id": decision_id_for(session_id),
                         "synced": False, "pending_sync": True})
        return
    # A later turn or an ack can land while that post is in flight, and the post then
    # overwrote it, in Hearth and in the cache. Put the newer state back.
    while (latest := read_latest(session_id)) and latest.get("ts") != ts:
        ts = latest.get("ts")
        status = sync_entry_to_hearth(latest, timeout=CLI_TIMEOUT)
        if status != "fallback_kind" and latest.get("items") and latest.get("pending_media"):
            spawn_media_upload(session_id)


def prose_path_hint(session_id: str, items: list[str]) -> None:
    """Once per session, stderr only: an item says 'Hearth -> ...' with no link."""
    if not any(PROSE_PATH_RE.search(i) and "hearth://" not in i for i in items):
        return
    marker = HOME / "hinted" / session_id
    if marker.exists():
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1")
    except OSError:
        pass
    print(PROSE_PATH_HINT, file=sys.stderr)


def extract(reply: str) -> list[str] | None:
    """Items from the LAST 'Needs you' block; [] for 'nothing'; None if absent."""
    items = bullets(reply)
    return None if items is None else [link_item(i) for i in items]


def bullets(reply: str) -> list[str] | None:
    """The block's items as written, before link_item adds links of its own."""
    lines = FENCE_RE.sub("```", unstretch(reply)).splitlines()
    start = None
    for i, line in enumerate(lines):
        if HEADER_RE.match(line):
            start = i
    if start is None:
        return None
    rest = HEADER_RE.match(lines[start]).group(1).strip().strip("*").strip()
    items: list[str] = []
    if rest and not NOTHING_RE.match(rest):
        items.append(rest)
    for line in lines[start + 1:]:
        m = BULLET_RE.match(line)
        if m:
            items.append(m.group(1).strip())
        elif line.strip():
            break
    return [i for i in items if not NOTHING_RE.match(i)]


CACHE_TAIL_BYTES = 1 << 20


def cache_from_transcript(path: str) -> dict | None:
    """Prompt-cache state after the last model call: when it goes cold, and how much
    context a reply after that point re-reads at full price.

    TTL comes from the call's own cache writes (ephemeral_1h vs ephemeral_5m);
    a call that only read the cache inherits the TTL of the nearest earlier write.
    """
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - CACHE_TAIL_BYTES))
            raw = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    last = None
    ttl = 0
    for line in reversed(raw):
        if '"usage"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        usage = (e.get("message") or {}).get("usage")
        if e.get("type") != "assistant" or not isinstance(usage, dict):
            continue
        if last is None:
            last = (e, usage)
        writes = usage.get("cache_creation") or {}
        if writes.get("ephemeral_1h_input_tokens"):
            ttl = 3600
        elif writes.get("ephemeral_5m_input_tokens"):
            ttl = 300
        if ttl:
            break
    if last is None:
        return None
    e, usage = last
    try:
        at = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError):
        return None
    ttl = ttl or 300
    context = sum(int(usage.get(k) or 0) for k in
                  ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return {
        "last_call_at": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ttl_s": ttl,
        "warm_until": datetime.fromtimestamp(at + ttl, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "context_tokens": context,
        "model": (e.get("message") or {}).get("model") or "",
    }


def lines_from_end(path: str, block: int = 1 << 20):
    """The lines of a file, the last one first. A transcript can hold gigabytes, and the
    last turn stands in its end, so only as much is read as the caller takes."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        left = f.seek(0, os.SEEK_END)
        pieces: list[bytes] = []  # of the line whose start is not read yet, the last piece first
        while left:
            step = min(block, left)
            left -= step
            f.seek(left)
            first, *rest = f.read(step).split(b"\n")
            if rest:
                yield b"".join([rest.pop(), *reversed(pieces)]).decode(errors="replace")
                pieces = []
                while rest:
                    yield rest.pop().decode(errors="replace")
            pieces.append(first)
        yield b"".join(reversed(pieces)).decode(errors="replace")


def turn_from_transcript(path: str) -> tuple[str, bool, str]:
    """(final reply, whether this turn used tools, id of the prompt that opened it)."""
    entries = []
    turn_id = ""
    for line in lines_from_end(path):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("type")
        content = (e.get("message") or {}).get("content")
        if kind == "user":
            if isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content
            ):
                entries.append(e)
                continue
            turn_id = e.get("uuid") or e.get("timestamp") or ""
            break  # a real prompt: start of this turn
        if kind == "assistant":
            entries.append(e)
    entries.reverse()
    used_tools = False
    texts: list[str] = []
    for e in entries:
        content = (e.get("message") or {}).get("content")
        if not isinstance(content, list) or e.get("type") != "assistant":
            continue
        for c in content:
            if c.get("type") == "tool_use":
                used_tools = True
                texts = []  # only text after the last tool call is the reply
            elif c.get("type") == "text":
                texts.append(c.get("text", ""))
    return "\n".join(texts), used_tools, turn_id


GOAL_LOOP_AT = 3
GOAL_FEEDBACK_RE = re.compile(r"^Stop hook feedback:\s*\n?\[")


def _prompt_text(content) -> str | None:
    """The text of a real prompt, or None for a tool_result carrier."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return None


def goal_loop_streak(path: str) -> int:
    """How many turns at the end of the transcript were opened by the /goal checker
    ("Stop hook feedback: [<condition>]: Not satisfied", with a goal_status attachment
    that is not met) and made no tool call. A turn opened by anything else, or one
    that used a tool, ends the streak."""
    streak = 0
    goal = False
    for line in lines_from_end(path):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("type")
        content = (e.get("message") or {}).get("content")
        if kind == "user":
            txt = _prompt_text(content)
            if txt is None:
                continue
            if not (goal and GOAL_FEEDBACK_RE.match(txt)):
                break
            streak += 1
            goal = False
        elif kind == "attachment":
            att = e.get("attachment") or {}
            goal = goal or (att.get("type") == "goal_status" and att.get("met") is False)
        elif kind == "assistant" and isinstance(content, list) and any(
            isinstance(c, dict) and c.get("type") == "tool_use" for c in content
        ):
            break
    return streak


GOAL_LOOP_ITEM = ("Goal checker is looping: {n} re-opens in a row with no tool call. "
                  "The session is stopped. Clear or pause the goal, or give it the next step.")


def project_of(cwd: str) -> str:
    try:
        common = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        common = ""
    if common:
        p = Path(common)
        return (p.parent if p.name == ".git" else p).name
    return Path(cwd).name or "unknown"


def log(decision: str, data: dict, **extra) -> None:
    """One line per hook run, so a miss can be told apart from a hook that never ran."""
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.time(), "decision": decision,
               "session_id": data.get("session_id", ""), "cwd": data.get("cwd", ""), **extra}
        with open(HOME / "hook.log", "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def already_blocked(session_id: str, turn_id: str) -> bool:
    """Block at most once per turn, by our own record.

    stop_hook_active is NOT used: Claude Code sets it when ANY Stop hook blocked
    earlier (claim-gate, idle-stop-check), which let the final reply skip this check.
    """
    marker = SESSIONS / f"{session_id}.blocked"
    try:
        if marker.read_text() == turn_id:
            return True
    except OSError:
        pass
    SESSIONS.mkdir(parents=True, exist_ok=True)
    marker.write_text(turn_id)
    return False


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:SLUG_MAX].rstrip("-")


def default_name(cwd: str) -> str:
    """A worktree's directory name is already a chosen label; agent-<hex> ones are not."""
    p = Path(cwd)
    if "worktrees" not in p.parts[:-1]:
        return ""
    base = p.name
    if re.fullmatch(r"agent-[0-9a-f]{6,}", base):
        return ""
    return slugify(base)


def name_of(session_id: str, cwd: str) -> str:
    try:
        chosen = (NAMES / session_id).read_text().strip()
    except OSError:
        chosen = ""
    return chosen or default_name(cwd)


def bind(session_id: str, cwd: str, turn: str = "", transcript: str = "") -> None:
    """Write {session_id, orca_terminal, tmux_pane, cwd, pid} for this session.

    `turn` is "busy" (UserPromptSubmit) or "idle" (SessionStart, a Stop that
    lets the turn end), stamped `turn_ts`, so hearth knows a session can take
    a message now instead of guessing from transcript mtime. "" keeps the
    recorded turn state.
    """
    if not session_id:
        return
    rec = {
        "session_id": session_id,
        "orca_terminal": os.environ.get("ORCA_TERMINAL_HANDLE", ""),
        "tmux_pane": os.environ.get("TMUX_PANE", ""),
        "cwd": cwd,
        "pid": int(os.environ.get("CLAUDE_PID") or os.getppid()),
        "ts": time.time(),
    }
    if not (rec["orca_terminal"] or rec["tmux_pane"]):
        return
    path = BINDINGS / f"{session_id}.json"
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = {}
    for k in ("turn", "turn_ts", "transcript"):
        if k in old:
            rec[k] = old[k]
    if transcript:
        rec["transcript"] = transcript
    if turn:
        rec["turn"] = turn
        rec["turn_ts"] = rec["ts"]
    if old and old | {"ts": rec["ts"]} == rec:
        return  # unchanged: no write
    try:
        BINDINGS.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=BINDINGS, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    except OSError:
        pass


def write_entry(entry: dict, suffix: str = "json") -> None:
    SESSIONS.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=SESSIONS, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(entry, f)
    os.replace(tmp, SESSIONS / f"{entry['session_id']}.{suffix}")


@contextlib.contextmanager
def card_lock():
    """An ack and the media uploader take turns, so neither posts over the other. The Stop
    hook never takes it: it records its intent with write_latest and does not wait."""
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "cards.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_latest(entry: dict) -> None:
    """What the session's card should now say, written before Hearth is told, so a media
    uploader whose own post is in flight can see that it was overtaken."""
    write_entry(entry, "latest")


def read_latest(session_id: str) -> dict | None:
    try:
        return json.loads((SESSIONS / f"{session_id}.latest").read_text())
    except (OSError, ValueError):
        return None


def prune_entry(session_id: str) -> None:
    if not session_id:
        return
    try:
        (SESSIONS / f"{session_id}.json").unlink()
    except OSError:
        pass


def decision_id_for(session_id: str) -> str:
    return session_id if session_id.startswith("ny-") else f"ny-{session_id}"


def _hearth_bases() -> list[str]:
    env_url = (os.environ.get("HEARTH_API_URL") or "").strip()
    if env_url:
        return [env_url.rstrip("/")]
    return ["http://localhost:8420", "https://localhost:8421"]


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_LOCAL_SSL_CTX: ssl.SSLContext | None = None
_REMOTE_SSL_CTX: ssl.SSLContext | None = None


def _ssl_context_for(url: str) -> ssl.SSLContext:
    """Disable TLS verification only for localhost bases; verify remote hosts."""
    global _LOCAL_SSL_CTX, _REMOTE_SSL_CTX
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in _LOCAL_HOSTS:
        if _LOCAL_SSL_CTX is None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            _LOCAL_SSL_CTX = ctx
        return _LOCAL_SSL_CTX
    if _REMOTE_SSL_CTX is None:
        _REMOTE_SSL_CTX = ssl.create_default_context()
    return _REMOTE_SSL_CTX


def _error_text(body: dict | None) -> str:
    if not isinstance(body, dict):
        return ""
    for key in ("error", "message", "detail"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_kind_unsupported(status: int | None, body: dict | None) -> bool:
    if status not in (400, 422):
        return False
    return bool(re.search(r"\bkind\b", _error_text(body), re.I))


def entry_to_decision_payload(entry: dict) -> dict:
    """Build POST /api/decisions payload for an errand decision (ny-<session_id>)."""
    items = entry.get("items") or []
    summary = (entry.get("summary") or "").strip()
    first = items[0] if items else (summary or "Needs your attention")
    title = (first if len(items) == 1 else (summary or first))[:200]
    say = first[:140]
    if len(items) == 1 and items[0].strip() == title.strip():
        context = summary if summary and summary != title.strip() else ""
    else:
        context = "\n".join(f"- {item}" for item in items)
    metadata: dict = {
        "source": "needs-you",
        "cwd": entry.get("cwd", ""),
        "orca_terminal": entry.get("orca_terminal", ""),
        "name": entry.get("name", ""),
        "summary": entry.get("summary", ""),
        "ts": entry.get("ts"),
    }
    if entry.get("cache"):
        metadata["cache"] = entry["cache"]
    if entry.get("media_error"):
        metadata["media_error"] = str(entry["media_error"])[:200]
    if len(json.dumps(metadata).encode("utf-8")) > 4096:
        metadata.pop("summary", None)
        metadata.pop("cwd", None)
    payload: dict = {
        "decision_id": decision_id_for(entry["session_id"]),
        "project": entry.get("project") or "unknown",
        "session_id": entry["session_id"],
        "kind": "errand",
        "upsert": True,
        "relay_mode": "session_text",
        "title": title,
        "say": say,
        "context": context,
        "audience": "owner",
        "metadata": metadata,
    }
    media = [m for m in (entry.get("media") or []) if isinstance(m, str) and m][:MAX_DECISION_MEDIA]
    if media:
        payload["media"] = media
    return payload


def _parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val:
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


def decision_to_entry(d: dict) -> dict:
    """Convert a Hearth decision JSON row into a needs-you entry dict."""
    did = str(d.get("decision_id") or "")
    sid = str(d.get("session_id") or (did[3:] if did.startswith("ny-") else did))
    meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
    parts = d.get("parts") or []
    items = [p["label"] for p in parts if isinstance(p, dict) and p.get("label")]
    if not items:
        ctx = str(d.get("context") or "").strip()
        summary = str(meta.get("summary") or "").strip()
        if ctx and ctx != summary:
            items = [re.sub(r"^\s*[-*•]\s+", "", line).strip()
                     for line in ctx.splitlines() if line.strip()]
        elif d.get("title"):
            items = [str(d["title"])]
    ts = _parse_ts(d.get("created_at") or meta.get("ts"))
    return {
        "decision_id": did,
        "session_id": sid,
        "project": str(d.get("project") or "unknown"),
        "cwd": str(meta.get("cwd") or ""),
        "items": items,
        "summary": str(meta.get("summary") or d.get("title") or ""),
        "orca_terminal": str(meta.get("orca_terminal") or ""),
        "name": str(meta.get("name") or ""),
        "cache": meta.get("cache"),
        "ts": ts,
        "acked": d.get("status", "pending") != "pending",
        "status": d.get("status", "pending"),
    }


class _HearthClient:
    """Thin stdlib HTTP client for Hearth /api/decisions with a strict deadline."""

    def __init__(self, timeout: float = CLI_TIMEOUT, total_budget: float | None = None):
        self.timeout = timeout
        self.deadline = (time.monotonic() + total_budget) if total_budget is not None else None
        self._base: str | None = None
        self._token: str | None = None

    def _remaining(self) -> float | None:
        if self.deadline is None:
            return self.timeout
        rem = self.deadline - time.monotonic()
        if rem <= 0.005:
            return None
        return min(self.timeout, rem)

    def _raw(self, method: str, url: str, body: dict | None, token: str | None,
             timeout: float) -> tuple[int | None, dict | None]:
        if self.deadline is None:
            return self._exchange(method, url, body, token, timeout)
        # A socket timeout limits one wait, so a server that drips bytes never trips
        # it. Under a budget, give up on the whole exchange.
        done: list[tuple[int | None, dict | None]] = []
        worker = threading.Thread(
            target=lambda: done.append(self._exchange(method, url, body, token, timeout)),
            daemon=True)
        worker.start()
        worker.join(timeout)
        return done[0] if done else (None, None)

    def _exchange(self, method: str, url: str, body: dict | None, token: str | None,
                  timeout: float) -> tuple[int | None, dict | None]:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        ctx = _ssl_context_for(url) if url.startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                raw = r.read()
                try:
                    parsed = json.loads(raw) if raw else {}
                except ValueError:
                    parsed = {}
                return r.status, parsed
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {}
            return exc.code, parsed
        except Exception:
            return None, None

    def _resolve(self) -> tuple[str | None, str | None]:
        if self._base is not None:
            return self._base, self._token
        env_token = (os.environ.get("HEARTH_API_TOKEN") or "").strip()
        for base in _hearth_bases():
            rem = self._remaining()
            if rem is None:
                return None, None
            if env_token:
                self._base, self._token = base, env_token
                return self._base, self._token
            status, parsed = self._raw(
                "POST", base + "/api/auth/local-token", {"subject": "needs-you"}, None, rem,
            )
            if status and 200 <= status < 300 and isinstance(parsed, dict) and parsed.get("access_token"):
                self._base, self._token = base, parsed["access_token"]
                return self._base, self._token
        return None, None

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int | None, dict | None]:
        env_token = (os.environ.get("HEARTH_API_TOKEN") or "").strip()
        if self._base is not None:
            rem = self._remaining()
            if rem is None:
                return None, None
            return self._raw(method, self._base + path, body, self._token, rem)
        bases = _hearth_bases()
        for base in bases:
            rem = self._remaining()
            if rem is None:
                return None, None
            token = env_token
            if not token:
                st, parsed = self._raw(
                    "POST", base + "/api/auth/local-token", {"subject": "needs-you"}, None, rem,
                )
                if not (st and 200 <= st < 300 and isinstance(parsed, dict) and parsed.get("access_token")):
                    continue
                token = parsed["access_token"]
                rem = self._remaining()
                if rem is None:
                    return None, None
            st, parsed = self._raw(method, base + path, body, token, rem)
            if st is None:
                continue
            self._base, self._token = base, token
            return st, parsed
        return None, None

    def get(self, path: str) -> tuple[int | None, dict | None]:
        return self.request("GET", path, None)

    def post(self, path: str, body: dict) -> tuple[int | None, dict | None]:
        return self.request("POST", path, body)


def replay_pending(client: _HearthClient, skip_session: str = "") -> int:
    """Replay cached offline mutations onto Hearth once it is reachable again."""
    if not SESSIONS.is_dir():
        return 0
    replayed = 0
    for f in sorted(SESSIONS.glob("*.json")):
        if client._remaining() is None:
            break
        try:
            e = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not e.get("pending_sync"):
            continue
        sid = e.get("session_id") or f.stem
        if sid == skip_session:
            continue
        did = e.get("decision_id") or decision_id_for(sid)
        if e.get("acked"):
            st, _ = client.post(
                f"/api/decisions/{urllib.parse.quote(did, safe='')}/respond",
                {"done": True, "via": e.get("acked_via") or "terminal"},
            )
            if st is None:
                break
            if (200 <= st < 300) or st in (404, 409):
                prune_entry(sid)
                replayed += 1
        elif e.get("items"):
            st, body = client.post("/api/decisions", entry_to_decision_payload(e))
            if st is None or _is_kind_unsupported(st, body):
                break
            if 200 <= st < 300:
                write_entry({**e, "decision_id": did, "synced": True, "pending_sync": False})
                replayed += 1
            else:
                msg = _error_text(body) or str(body or "")
                print(f"needs-you: hearth rejected replay of {did} (HTTP {st}): {msg}", file=sys.stderr)
        else:
            st, body = client.post(
                f"/api/decisions/{urllib.parse.quote(did, safe='')}/withdraw",
                {"reason": "needs-you: nothing"},
            )
            if st is None or _is_kind_unsupported(st, body):
                break
            if (200 <= st < 300) or st in (404, 409):
                prune_entry(sid)
                replayed += 1
            else:
                msg = _error_text(body) or str(body or "")
                print(f"needs-you: hearth rejected withdraw replay of {did} (HTTP {st}): {msg}", file=sys.stderr)
    return replayed


def sync_entry_to_hearth(entry: dict, timeout: float = HOOK_TIMEOUT, queue: bool = True) -> str:
    """Upsert or withdraw ny-<session_id> in Hearth, updating the local offline cache.
    With queue=False a failed upsert leaves the cache alone."""
    client = _HearthClient(timeout=timeout, total_budget=timeout)
    sid = entry["session_id"]
    did = decision_id_for(sid)
    if entry.get("items"):
        st, body = client.post("/api/decisions", entry_to_decision_payload(entry))
        if st and 200 <= st < 300:
            write_entry({**entry, "decision_id": did, "synced": True, "pending_sync": False})
            replay_pending(client, skip_session=sid)
            return "synced"
        if _is_kind_unsupported(st, body):
            if queue:
                write_entry(entry)
            return "fallback_kind"
        if st is not None:
            msg = _error_text(body) or str(body or "")
            print(f"needs-you: hearth rejected {did} (HTTP {st}): {msg}", file=sys.stderr)
        if queue:
            write_entry({**entry, "decision_id": did, "synced": False, "pending_sync": True})
        return "error_http" if st is not None else "cached_offline"
    st, body = client.post(
        f"/api/decisions/{urllib.parse.quote(did, safe='')}/withdraw",
        {"reason": "needs-you: nothing"},
    )
    if st and ((200 <= st < 300) or st in (404, 409)):
        prune_entry(sid)
        replay_pending(client, skip_session=sid)
        return "withdrawn"
    if _is_kind_unsupported(st, body):
        write_entry(entry)
        return "fallback_kind"
    if st is not None:
        msg = _error_text(body) or str(body or "")
        print(f"needs-you: hearth rejected withdraw of {did} (HTTP {st}): {msg}", file=sys.stderr)
    write_entry({**entry, "decision_id": did, "items": [], "synced": False, "pending_sync": True})
    return "error_http_withdraw" if st is not None else "cached_offline_withdraw"


def publish(entry: dict) -> None:
    payload = {k: entry[k] for k in ("session_id", "project", "cwd", "items", "summary", "orca_terminal")}
    if entry.get("name"):
        payload["name"] = entry["name"]
    if entry.get("cache"):
        payload["cache"] = entry["cache"]
    try:
        subprocess.Popen(
            ["timeout", "2", "nervous", "publish", "agent.attention.v1", json.dumps(payload)],
            cwd=str(Path.home()),  # no project nervous.toml allowlist applies
            env={**os.environ, "NERVOUS_SOURCE": "/claude-code/needs-you"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        pass


def summary_of(reply: str) -> str:
    """First non-empty prose line of the reply, for the phone's one-line 'done' text."""
    for line in unstretch(reply).splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not HEADER_RE.match(line) and not BULLET_RE.match(line):
            return line[:300]
    return ""


def hook(data: dict) -> dict | None:
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        log("skip_headless", data)
        return None
    session_id = (
        data.get("session_id")
        or data.get("conversation_id")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    )
    if not session_id:
        log("skip_no_session", data)
        return None
    transcript = data.get("transcript_path") or ""
    out = turn_end(data, session_id, transcript)
    # Only a Stop that ends the turn makes the session idle; a block continues it.
    busy = bool(out) and out.get("decision") == "block"
    bind(session_id, data.get("cwd") or os.getcwd(), "busy" if busy else "idle", transcript)
    return out


def turn_end(data: dict, session_id: str, transcript: str) -> dict | None:
    reply, used_tools, turn_id = turn_from_transcript(transcript)
    if data.get("last_assistant_message"):
        reply = data["last_assistant_message"]
    items = extract(reply)
    if items is None:
        if not used_tools:
            streak = goal_loop_streak(transcript)
            if streak >= GOAL_LOOP_AT:
                log("goal_loop_stop", data, streak=streak)
                return {"continue": False, "stopReason": GOAL_LOOP_ITEM.format(n=streak)}
            log("pass_chat_turn", data)
            return None
        if already_blocked(session_id, turn_id or reply[-200:]):
            log("pass_already_blocked", data, tail=reply[-160:])
            return None
        log("block_missing", data, tail=reply[-160:])
        return {"decision": "block", "reason": BLOCK_REASON}
    raw = bullets(reply) or []
    cards = None
    if any(ID_SHAPED_RE.search(b) for b in raw):
        cards = fetch_cards(_HearthClient(timeout=LOOKUP_TIMEOUT, total_budget=LOOKUP_TIMEOUT))
        if cards is None:
            print(LOOKUP_WARNING, file=sys.stderr)
    prose = [i for i, b in zip(items, raw)
             if is_decision_shaped(i) and not has_decision_id(i) and not named_ids(b, cards)]
    if prose and not already_blocked(session_id, turn_id or reply[-200:]):
        choice = any(is_choice_shaped(i) for i in prose)
        log("block_choice" if choice else "block_decision", data, tail=reply[-160:])
        return {"decision": "block",
                "reason": CHOICE_BLOCK_REASON if choice else DECISION_BLOCK_REASON}
    refs = list(dict.fromkeys(r for b in raw for r in unlinked_ids(b, cards)))
    if refs and not already_blocked(session_id, turn_id or reply[-200:]):
        log("block_link", data, tail=reply[-160:])
        return {"decision": "block", "reason": link_reason(refs, cards)}
    if items:
        items = drop_pointer_items(items, cards)
        if not items:
            log("pointer_items_only", data)
    cwd = data.get("cwd") or os.getcwd()
    entry = {
        "session_id": session_id,
        "project": project_of(cwd),
        "cwd": cwd,
        "items": items[:20],
        "summary": summary_of(reply),
        "orca_terminal": os.environ.get("ORCA_TERMINAL_HANDLE", ""),
        "name": name_of(session_id, cwd),
        "cache": cache_from_transcript(data.get("transcript_path") or ""),
        "ts": time.time(),
        "acked": False,
    }
    streak = goal_loop_streak(transcript) if not used_tools else 0
    if streak >= GOAL_LOOP_AT:
        loop_item = GOAL_LOOP_ITEM.format(n=streak)
        if loop_item not in entry["items"]:
            entry["items"] = [loop_item] + entry["items"][:19]
    local_media: list[str] = []
    if entry["items"]:
        local_media = collect_local_media_paths(entry["items"], reply, cwd)
        if local_media:
            if not shutil.which("hearth-ask"):
                entry["media_error"] = "hearth-ask not found on PATH"
                local_media = []
            else:
                entry["pending_media"] = local_media
    write_latest(entry)
    sync_status = sync_entry_to_hearth(entry, timeout=HOOK_TIMEOUT)
    if local_media and sync_status != "fallback_kind":
        spawn_media_upload(session_id)
    publish(entry)
    prose_path_hint(session_id, entry["items"])
    log("recorded", data, items=len(entry["items"]), sync=sync_status)
    if streak >= GOAL_LOOP_AT:
        log("goal_loop_stop", data, streak=streak)
        # continue:false ends the turn even when another Stop hook (the goal checker) blocks.
        return {"continue": False, "stopReason": GOAL_LOOP_ITEM.format(n=streak)}
    return None


def load(include_acked: bool = False) -> list[dict]:
    out = []
    for f in SESSIONS.glob("*.json") if SESSIONS.is_dir() else []:
        try:
            e = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if e.get("items") and (include_acked or not e.get("acked")):
            out.append(e)
    return sorted(out, key=lambda e: e["ts"])


def _prune_settled_cache(pending_ids: set[str]) -> None:
    if not SESSIONS.is_dir():
        return
    for f in SESSIONS.glob("*.latest"):
        with contextlib.suppress(OSError):
            if time.time() - f.stat().st_mtime > LATEST_KEEP_S:
                f.unlink()
    for f in SESSIONS.glob("*.json"):
        try:
            e = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if e.get("synced") and not e.get("pending_sync"):
            sid = e.get("session_id") or f.stem
            did = e.get("decision_id") or decision_id_for(sid)
            if did not in pending_ids:
                prune_entry(sid)


def list_entries(include_acked: bool = False, timeout: float = CLI_TIMEOUT) -> list[dict]:
    """Fetch open errand decisions from Hearth; fall back to local cache offline."""
    client = _HearthClient(timeout=timeout)
    replay_pending(client)
    path = "/api/decisions" if include_acked else "/api/decisions?status=pending"
    st, body = client.get(path)
    if st and 200 <= st < 300 and isinstance(body, dict) and isinstance(body.get("decisions"), list):
        errands = [
            d for d in body["decisions"]
            if isinstance(d, dict) and (
                d.get("kind") == "errand" or str(d.get("decision_id") or "").startswith("ny-")
            )
        ]
        entries = [decision_to_entry(d) for d in errands]
        if not include_acked:
            _prune_settled_cache({e["decision_id"] for e in entries})
        else:
            _prune_settled_cache({e["decision_id"] for e in entries if not e.get("acked")})
        return sorted(entries, key=lambda e: e["ts"])
    return load(include_acked)


def ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


def cmd_list(include_acked: bool) -> int:
    entries = list_entries(include_acked)
    if not entries:
        print("Nothing needs you.")
        return 0
    for n, e in enumerate(entries, 1):
        mark = " (acked)" if e.get("acked") else ""
        print(f"[{n}] {e['project']}  {ago(e['ts'])} ago  {e.get('name') or e['session_id'][:8]}{mark}")
        for item in e["items"]:
            print(f"    - {item}")
    return 0


def hearth_ack(session_id: str, answers: list[str] | None = None, items: list[str] | None = None,
               via: str = "cli") -> bool:
    """Legacy fallback: POST /api/attention/{id}/ack?via=<via>. True only on 2xx."""
    bases = _hearth_bases()

    def call(base, path, body, token=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = base.rstrip("/") + path
        req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
        with urllib.request.urlopen(req, timeout=5, context=_ssl_context_for(url)) as r:
            return r.status, r.read()

    for base in bases:
        try:
            token = os.environ.get("HEARTH_API_TOKEN")
            if not token:
                _, raw = call(base, "/api/auth/local-token", {"subject": "needs-you-cli"})
                token = json.loads(raw).get("access_token")
            if not token:
                continue
            body = {}
            if answers:
                body = {"answers": answers, "items": items or []}
            q = urllib.parse.quote(via, safe="")
            status, _ = call(base, f"/api/attention/{session_id}/ack?via={q}", body, token)
            if 200 <= status < 300:
                return True
        except Exception:  # unreachable, 403, bad JSON: try the next base
            continue
    return False


def hearth_respond(decision_id: str, answers: list[str] | None = None, via: str = "terminal",
                   timeout: float = CLI_TIMEOUT) -> tuple[str, dict | None]:
    """POST /api/decisions/{id}/respond with done: true (and text if answers given)."""
    client = _HearthClient(timeout=timeout)
    body: dict = {"done": True, "via": via}
    if answers:
        body["text"] = "\n".join(answers)
    st, parsed = client.post(
        f"/api/decisions/{urllib.parse.quote(decision_id, safe='')}/respond",
        body,
    )
    if st is None:
        return "unreachable", None
    if 200 <= st < 300:
        return "ok", parsed
    if st == 409:
        return "conflict", parsed
    if st == 404 or _is_kind_unsupported(st, parsed):
        return "fallback", parsed
    return "error", parsed


def cmd_ack(which: str, answers: list[str] | None = None, via: str = "terminal") -> int:
    entries = list_entries(include_acked=False)
    targets = entries if which == "all" else []
    if which != "all" and not which.isdigit():  # a session id or decision id
        targets = [
            e for e in entries
            if e.get("session_id") == which
            or e.get("decision_id") == which
            or decision_id_for(e.get("session_id", "")) == which
        ]
        if not targets:
            print(f"no open entry for session {which!r}", file=sys.stderr)
            return 1
    elif which != "all":
        try:
            targets = [entries[int(which) - 1]]
        except (ValueError, IndexError):
            print(f"no open entry {which!r}; run `needs-you` to list", file=sys.stderr)
            return 1
    if answers and (which == "all" or len(targets) != 1):
        print("--answer needs one target: a session id or an entry number", file=sys.stderr)
        return 1
    if answers:
        # An answer exists only once hearth takes it: on failure the ask stays
        # open, so the answering surface can say so and retry.
        e = targets[0]
        did = e.get("decision_id") or decision_id_for(e["session_id"])
        with card_lock():
            outcome, body = hearth_respond(did, answers, via)
            if outcome == "fallback":
                taken = hearth_ack(e["session_id"], answers, e.get("items") or [], via)
                outcome = "ok" if taken else "unreachable"
            if outcome in ("ok", "conflict"):
                prune_entry(e["session_id"])
        if outcome in ("ok", "conflict"):
            print("already settled" if outcome == "conflict" else "answered 1")
            return 0
        print("hearth unreachable or refused: answer not sent; the ask stays open",
              file=sys.stderr)
        return 3

    failed = 0
    for e in targets:
        did = e.get("decision_id") or decision_id_for(e["session_id"])
        with card_lock():
            outcome, _ = hearth_respond(did, None, via)
            if outcome == "fallback":
                if hearth_ack(e["session_id"], None, e.get("items") or [], via):
                    outcome = "ok"
                else:
                    outcome = "unreachable"
            if outcome in ("ok", "conflict"):
                prune_entry(e["session_id"])
            else:
                write_entry({**e, "decision_id": did, "acked": True, "acked_via": via, "pending_sync": True})
                failed += 1
    print(f"acked {len(targets)}")
    if failed:
        print(f"hearth unreachable or refused: phone row not cleared for {failed} "
              "session(s); local ack kept")
    return 0


def cmd_migrate(dry_run: bool = False, max_age_days: float = MIGRATE_MAX_AGE_DAYS) -> int:
    """Post every open local session file <= 7d old as an errand decision; withdraw > 7d."""
    if not SESSIONS.is_dir():
        print("migrated: 0 posted, 0 withdrawn (>7d), 0 skipped")
        return 0
    now = time.time()
    cutoff = max_age_days * 86400.0
    client = None if dry_run else _HearthClient(timeout=CLI_TIMEOUT)
    posted = 0
    withdrawn = 0
    skipped = 0
    for f in sorted(SESSIONS.glob("*.json")):
        try:
            e = json.loads(f.read_text())
        except (OSError, ValueError):
            skipped += 1
            continue
        if not e.get("items") or e.get("acked"):
            skipped += 1
            continue
        sid = e.get("session_id") or f.stem
        e["session_id"] = sid
        did = decision_id_for(sid)
        age_s = now - float(e.get("ts") or 0)
        if age_s > cutoff:
            if not dry_run and client is not None:
                st, body = client.post(
                    f"/api/decisions/{urllib.parse.quote(did, safe='')}/withdraw",
                    {"reason": f"migrated: older than {int(max_age_days)} days"},
                )
                if st is None:
                    print("needs-you migrate: hearth unreachable", file=sys.stderr)
                    return 1
                if _is_kind_unsupported(st, body):
                    print("needs-you migrate: hearth rejected request (errand unsupported)",
                          file=sys.stderr)
                    return 1
                prune_entry(sid)
            withdrawn += 1
        else:
            if not dry_run and client is not None:
                st, body = client.post("/api/decisions", entry_to_decision_payload(e))
                if st is None:
                    print("needs-you migrate: hearth unreachable", file=sys.stderr)
                    return 1
                if _is_kind_unsupported(st, body):
                    print("needs-you migrate: hearth does not support errand decisions yet",
                          file=sys.stderr)
                    return 1
                if not (200 <= st < 300):
                    msg = _error_text(body) or str(body or "")
                    print(f"needs-you migrate: unexpected HTTP {st} for {sid}: {msg}", file=sys.stderr)
                    return 1
                write_entry({**e, "decision_id": did, "synced": True, "pending_sync": False})
            posted += 1
    prefix = "[dry-run] " if dry_run else ""
    print(f"{prefix}migrated: {posted} posted, {withdrawn} withdrawn (>{int(max_age_days)}d), {skipped} skipped")
    return 0


def cmd_name(slug: str | None) -> int:
    session_id = (
        os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    )
    if not session_id:
        print(
            "needs-you name: CLAUDE_CODE_SESSION_ID and ANTIGRAVITY_CONVERSATION_ID are unset; "
            "run it from a Claude Code or agy session",
            file=sys.stderr,
        )
        return 1
    cwd = os.getcwd()
    if slug is None:
        print(name_of(session_id, cwd) or "(unnamed)")
        return 0
    name = slugify(slug)
    if len(name) < 2:
        print(f"needs-you name: {slug!r} has no usable slug (a-z, 0-9, -)", file=sys.stderr)
        return 1
    NAMES.mkdir(parents=True, exist_ok=True)
    (NAMES / session_id).write_text(name)
    handle = os.environ.get("ORCA_TERMINAL_HANDLE", "")
    if handle:
        try:
            subprocess.run(["timeout", "5", "orca", "terminal", "rename", "--terminal", handle,
                            "--title", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    try:  # re-publish the current asks so phone and Slack relabel now, not next turn
        entry = json.loads((SESSIONS / f"{session_id}.json").read_text())
        entry["name"] = name
        sync_entry_to_hearth(entry)
        publish(entry)
    except (OSError, ValueError):
        pass
    print(name)
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["hook"]:
        if os.environ.get("NEEDS_YOU_DISABLE") == "1":
            return 0
        try:
            out = hook(json.load(sys.stdin))
        except Exception as exc:  # a hook must never wedge the session
            print(f"needs-you: {exc}", file=sys.stderr)
            return 0
        if out:
            print(json.dumps(out))
        return 0
    if argv[:1] == ["bind"] or argv[:2] == ["turn", "busy"]:
        try:
            data = json.load(sys.stdin)
            if not os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
                bind(
                    data.get("session_id") or "",
                    data.get("cwd") or os.getcwd(),
                    "busy" if argv[0] == "turn" else "idle",
                    data.get("transcript_path") or "",
                )
        except Exception as exc:  # a hook must never wedge the session
            print(f"needs-you bind: {exc}", file=sys.stderr)
        return 0
    if argv[:1] == ["ack"] and len(argv) >= 2:
        rest, answers, via = argv[2:], [], "terminal"
        while rest:
            flag = rest.pop(0)
            if flag not in ("--answer", "--via") or not rest:
                print(__doc__, file=sys.stderr)
                return 2
            val = rest.pop(0)
            if flag == "--answer":
                answers.append(val)
            elif re.fullmatch(r"[a-z][a-z0-9-]{0,31}", val):
                via = val
            else:
                print(f"bad --via {val!r}", file=sys.stderr)
                return 2
        return cmd_ack(argv[1], answers, via)
    if argv[:1] == ["migrate"] and set(argv[1:]).issubset({"--dry-run"}):
        return cmd_migrate(dry_run="--dry-run" in argv[1:])
    if argv[:1] == ["upload-media"] and len(argv) == 2:
        return cmd_upload_media(argv[1])
    if argv[:1] == ["name"] and len(argv) <= 2:
        return cmd_name(argv[1] if len(argv) == 2 else None)
    if "--json" in argv:
        print(json.dumps(list_entries("--all" in argv), indent=1))
        return 0
    if argv in ([], ["list"], ["--all"], ["list", "--all"]):
        return cmd_list("--all" in argv)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
