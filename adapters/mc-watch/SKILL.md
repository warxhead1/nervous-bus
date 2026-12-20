---
name: mc-watch
description: Track Micro Center Denver (store 181) stock and prices from Orca's embedded browser. Use to see what is on the shelf before driving there, to catch flash sales on Top Deals, Specials and Clearance, or to edit the watchlist. JSON on stdout. Not for other stores or for buying.
---

# mc-watch

Micro Center has no public API and plain HTTP gets a 403, so `mc-watch` loads pages in Orca's embedded browser and parses `li.product_wrapper` rows (`data-id` is the SKU, `.inventoryCnt` the stock). Run it from `adapters/mc-watch/`. Stdlib Python only.

| Question | Command |
|---|---|
| What is on the shelf for X | `mc-watch show "990 pro"` (`--in-stock`, `--limit N`) |
| Scan now | `mc-watch scan` (`--force` skips the hourly cap, `--no-publish`, `--only top-deals`) |
| Edit the watchlist | `mc-watch watch add "RTX 5090"`, `watch add 691349 --sku --query "Ryzen 9 9950X3D"` (the site searches the printed SKU, so a SKU entry needs the words that list it), `watch rm "RTX 5090"`, `watch list` |

`scan` writes every row it sees to `snapshots.jsonl` (sku, name, price, was, stock, stock_text, source, url, ts) and the newest row per SKU to `latest.json`, both under `/home/eric/data2/mc-watch/` (`$MC_WATCH_HOME` or `--home` overrides). It prints the changes against the last scan: `new_deal`, `new_watch`, `price_drop`, `price_rise`, `restock`, `sold_out`, `stock_change`. A source seen for the first time only sets its baseline.

The watchlist seeds on first use: SKU 691349 (Ryzen 9 9950X3D), Samsung 990 PRO 4TB, 990 EVO Plus 4TB, WD SN850X 4TB, 360mm AIO, Noctua NH-D15, dual tower air coolers and DDR5 64GB kits. Deal pages: Top Deals, Specials and the first Overstock list linked from the Clearance page.

## Politeness and gaming

- One reusable Orca tab per scan, closed at the end. A few seconds (4 to 8) between page loads, and at most one scan every 55 minutes.
- A scan prints `{"skipped": ...}` and exits 0 while `pgrep -f '[P]athOfExileSteam'` matches. `--allow-gaming` overrides it for a manual proof only.

## Hearth

Notable changes (`new_deal`, `new_watch`, `price_drop`, `restock`, `sold_out`) publish one `bus.notify.v1` through `nervous publish` with `channels: ["phone"]`, `source_project: mc-watch`, the top item as `deep_link` and the full list in `body`. Hearth already routes that channel. Priority is `warn` when a watched SKU restocks or drops, else `info`. No new schema.

## Timer

`systemd/mc-watch.{service,timer}`: hourly 08:00 to 21:00 America/Denver, `Nice=19`.

```
systemctl --user link ~/projects/nervous-bus/adapters/mc-watch/systemd/mc-watch.service ~/projects/nervous-bus/adapters/mc-watch/systemd/mc-watch.timer
systemctl --user enable --now mc-watch.timer
systemctl --user list-timers mc-watch.timer
```

Tests: `python3 -I -m pytest adapters/mc-watch/test_mc_watch.py` (saved results page and a fake Orca runner, no network).
