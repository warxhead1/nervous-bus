"""triage: typed classification through a configurable command. Low confidence goes to the review lane."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from .store import Store, iso

HERE = Path(__file__).resolve().parent.parent
DEFAULT_CMD = ('claude -p --model haiku --output-format json --tools "" --strict-mcp-config '
               '--disable-slash-commands --no-session-persistence')
DEFAULT_MIN_CONFIDENCE = 0.6
TIMEOUT_S = 300
DEFAULT_LIMIT = 60       # items per run; the daily run sends them in chunks of BATCH_SIZE
BATCH_SIZE = 30
EXPIRE_AFTER_DAYS = 14
SUMMARY_CHARS = 1000


def load_schema(path: Path = HERE / "triage.schema.json") -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def validate(obj, schema: dict, path: str = "$") -> list[str]:
    """Small JSON Schema subset: type, enum, minimum, maximum, maxLength, items, required, properties, additionalProperties."""
    errs = []
    types = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "object": dict, "array": list}
    t = schema.get("type")
    if t:
        ok = isinstance(obj, types[t]) and not (t in ("number", "integer") and isinstance(obj, bool))
        if not ok:
            return [f"{path}: expected {t}"]
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path}: {obj!r} not in {schema['enum']}")
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if "minimum" in schema and obj < schema["minimum"]:
            errs.append(f"{path}: below minimum")
        if "maximum" in schema and obj > schema["maximum"]:
            errs.append(f"{path}: above maximum")
    if isinstance(obj, str) and "maxLength" in schema and len(obj) > schema["maxLength"]:
        errs.append(f"{path}: longer than {schema['maxLength']}")
    if isinstance(obj, list) and "items" in schema:
        for i, el in enumerate(obj):
            errs += validate(el, schema["items"], f"{path}[{i}]")
    if isinstance(obj, dict):
        for r in schema.get("required", []):
            if r not in obj:
                errs.append(f"{path}: missing {r}")
        props = schema.get("properties", {})
        for k, v in obj.items():
            if k in props:
                errs += validate(v, props[k], f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected {k}")
    return errs


def batch_schema(schema: dict) -> dict:
    """The array form: each element is the item schema with its batch `id` required."""
    return {"type": "array", "items": {**schema, "required": [*schema["required"], "id"]}}


def item_view(event: dict, sightings: list[dict], ident: int) -> dict:
    return {
        "id": ident, "title": event["title"], "url": event["url"], "summary": (event["summary"] or "")[:SUMMARY_CHARS],
        "published_at": event["published_at"], "registry_domains": event["domains"],
        "seen_by": [{"source": s["source_id"], "role": s["role"], "engagement": s["engagement"]} for s in sightings],
    }


def build_prompt(template: str, profile: str, schema: dict, items: list[dict]) -> str:
    """items: item_view dicts for one batch."""
    return (template.replace("{{profile}}", profile.strip())
            .replace("{{schema}}", json.dumps(schema, indent=1))
            .replace("{{items}}", json.dumps(items, indent=1, ensure_ascii=False)))


def _unwrap(stdout: str):
    """Parse claude -p output: raw JSON, the event list it prints, or the {"result": "..."} envelope."""
    data = json.loads(stdout)
    if isinstance(data, list) and data and all(isinstance(e, dict) and "type" in e for e in data):
        finals = [e for e in data if e.get("type") == "result"]
        if not finals:
            raise ValueError("no result event in claude output")
        data = finals[-1]
    return data


def extract_json(stdout: str) -> dict:
    """Accept raw JSON, the claude -p envelope ({"result": "..."}), or JSON inside a code fence."""
    data = _unwrap(stdout)
    if isinstance(data, dict) and "result" in data and isinstance(data["result"], str) and "claim" not in data:
        text = data["result"]
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
        if not m:
            raise ValueError("no JSON object in model result")
        return json.loads(m.group(1))
    if isinstance(data, dict) and isinstance(data.get("structured_output"), dict):
        return data["structured_output"]
    return data


def extract_batch(stdout: str) -> list:
    """Same envelopes as extract_json, but the payload is a JSON array."""
    data = _unwrap(stdout)
    if isinstance(data, dict) and isinstance(data.get("structured_output"), list):
        return data["structured_output"]
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        text = data["result"]
        m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S) or re.search(r"(\[.*\])", text, re.S)
        if not m:
            raise ValueError("no JSON array in model result")
        data = json.loads(m.group(1))
    if not isinstance(data, list):
        raise ValueError("batch response is not a JSON array")
    return data


def run_command(cmd: str, prompt: str, timeout: int = TIMEOUT_S) -> str:
    p = subprocess.run(shlex.split(cmd), input=prompt, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"triage command exit {p.returncode}: {p.stderr.strip()[:200]}")
    return p.stdout


def lane_for(result: dict, min_confidence: float) -> str:
    if result["confidence"] < min_confidence:
        return "review"
    return "dropped" if result["action"] == "ignore" else "digest"


def expire_stale(store: Store, now: datetime, days: int = EXPIRE_AFTER_DAYS) -> int:
    """Untriaged events older than `days` become status 'expired': kept, never sent to the model."""
    cur = store.db.execute("UPDATE events SET status='expired' WHERE status='new' AND first_seen_at < ?",
                           (iso(now - timedelta(days=days)),))
    store.db.commit()
    return cur.rowcount


def pick(store: Store, now: datetime, limit: int, caps: dict[str, int] | None) -> list[dict]:
    """Highest-scoring untriaged events, skipping a source once its rolling 24h triage cap is spent."""
    caps = caps or {}
    used = {r[0]: r[1] for r in store.db.execute(
        "SELECT primary_source, COUNT(*) FROM events WHERE triaged_at >= ? GROUP BY 1", (iso(now - timedelta(hours=24)),))}
    out = []
    for ev in store.events("status='new'", order="score DESC"):
        if len(out) >= limit:
            break
        src = ev["primary_source"]
        cap = caps.get(src, -1)
        if cap >= 0 and used.get(src, 0) >= cap:
            continue
        used[src] = used.get(src, 0) + 1
        out.append(ev)
    return out


def triage(store: Store, now: datetime, cmd: str | None = None, limit: int = DEFAULT_LIMIT,
           min_confidence: float = DEFAULT_MIN_CONFIDENCE, profile_path: Path | None = None,
           prompt_path: Path | None = None, runner=run_command, publish=None,
           batch_size: int = BATCH_SIZE, caps: dict[str, int] | None = None,
           expire_days: int = EXPIRE_AFTER_DAYS) -> dict:
    """One model call per chunk of `batch_size` items. Each result is validated alone: a bad item stays
    untriaged with its error recorded, and an unusable response leaves its whole chunk untriaged for the next run."""
    cmd = cmd or os.environ.get("FRONTIER_RADAR_TRIAGE_CMD") or DEFAULT_CMD
    profile = (profile_path or HERE / "profile.md").read_text(encoding="utf-8")
    template = (prompt_path or HERE / "triage_prompt.md").read_text(encoding="utf-8")
    schema = load_schema()
    item_schema = batch_schema(schema)["items"]
    counts = {"digest": 0, "review": 0, "dropped": 0, "errors": 0, "expired": expire_stale(store, now, expire_days),
              "calls": 0}
    events = pick(store, now, limit, caps)
    for start in range(0, len(events), batch_size):
        chunk = events[start:start + batch_size]
        by_id = dict(enumerate(chunk, 1))
        prompt = build_prompt(template, profile, schema,
                              [item_view(ev, store.sightings(ev["event_key"]), i) for i, ev in by_id.items()])
        counts["calls"] += 1
        try:
            rows = extract_batch(runner(cmd, prompt))
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
            for ev in chunk:
                counts["errors"] += 1
                store.update_event(ev["event_key"], triage={"error": str(e)[:300]})
            continue
        answers: dict[int, dict] = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), int) and not isinstance(row["id"], bool):
                answers.setdefault(row["id"], row)
        for i, ev in by_id.items():
            key = ev["event_key"]
            row = answers.get(i)
            errs = validate(row, item_schema) if row is not None else [f"item {i} missing from the batch response"]
            if errs:
                counts["errors"] += 1
                store.update_event(key, triage={"error": "; ".join(errs[:3])[:300]})
                continue
            result = {k: v for k, v in row.items() if k != "id"}
            lane = lane_for(result, min_confidence)
            store.update_event(key, status="triaged", lane=lane, triage=result, triaged_at=iso(now))
            counts[lane] += 1
            if publish:
                publish(store.event(key), "triaged")
    return counts
