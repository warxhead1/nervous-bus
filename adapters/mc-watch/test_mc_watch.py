"""Offline tests for mc-watch: a saved results page, a fake Orca runner, no network."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("mc_watch", HERE / "mc_watch.py")
mc = importlib.util.module_from_spec(spec)
sys.modules["mc_watch"] = mc
spec.loader.exec_module(mc)

FIXTURE = (HERE / "fixtures" / "results_9950x3d.html").read_text()
NOTIFY_SCHEMA = json.loads((HERE.parents[1] / "schemas" / "bus.notify.v1.json").read_text())


def test_parse_fixture_rows():
    rows = mc.parse_results(FIXTURE, "2026-12-19T18:00:00Z", "watch:x")
    assert [r["sku"] for r in rows][:2] == ["691349", "709455"]
    r = rows[0]
    assert r["name"].startswith("Ryzen 9 9950X3D Granite Ridge")
    assert (r["price"], r["was"]) == (559.99, 699.99)
    assert (r["stock"], r["stock_plus"], r["stock_text"]) == (25, True, "25+ IN STOCK")
    assert r["url"].startswith("https://www.microcenter.com/product/691349/")
    assert [x["stock"] for x in rows if x["sku"] == "712925"] == [7]


def test_parse_sold_out_and_unknown():
    assert mc.parse_stock("25+ IN STOCK") == (25, True)
    assert mc.parse_stock("7 IN STOCK") == (7, False)
    assert mc.parse_stock("SOLD OUT") == (0, False)
    assert mc.parse_stock("") == (None, False)
    html = ('<ul><li class="product_wrapper"><a data-name="X 1TB" data-id="9" data-price="10.00" href="/product/9/x">'
            '</a><span class="inventoryCnt"><span class="msgSoldOut">SOLD OUT</span></span></li></ul>')
    (r,) = mc.parse_results(html, "t", "s")
    assert (r["sku"], r["price"], r["stock"], r["was"]) == ("9", 10.0, 0, None)


def row(sku, price, stock, source="watch:a", text=None):
    return {"sku": sku, "name": f"item {sku}", "price": price, "was": None, "stock": stock,
            "stock_text": text if text is not None else (f"{stock} IN STOCK" if stock else "SOLD OUT"),
            "url": f"https://www.microcenter.com/product/{sku}/x", "source": source, "ts": "t"}


def test_diff_kinds():
    prev = {"1": row("1", 100, 5), "2": row("2", 50, 0), "3": row("3", 20, 4), "4": row("4", 9, 3)}
    now = [row("1", 80, 5), row("2", 50, 3), row("3", 20, 0), row("4", 9, 8), row("5", 7, 2, "top-deals"),
           row("6", 7, 2, "watch:a")]
    kinds = {c["sku"]: c["kind"] for c in mc.diff(prev, now)}
    assert kinds == {"1": "price_drop", "2": "restock", "3": "sold_out", "4": "stock_change",
                     "5": "new_deal", "6": "new_watch"}


def test_notify_payload_fits_the_bus_schema():
    jsonschema = pytest.importorskip("jsonschema")
    prev = {"1": row("1", 100, 5)}
    ch = mc.diff(prev, [row("1", 80, 5), row("5", 7, 2, "top-deals")])
    p = mc.notify_payload(ch, "2026-12-19T18:00:00Z", {"1"})
    assert p["priority"] == "warn" and p["channels"] == ["phone"]
    env = {"specversion": "1.0", "id": "x", "source": "/nervous-bus", "type": "bus.notify.v1",
           "datacontenttype": "application/json", "time": "2026-12-19T18:00:00Z", "data": p}
    jsonschema.validate(env, NOTIFY_SCHEMA)
    assert len(p["summary"]) <= 140


def test_notify_none_for_quiet_changes():
    ch = mc.diff({"1": row("1", 100, 5)}, [row("1", 100, 9)])
    assert [c["kind"] for c in ch] == ["stock_change"]
    assert mc.notify_payload(ch, "2026-12-19T18:00:00Z") is None


class FakeOrca:
    """Stands in for the orca CLI. Pages map a url fragment to the html the tab shows."""

    def __init__(self, pages):
        self.pages, self.calls, self.url = pages, [], None

    def __call__(self, args, timeout=60):
        self.calls.append(list(args))
        verb = args[0]
        if verb == "tab" and args[1] == "create":
            self.url = args[args.index("--url") + 1]
            return json.dumps({"ok": True, "result": {"browserPageId": "P1"}})
        if verb == "goto":
            self.url = args[args.index("--url") + 1]
            return json.dumps({"ok": True, "result": {}})
        if verb == "tab" and args[1] == "close":
            return json.dumps({"ok": True, "result": {}})
        if verb == "eval":
            expr = args[args.index("--expression") + 1]
            html = self.html()
            if expr == mc.READY_JS:
                return json.dumps({"ok": True, "result": {"result": json.dumps(
                    {"n": html.count('class="product_wrapper"'), "t": "t", "done": not html, "u": self.url})}})
            return json.dumps({"ok": True, "result": {"result": html}})
        raise AssertionError(args)

    def html(self):
        for frag, h in self.pages.items():
            if frag in self.url:
                return h
        return ""


def page(*rows):
    out = ["<ul>"]
    for r in rows:
        out.append(f'<li class="product_wrapper"><a data-name="{r["name"]}" data-id="{r["sku"]}" '
                   f'data-price="{r["price"]}" href="/product/{r["sku"]}/x"></a>'
                   f'<span class="inventoryCnt">{r["stock_text"]}</span></li>')
    out.append("</ul>")
    return "\n".join(out)


@pytest.fixture
def store(tmp_path):
    s = mc.Store(tmp_path / "mc")
    s.save_watchlist([{"kind": "sku", "value": "691349", "query": "9950x3d"}, {"kind": "query", "value": "990 pro"}])
    return s


def run_scan(store, orca, published, **kw):
    kw.setdefault("is_gaming", lambda: False)
    return mc.scan(store, lambda: mc.Browser(orca, sleep=lambda s: None), sleep=lambda s: None,
                   pub=published.append, **kw)


def test_scan_baseline_then_changes_one_tab(store):
    pub = []
    pages = {"Ntt=9950x3d": page(row("691349", 559.99, 25, text="25+ IN STOCK"), row("7", 1, 1)),
             "Ntt=990": page(row("11", 300, 0)),
             "Top+Deals": page(row("21", 90, 3)), "Specials": "", "clearance-outlet": ""}
    orca = FakeOrca(pages)
    r1 = run_scan(store, orca, pub)
    assert r1["baseline"] and r1["changes"] == [] and pub == []
    assert r1["items"] == 3, "the sku entry keeps only its own sku"
    creates = [c for c in orca.calls if c[:2] == ["tab", "create"]]
    closes = [c for c in orca.calls if c[:2] == ["tab", "close"]]
    assert len(creates) == 1 and len(closes) == 1 and r1["page_loads"] == r1["pages"]
    assert len(store.snap.read_text().splitlines()) == 3

    pages["Ntt=9950x3d"] = page(row("691349", 499.99, 25, text="25+ IN STOCK"))
    pages["Ntt=990"] = page(row("11", 300, 2))
    pages["Top+Deals"] = page(row("21", 90, 3), row("22", 40, 9))
    orca2 = FakeOrca(pages)
    r2 = run_scan(store, orca2, pub, force=True)
    kinds = sorted((c["sku"], c["kind"]) for c in r2["changes"])
    assert kinds == [("11", "restock"), ("22", "new_deal"), ("691349", "price_drop")]
    assert "1 restock" in pub[0]["summary"] or "1 price drop" in pub[0]["summary"]

    store.save_watchlist(store.watchlist() + [{"kind": "query", "value": "brand new query"}])
    pages["brand+new+query"] = page(row("77", 1, 1))
    r3 = run_scan(store, FakeOrca(pages), [], force=True)
    assert r3["changes"] == [], "a source seen for the first time only sets its baseline"
    assert "77" in store.latest()
    assert r2["published"] and len(pub) == 1 and pub[0]["priority"] == "warn"
    assert store.latest()["691349"]["price"] == 499.99


def test_scan_skips_while_gaming_and_inside_the_hour(store):
    pub = []
    orca = FakeOrca({})
    assert "gaming" in run_scan(store, orca, pub, is_gaming=lambda: True)["skipped"]
    assert orca.calls == [], "a skipped scan never opens a tab"
    run_scan(store, orca, pub)
    orca2 = FakeOrca({})
    assert "minutes ago" in run_scan(store, orca2, pub)["skipped"]
    assert orca2.calls == []
    assert run_scan(store, orca2, pub, force=True).get("skipped") is None


def test_page_error_is_reported_and_tab_closed(store):
    class Boom(FakeOrca):
        def __call__(self, args, timeout=60):
            if args[0] == "eval":
                raise mc.McError("orca eval failed: x", 4)
            return super().__call__(args, timeout)
    orca = Boom({})
    mc.PAGE_TIMEOUT_S, old = 0, mc.PAGE_TIMEOUT_S
    try:
        r = run_scan(store, orca, [])
    finally:
        mc.PAGE_TIMEOUT_S = old
    assert r["errors"] and r["items"] == 0
    assert any(c[:2] == ["tab", "close"] for c in orca.calls)
    assert "last_scan_ts" in store.state()


def test_watch_add_rm_and_show(store, capsys):
    mc.main(["--home", str(store.root), "watch", "add", "RTX 5090"])
    mc.main(["--home", str(store.root), "watch", "add", "123456", "--sku", "--query", "thing q", "--label", "thing"])
    w = store.watchlist()
    assert {"kind": "query", "value": "RTX 5090"} in w and {"kind": "sku", "value": "123456", "query": "thing q", "label": "thing"} in w
    assert mc.main(["--home", str(store.root), "watch", "add", "5", "--sku"]) == 2
    assert mc.main(["--home", str(store.root), "watch", "rm", "rtx 5090"]) == 0
    assert mc.main(["--home", str(store.root), "watch", "rm", "nope"]) == 1
    store.commit([row("1", 5, 3), row("2", 6, 0)], {})
    capsys.readouterr()
    mc.main(["--home", str(store.root), "show", "item", "--in-stock"])
    out = json.loads(capsys.readouterr().out)
    assert [i["sku"] for i in out["items"]] == ["1"]


def test_plan_covers_watch_and_deal_pages():
    pages = mc.plan(mc.DEFAULT_WATCH)
    srcs = [p["source"] for p in pages]
    assert "top-deals" in srcs and "specials" in srcs and "clearance" in srcs
    assert all("storeid=181" in p["url"] for p in pages)
    assert pages[0]["only_sku"] == "691349" and "Ntt=Ryzen+9+9950X3D" in pages[0]["url"]
    assert len(mc.DEFAULT_WATCH) == 8
