#!/usr/bin/env python3
"""mc-watch: Micro Center Denver stock and price tracker.

Stdlib only. The store site blocks plain HTTP clients, so pages load in Orca's
embedded browser (one reusable tab per scan) and the result markup is parsed here.
JSON on stdout, errors on stderr.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

STORE_ID = "181"
STORE_NAME = "Denver"
BASE = "https://www.microcenter.com"
SEARCH = BASE + "/search/search_results.aspx"
MIN_GAP_S = 3300          # one scan an hour; the timer jitters by about two minutes
PAGE_GAP_S = (4.0, 8.0)   # pause between page loads
PAGE_TIMEOUT_S = 30
POLL_S = 1.5
GAMING_PATTERN = "[P]athOfExileSteam"
SOURCE = "/nervous-bus"
HERE = Path(__file__).resolve().parent
NERVOUS_BIN = os.environ.get("NERVOUS_BIN") or str(HERE.parents[1] / "sdk/shell/nervous")
ORCA_SHIM = Path.home() / ".config/orca/linux-orca-cli-shim/orca"

DEFAULT_WATCH = [
    {"kind": "sku", "value": "691349", "query": "Ryzen 9 9950X3D"},
    {"kind": "query", "value": "Samsung 990 PRO 4TB"},
    {"kind": "query", "value": "Samsung 990 EVO Plus 4TB"},
    {"kind": "query", "value": "WD SN850X 4TB"},
    {"kind": "query", "value": "360mm AIO liquid cooler"},
    {"kind": "query", "value": "Noctua NH-D15"},
    {"kind": "query", "value": "dual tower CPU air cooler"},
    {"kind": "query", "value": "DDR5 64GB kit"},
]

# Deal pages, scanned for flash sales. `follow` loads a content page, then the first link holding that text.
DEAL_PAGES = [
    {"name": "top-deals", "url": SEARCH + "?fq=Micro+Center+Deals:Top+Deals", "rpp": 96},
    {"name": "specials", "url": SEARCH + "?fq=Micro+Center+Deals:Specials", "rpp": 96},
    {"name": "clearance", "url": BASE + "/site/content/clearance-outlet.aspx", "follow": "sku_list=", "rpp": 96},
]

NOTIFY_KINDS = {"new_deal", "new_watch", "price_drop", "restock", "sold_out"}


class McError(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def home():
    return Path(os.environ.get("MC_WATCH_HOME") or "/home/eric/data2/mc-watch")


def parse_ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


# ---------------------------------------------------------------- parsing

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Node:
    __slots__ = ("tag", "attrs", "kids", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.kids, self.parent = tag, dict(attrs), [], parent

    def text(self):
        out = []
        for k in self.kids:
            out.append(k if isinstance(k, str) else k.text())
        return "".join(out)

    def walk(self):
        for k in self.kids:
            if isinstance(k, Node):
                yield k
                yield from k.walk()

    def has_class(self, c):
        return c in (self.attrs.get("class") or "").split()


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", [], None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = Node(tag, [(k, v or "") for k, v in attrs], self.cur)
        self.cur.kids.append(n)
        if tag not in VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(Node(tag, [(k, v or "") for k, v in attrs], self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


def squash(s):
    return re.sub(r"\s+", " ", s).strip()


def money(s):
    m = re.search(r"\$?\s*([\d,]+(?:\.\d{1,2})?)", s or "")
    return float(m.group(1).replace(",", "")) if m else None


def parse_stock(text):
    """('25+ IN STOCK') -> (count, plus). Sold out reads as (0, False). Unknown reads as (None, False)."""
    t = squash(text)
    m = re.search(r"(\d+)\s*(\+)?", t)
    if m and re.search(r"in stock", t, re.I):
        return int(m.group(1)), bool(m.group(2))
    if re.search(r"sold out|out of stock|unavailable", t, re.I):
        return 0, False
    return None, False


def parse_results(html, ts=None, source=""):
    """Rows (one per li.product_wrapper) from a results page or a saved fragment of one."""
    b = _Builder()
    b.feed(html)
    b.close()
    rows = []
    for li in b.root.walk():
        if li.tag != "li" or not li.has_class("product_wrapper"):
            continue
        a = next((n for n in li.walk() if n.tag == "a" and "data-name" in n.attrs and n.attrs.get("data-id")), None)
        if a is None:
            continue
        link = next((n for n in li.walk() if n.tag == "a" and n.attrs.get("href", "").startswith("/product/")), None)
        inv = next((n for n in li.walk() if n.has_class("inventoryCnt")), None)
        stock_text = squash(inv.text()) if inv is not None else ""
        stock, plus = parse_stock(stock_text)
        strike = next((n for n in li.walk() if n.tag == "strike"), None)
        sale = next((n for n in li.walk() if n.attrs.get("itemprop") == "price"), None)
        price = money(a.attrs.get("data-price"))
        if price is None and sale is not None:
            price = money(sale.text().replace("Our price", ""))
        rows.append({
            "ts": ts,
            "source": source,
            "sku": a.attrs["data-id"],
            "name": squash(a.attrs["data-name"]),
            "price": price,
            "was": money(strike.text().replace("Original price", "")) if strike is not None else None,
            "stock": stock,
            "stock_plus": plus,
            "stock_text": stock_text,
            "url": (BASE + link.attrs["href"]) if link is not None else f"{BASE}/product/{a.attrs['data-id']}",
        })
    return rows


# ---------------------------------------------------------------- diff

def diff(prev, rows, watch_skus=frozenset()):
    """Changes of `rows` against `prev` (sku -> last row). Deal rows with no history are `new_deal`."""
    out = []
    for r in rows:
        o = prev.get(r["sku"])
        base = {"sku": r["sku"], "name": r["name"], "url": r["url"], "source": r["source"]}
        if o is None:
            kind = "new_deal" if r["source"] in {p["name"] for p in DEAL_PAGES} else "new_watch"
            out.append({**base, "kind": kind, "price": r["price"], "was": r.get("was"), "stock": r["stock"],
                        "stock_text": r["stock_text"]})
            continue
        if r["price"] is not None and o.get("price") is not None and r["price"] != o["price"]:
            out.append({**base, "kind": "price_drop" if r["price"] < o["price"] else "price_rise",
                        "from": o["price"], "to": r["price"]})
        os_, ns = o.get("stock"), r["stock"]
        if ns is not None and os_ != ns or (ns is None and o.get("stock_text") != r["stock_text"]):
            if ns == 0 and os_ != 0:
                kind = "sold_out"
            elif ns and not os_:
                kind = "restock"
            else:
                kind = "stock_change"
            out.append({**base, "kind": kind, "from": o.get("stock_text") or os_, "to": r["stock_text"] or ns})
    return out


def notify_payload(changes, ts, watch_skus=frozenset()):
    """One bus.notify.v1 data object for the notable changes, or None."""
    notable = [c for c in changes if c["kind"] in NOTIFY_KINDS]
    if not notable:
        return None
    rank = {"restock": 0, "price_drop": 1, "sold_out": 2, "new_watch": 3, "new_deal": 4}
    notable.sort(key=lambda c: (rank.get(c["kind"], 9), c["name"]))

    def line(c):
        k = c["kind"]
        if k == "price_drop":
            d = f"${c['from']:.2f} to ${c['to']:.2f}"
        elif k in ("restock", "sold_out"):
            d = f"{c['from']} to {c['to']}"
        else:
            d = f"${c['price']:.2f}" if c.get("price") is not None else (c.get("stock_text") or "")
            if c.get("was") and c.get("price") is not None:
                d += f" (was ${c['was']:.2f})"
        return f"{k.replace('_', ' ')}: {c['name'][:70]} {d}".strip()

    counts = {}
    for c in notable:
        counts[c["kind"]] = counts.get(c["kind"], 0) + 1
    names = {"new_deal": ("new deal", "new deals"), "new_watch": ("new item", "new items"),
             "price_drop": ("price drop", "price drops"), "restock": ("restock", "restocks"),
             "sold_out": ("sold out", "sold out")}
    head = ", ".join(f"{n} {names[k][n != 1]}" for k, n in counts.items())
    first = notable[0]
    summary = f"Micro Center Denver: {head}. {line(first)}"
    if len(summary) > 140:
        summary = summary[:137].rstrip() + "..."
    warn = any(c["kind"] in ("restock", "price_drop") and c["sku"] in watch_skus for c in notable)
    body = "\n".join(f"{line(c)} {c['url']}" for c in notable[:25])
    return {
        "priority": "warn" if warn else "info",
        "channels": ["phone"],
        "summary": summary,
        "source_project": "mc-watch",
        "ts": ts,
        "body": body[:2000],
        "deep_link": first["url"],
        "dedup_key": f"mc-watch:{ts[:13]}",
    }


# ---------------------------------------------------------------- store

class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.snap = self.root / "snapshots.jsonl"
        self.latest_f = self.root / "latest.json"
        self.state_f = self.root / "state.json"
        self.watch_f = self.root / "watchlist.json"

    def _load(self, p, default):
        try:
            return json.loads(p.read_text())
        except (FileNotFoundError, ValueError):
            return default

    def _save(self, p, obj):
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, p)

    def watchlist(self):
        w = self._load(self.watch_f, None)
        if w is None:
            w = list(DEFAULT_WATCH)
            self._save(self.watch_f, w)
        return w

    def save_watchlist(self, w):
        self._save(self.watch_f, w)

    def latest(self):
        return self._load(self.latest_f, {})

    def state(self):
        return self._load(self.state_f, {})

    def commit(self, rows, state):
        with self.snap.open("a") as f:
            for r in rows:
                f.write(json.dumps(r, separators=(",", ":")) + "\n")
        latest = self.latest()
        for r in rows:
            latest[r["sku"]] = r
        self._save(self.latest_f, latest)
        self._save(self.state_f, state)


# ---------------------------------------------------------------- browser

def orca_bin():
    env = os.environ.get("MC_WATCH_ORCA") or os.environ.get("ORCA_CLI_COMMAND")
    if env:
        return env
    if ORCA_SHIM.exists():
        return str(ORCA_SHIM)
    return shutil.which("orca-ide") or "orca-ide"


def orca_runner(binary):
    def run(args, timeout=60):
        try:
            p = subprocess.run([binary] + list(args), capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            raise McError(f"`{binary}` not found; mc-watch drives Orca's browser", 2)
        except subprocess.TimeoutExpired:
            raise McError(f"orca {args[0]} timed out", 4)
        if p.returncode != 0:
            raise McError(f"orca {args[0]} failed: {(p.stderr or p.stdout).strip()[:300]}", 4)
        return p.stdout
    return run


READY_JS = ("JSON.stringify({n:document.querySelectorAll('li.product_wrapper').length,"
            "t:document.title,"
            "done:/\\b0 items\\b|no results|no products/i.test(document.body?document.body.innerText:''),"
            "u:location.href})")
# Trimmed copies: drop images, svg, forms and review widgets so a 96 item page stays small.
HTML_JS = ("Array.from(document.querySelectorAll('li.product_wrapper')).map(function(e){var c=e.cloneNode(true);"
           "c.querySelectorAll('svg,script,style,form,img,button,[data-bv-show],.checkbox,.cartActions').forEach("
           "function(n){n.remove()});return c.outerHTML}).join('\\n')")
LINK_JS = ("JSON.stringify(Array.from(document.querySelectorAll('a')).map(function(a){return a.href})"
           ".filter(function(h){return h.indexOf(%s)>=0}).slice(0,1))")


class Browser:
    """One tab, reused for every page of a scan, closed at the end."""

    def __init__(self, run, sleep=time.sleep):
        self.run, self.sleep, self.page = run, sleep, None
        self.loads = 0

    def _json(self, args, timeout=60):
        out = json.loads(self.run(list(args) + ["--json"], timeout) or "{}")
        if not out.get("ok", True):
            raise McError(f"orca {args[0]}: {out.get('error')}", 4)
        return out.get("result", {})

    def open(self, url):
        r = self._json(["tab", "create", "--url", url])
        self.page = r.get("browserPageId")
        if not self.page:
            raise McError("orca tab create returned no page id", 4)
        self.loads += 1

    def close(self):
        if self.page:
            try:
                self.run(["tab", "close", "--page", self.page, "--json"], 30)
            except McError as e:
                sys.stderr.write(f"[mc-watch] tab close failed: {e}\n")
            self.page = None

    def goto(self, url):
        if self.page is None:
            return self.open(url)
        self._json(["goto", "--page", self.page, "--url", url])
        self.loads += 1

    def eval(self, js):
        r = self._json(["eval", "--page", self.page, "--expression", js], 90)
        return r.get("result")

    def wait_ready(self):
        last = {}
        for _ in range(int(PAGE_TIMEOUT_S / POLL_S)):
            self.sleep(POLL_S)
            try:
                last = json.loads(self.eval(READY_JS) or "{}")
            except (McError, ValueError):
                continue
            if last.get("n") or last.get("done"):
                return last
        raise McError(f"page did not render in {PAGE_TIMEOUT_S}s (title {last.get('t')!r})", 5)

    def find_link(self, needle):
        for _ in range(int(PAGE_TIMEOUT_S / POLL_S)):
            self.sleep(POLL_S)
            try:
                link = json.loads(self.eval(LINK_JS % json.dumps(needle)) or "[]")
            except (McError, ValueError):
                continue
            if link:
                return link[0]
        return None

    def results(self, url, follow=None):
        self.goto(url)
        if follow:
            link = self.find_link(follow)
            if not link:
                raise McError(f"no link holding {follow!r} on {url}", 5)
            self.sleep(random.uniform(*PAGE_GAP_S))
            self.goto(with_store(link, rpp=None))
        info = self.wait_ready()
        if not info.get("n"):
            return ""
        return self.eval(HTML_JS) or ""


def with_store(url, rpp=None):
    u = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k.lower() not in ("storeid", "rpp")]
    q.append(("storeid", STORE_ID))
    if rpp:
        q.append(("rpp", str(rpp)))
    # keep ':' and '+' readable the way the site writes them
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q, safe=":|,", quote_via=urllib.parse.quote_plus), ""))


def search_url(query):
    return f"{SEARCH}?Ntt={urllib.parse.quote_plus(query)}&storeid={STORE_ID}"


# ---------------------------------------------------------------- scan

def gaming():
    r = subprocess.run(["pgrep", "-f", GAMING_PATTERN], capture_output=True, text=True)
    return r.returncode == 0


def publish(payload):
    r = subprocess.run([NERVOUS_BIN, "publish", "bus.notify.v1", json.dumps(payload, separators=(",", ":"))],
                       capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                       env={**os.environ, "NERVOUS_SOURCE": os.environ.get("NERVOUS_SOURCE", SOURCE)})
    if r.returncode != 0:
        raise McError(f"nervous publish exited {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}", 6)


def plan(watch):
    """(source label, url, follow, filter_sku) per page to load."""
    pages = []
    for w in watch:
        label = w.get("label") or w.get("query") or w["value"]
        # the site's search matches the printed SKU, not the data-id, so a SKU entry searches by its query
        pages.append({"source": f"watch:{label}", "url": search_url(w.get("query") or w["value"]), "follow": None,
                      "only_sku": w["value"] if w["kind"] == "sku" else None})
    for d in DEAL_PAGES:
        pages.append({"source": d["name"], "url": with_store(d["url"], d.get("rpp")), "follow": d.get("follow"),
                      "only_sku": None})
    return pages


def scan(store, browser_factory, *, force=False, allow_gaming=False, do_publish=True, sleep=time.sleep,
         pub=publish, is_gaming=gaming, clock=time.time, only=None):
    root = store.root
    lock = (root / "scan.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"skipped": "another scan is running"}
    if is_gaming() and not allow_gaming:
        return {"skipped": "gaming (PathOfExileSteam is running)"}
    state = store.state()
    last = state.get("last_scan_ts")
    if last and not force and clock() - parse_ts(last) < MIN_GAP_S:
        return {"skipped": f"last scan {last} is under {MIN_GAP_S // 60} minutes ago"}
    watch = store.watchlist()
    pages = plan(watch)
    if only:
        pages = [p for p in pages if only in p["source"]]
    ts = now_iso()
    prev = store.latest()
    known = set(state.get("sources", []))
    baseline = not known
    browser = browser_factory()
    rows, errors, seen = [], [], set()
    try:
        for i, p in enumerate(pages):
            if i:
                sleep(random.uniform(*PAGE_GAP_S))
            try:
                html = browser.results(p["url"], p["follow"])
            except McError as e:
                errors.append({"source": p["source"], "error": str(e)})
                if "orca" in str(e) and e.code == 4 and browser.page is None:
                    break
                continue
            got = parse_results(html or "", ts, p["source"])
            if p["only_sku"]:
                got = [r for r in got if r["sku"] == p["only_sku"]]
            for r in got:
                if r["sku"] in seen:
                    continue
                seen.add(r["sku"])
                rows.append(r)
    finally:
        browser.close()
    watch_skus = {w["value"] for w in watch if w["kind"] == "sku"}
    # A source seen for the first time only sets its baseline, so a new watch entry never floods the phone.
    changes = diff(prev, [r for r in rows if r["source"] in known], watch_skus)
    state["sources"] = sorted(known | {r["source"] for r in rows})
    state["last_scan_ts"] = ts   # a failed scan still loaded pages, so it counts toward the hourly cap
    store.commit(rows, state)
    out = {"ts": ts, "baseline": baseline, "pages": len(pages), "page_loads": browser.loads, "items": len(rows),
           "errors": errors, "changes": changes, "published": False}
    payload = None if baseline else notify_payload(changes, ts, watch_skus)
    if payload and do_publish:
        try:
            pub(payload)
            out["published"] = True
            out["notify"] = {"summary": payload["summary"], "priority": payload["priority"]}
        except McError as e:
            out["publish_error"] = str(e)
    return out


# ---------------------------------------------------------------- cli

def match(rows, query):
    toks = [t.lower() for t in (query or "").split()]
    for r in rows:
        hay = f"{r['sku']} {r['name']} {r['source']}".lower()
        if all(t in hay for t in toks):
            yield r


def cmd_show(a, store):
    rows = sorted(match(store.latest().values(), a.query), key=lambda r: (r["source"], r["name"]))
    if a.in_stock:
        rows = [r for r in rows if r["stock"]]
    out = [{k: r[k] for k in ("sku", "name", "price", "was", "stock_text", "source", "ts", "url")} for r in rows[: a.limit]]
    print(json.dumps({"count": len(rows), "items": out}, indent=1))


def cmd_watch(a, store):
    w = store.watchlist()
    if a.action == "list":
        pass
    elif a.action == "add":
        entry = {"kind": "sku" if a.sku else "query", "value": a.value}
        if a.sku:
            if not a.query:
                raise McError("watch add --sku needs --query, the search words that list the item", 2)
            entry["query"] = a.query
        if a.label:
            entry["label"] = a.label
        if entry not in w:
            w.append(entry)
        store.save_watchlist(w)
    else:
        n = len(w)
        w = [e for e in w if e["value"].lower() != a.value.lower()]
        if len(w) == n:
            raise McError(f"{a.value!r} is not on the watchlist", 1)
        store.save_watchlist(w)
    print(json.dumps({"watchlist": w}, indent=1))


def cmd_scan(a, store):
    run = orca_runner(orca_bin())
    res = scan(store, lambda: Browser(run), force=a.force, allow_gaming=a.allow_gaming,
               do_publish=not a.no_publish, only=a.only)
    print(json.dumps(res, indent=1))
    return 0 if not res.get("errors") else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="mc-watch", description="Micro Center Denver stock and price tracker")
    ap.add_argument("--home", help="data dir (default /home/eric/data2/mc-watch or $MC_WATCH_HOME)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="load the watchlist and deal pages, store snapshots, print changes")
    s.add_argument("--force", action="store_true", help="ignore the one-scan-an-hour guard")
    s.add_argument("--allow-gaming", action="store_true", help="scan even while PathOfExileSteam runs (manual proofs only)")
    s.add_argument("--no-publish", action="store_true", help="skip the bus.notify.v1 event")
    s.add_argument("--only", help="scan only sources containing this text, such as top-deals")
    sh = sub.add_parser("show", help="print the latest stock")
    sh.add_argument("query", nargs="?", default="")
    sh.add_argument("--in-stock", action="store_true")
    sh.add_argument("--limit", type=int, default=50)
    w = sub.add_parser("watch", help="edit the watchlist")
    w.add_argument("action", choices=["add", "rm", "list"])
    w.add_argument("value", nargs="?")
    w.add_argument("--sku", action="store_true", help="the value is a SKU (the data-id on the results page)")
    w.add_argument("--query", help="with --sku: the search words that list the item")
    w.add_argument("--label")
    a = ap.parse_args(argv)
    if a.cmd == "watch" and a.action != "list" and not a.value:
        ap.error("watch add|rm needs a value")
    if a.home:
        os.environ["MC_WATCH_HOME"] = a.home
    store = Store(home())
    try:
        return {"scan": cmd_scan, "show": cmd_show, "watch": cmd_watch}[a.cmd](a, store) or 0
    except McError as e:
        sys.stderr.write(f"mc-watch: {e}\n")
        return e.code


if __name__ == "__main__":
    sys.exit(main())
