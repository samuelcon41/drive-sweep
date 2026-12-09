#!/usr/bin/env python3
"""Phase 2 monitor: poll the drive sweep every ~6h and alert on target hits.

Alert conditions (any):
  1. price_per_tb <= buy_at_per_tb
  2. price drop >= 8% vs that SKU's trailing 7-day low
  3. preferred-family SKU newly in stock after being out of stock
De-dupe: one alert per SKU per price level per 72h (alerts table).

Delivery via Apprise; APPRISE_URL read from env. Empty/missing URL = dry-run
(alerts logged, not sent) so the loop is testable before credentials exist.

Env: APPRISE_URL, POLL_HOURS (6), JITTER_MIN (30), HEALTH_PORT (8790),
     POLL_ONCE=1 (single pass, for tests), DRIVE_SWEEP_DATA (data dir).
"""

import json
import logging
import os
import random
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sweep

log = logging.getLogger("monitor")
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

POLL_HOURS = float(os.environ.get("POLL_HOURS", "6"))
JITTER_MIN = float(os.environ.get("JITTER_MIN", "30"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "8790"))
APPRISE_URL = os.environ.get("APPRISE_URL", "").strip()
DEDUPE_HOURS = 72
DROP_PCT = 0.08

# --- market trend alert (added 2026-09-27 22:45 PDT, Hardware-chat) ------------
# Sam's ruling that night: "Keep taking data, leave the target as is, let me know
# when prices START TO DROP no matter how long it takes." The per-SKU rule above
# catches one listing twitching; this watches the market FLOOR per capacity class
# and fires when it moves down in a sustained way, long before $21/TB.
MARKET_CAPS = (16, 18, 20, 22)      # TB classes Sam would buy for parity (>16 preferred)
MARKET_WINDOW_DAYS = 28             # baseline = median of the trailing daily floors
MARKET_DROP_PCT = 0.07              # floor must sit >= 7% under that baseline
MARKET_CONFIRM_HOURS = 20           # same listing seen at that price >= 20 h earlier (kills 1-day flash sales; backtest 09-21)
MARKET_DEDUPE_DAYS = 14             # one alert per class per 14 d ...
MARKET_REARM_PCT = 0.05             # ... unless the floor fell another 5%

STATE = {"last_ok": None, "last_error": None, "runs": 0, "alerts_sent": 0,
         "latest_hits": [], "last_attempt": None, "source_errors": []}


# ---------------------------------------------------------------- alerts

def ensure_tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY, sku_url TEXT NOT NULL, price REAL,
        reason TEXT, sent_at TEXT NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sku ON alerts(sku_url, sent_at)")
    # 2026-09-27: observations reached 11M rows; trailing_low() by url was a 17 s
    # full scan per record. Both indexes were built by hand that night; these
    # keep them present if the DB is ever recreated.
    con.execute("CREATE INDEX IF NOT EXISTS idx_obs_url_time ON observations(url, fetched_at)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_obs_date_cap ON observations(run_date, capacity_tb, in_stock, included)")


def already_alerted(con, url, price):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=DEDUPE_HOURS)).isoformat()
    row = con.execute(
        """SELECT 1 FROM alerts WHERE sku_url=? AND sent_at>? AND
           ABS(price-?) < 0.005 LIMIT 1""", (url, cutoff, price)).fetchone()
    return row is not None


def trailing_low(con, url, days=7):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    row = con.execute(
        """SELECT MIN(price) FROM observations WHERE url=? AND fetched_at>?
           AND price > 0""", (url, cutoff)).fetchone()
    return row[0] if row else None


def previously_oos(con, url):
    rows = con.execute(
        """SELECT in_stock FROM observations WHERE url=?
           ORDER BY id DESC LIMIT 2""", (url,)).fetchall()
    # rows[0] is this run's observation; rows[1] the prior one
    return len(rows) == 2 and rows[1][0] == 0


def evaluate(con, kept, cfg):
    """Return [(record, reason)] for records meeting any alert condition."""
    hits = []
    for r in kept:
        if not r["in_stock"]:
            continue
        reasons = []
        if r["price_per_tb"] <= cfg["buy_at_per_tb"]:
            reasons.append(f"${r['price_per_tb']:.2f}/TB <= ${cfg['buy_at_per_tb']:.2f} target")
        low = trailing_low(con, r["url"])
        if low and r["price"] <= low * (1 - DROP_PCT):
            reasons.append(f"price ${r['price']:.2f} is {(1 - r['price']/low)*100:.0f}% under 7-day low ${low:.2f}")
        if r["preferred"] and previously_oos(con, r["url"]):
            reasons.append("preferred model back in stock")
        if reasons:
            hits.append((r, "; ".join(reasons)))
    return hits


def market_floor_hits(con, kept, cfg):
    """Market-level 'prices are starting to drop' detector.

    For each capacity class: this poll's in-stock floor $/TB vs the median of the
    trailing MARKET_WINDOW_DAYS daily floors (today excluded). Fires when the floor
    sits >= MARKET_DROP_PCT under that median AND the same listing was already at
    that price >= MARKET_CONFIRM_HOURS ago (so a one-poll parse glitch cannot fire
    it). Returns [(record, reason)]; the record is the floor listing itself so
    send_alert() formats it like any other hit. Dedupe key = 'market:<cap>TB'.
    """
    hits = []
    now = datetime.now(timezone.utc)
    today = datetime.now().date().isoformat()
    start = (datetime.now() - timedelta(days=MARKET_WINDOW_DAYS)).date().isoformat()
    for cap in MARKET_CAPS:
        cands = [r for r in kept if r["in_stock"] and r.get("included", True)
                 and r["capacity_tb"] == cap and r["price_per_tb"]]
        if not cands:
            continue
        best = min(cands, key=lambda r: r["price_per_tb"])
        daily = sorted(row[0] for row in con.execute(
            """SELECT MIN(price_per_tb) FROM observations WHERE capacity_tb=? AND in_stock=1
               AND included=1 AND run_date>=? AND run_date<? GROUP BY run_date""",
            (cap, start, today)) if row[0])
        if len(daily) < 10:            # not enough history to call a trend
            continue
        med = daily[len(daily) // 2]
        if best["price_per_tb"] > med * (1 - MARKET_DROP_PCT):
            continue
        confirmed = con.execute(
            """SELECT 1 FROM observations WHERE url=? AND in_stock=1 AND price_per_tb<=?
               AND fetched_at<=? AND fetched_at>=? LIMIT 1""",
            (best["url"], best["price_per_tb"] + 0.005,
             (now - timedelta(hours=MARKET_CONFIRM_HOURS)).isoformat(),
             (now - timedelta(hours=48)).isoformat())).fetchone()
        if not confirmed:
            continue
        key = f"market:{cap:.0f}TB"
        prev = con.execute("SELECT price, sent_at FROM alerts WHERE sku_url=? ORDER BY sent_at DESC LIMIT 1",
                           (key,)).fetchone()
        if prev and prev[1] > (now - timedelta(days=MARKET_DEDUPE_DAYS)).isoformat() \
                and best["price_per_tb"] > prev[0] * (1 - MARKET_REARM_PCT):
            continue
        low60 = con.execute(
            """SELECT MIN(price_per_tb) FROM observations WHERE capacity_tb=? AND in_stock=1
               AND included=1 AND run_date>=?""",
            (cap, (datetime.now() - timedelta(days=60)).date().isoformat())).fetchone()[0]
        why = (f"MARKET: {cap:.0f}TB floor ${best['price_per_tb']:.2f}/TB is "
               f"{(1 - best['price_per_tb'] / med) * 100:.0f}% under the {MARKET_WINDOW_DAYS}-day "
               f"median floor ${med:.2f}/TB"
               + (" — new 60-day low" if low60 is not None and best["price_per_tb"] <= low60 + 0.005 else "")
               + f"; buy target unchanged at ${cfg['buy_at_per_tb']:.2f}/TB")
        hits.append((dict(best, _market_key=key), why))
    return hits


def write_rollup(con):
    """Daily-floor rollup (2026-09-28, Hardware-chat): one CSV row per run_date x
    capacity x source = the cheapest in-stock, in-window listing that day. A few
    thousand rows for the whole history, rewritten after every poll to
    /data/daily_floors.csv. The mini pulls it nightly into Claude Drive so the
    part of the history that matters is under Backblaze even though the raw
    database lives on Tower's unprotected array."""
    import csv
    path = os.path.join(os.environ.get("DRIVE_SWEEP_DATA", "/data"), "daily_floors.csv")
    tmp = path + ".tmp"
    q = """SELECT o.run_date, o.capacity_tb, o.source, MIN(o.price) AS price,
                  MIN(o.price_per_tb) AS price_per_tb,
                  (SELECT model FROM observations m WHERE m.run_date=o.run_date AND m.capacity_tb=o.capacity_tb
                     AND m.source=o.source AND m.in_stock=1 AND m.included=1 ORDER BY m.price LIMIT 1) AS model
           FROM observations o WHERE o.in_stock=1 AND o.included=1 AND o.price>0
           GROUP BY o.run_date, o.capacity_tb, o.source ORDER BY o.run_date, o.capacity_tb, o.source"""
    try:
        with open(tmp, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["run_date", "capacity_tb", "source", "min_price", "min_price_per_tb", "model"])
            n = 0
            for row in con.execute(q):
                w.writerow(row); n += 1
        os.replace(tmp, path)
        log.info("rollup: %d daily-floor rows -> %s", n, path)
    except Exception as e:                      # never let the rollup break the poll
        log.error("rollup failed: %s", e)


def send_alert(hits, title=None):
    body_lines = []
    for r, why in hits:
        body_lines.append(
            f"{r['model'] or r['family']} {r['capacity_tb']:.0f}TB {r['interface']} "
            f"— ${r['price']:.2f} (${r['price_per_tb']:.2f}/TB) "
            f"[{r['condition']}, {r['source']}]\n  {why}\n  {r['url']}")
    body = "\n\n".join(body_lines)
    title = title or f"drive-sweep: {len(hits)} target hit(s)"
    if not APPRISE_URL:
        log.warning("DRY-RUN (no APPRISE_URL) — would send:\n%s\n%s", title, body)
        return True
    import apprise
    ap = apprise.Apprise()
    ap.add(APPRISE_URL)
    ok = ap.notify(title=title, body=body)
    if not ok:
        log.error("apprise notify FAILED")
    return ok


# ---------------------------------------------------------------- health

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            # LIVENESS, not data freshness. This endpoint drives the container
            # healthcheck, and autoheal restarts whatever it calls unhealthy —
            # so a remote source returning 403 must NOT show up as unhealthy.
            # Restarting the poller cannot fix someone else's web server, and
            # doing it every ~12 min got drive-sweep bot-blocked by a second
            # source (2026-07-19 → 07-26, 803 restarts). Unhealthy here means
            # only "the poll loop itself is wedged": no attempt completed in
            # well over one poll interval. Source breakage is reported in the
            # body (and by the sweep's own error logs), never by the status.
            wedged = (STATE["last_attempt"] is None or
                      time.time() - STATE["last_attempt"] > (POLL_HOURS * 2 + 2) * 3600)
            data_stale = (STATE["last_ok"] is None or
                          time.time() - STATE["last_ok"] > (POLL_HOURS * 2 + 2) * 3600)
            code = 503 if wedged else 200
            payload = {"status": "wedged" if wedged
                       else ("degraded" if data_stale or STATE["source_errors"] else "ok"),
                       "runs": STATE["runs"], "alerts_sent": STATE["alerts_sent"],
                       "last_ok_epoch": STATE["last_ok"],
                       "last_attempt_epoch": STATE["last_attempt"],
                       "source_errors": STATE["source_errors"],
                       "last_error": STATE["last_error"]}
        elif self.path == "/latest.json":
            code, payload = 200, {"hits": STATE["latest_hits"],
                                  "generated": STATE["last_ok"]}
        else:
            code, payload = 404, {"error": "not found"}
        blob = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def log_message(self, *a):  # keep container logs for sweep events only
        pass


def start_health_server():
    srv = ThreadingHTTPServer(("0.0.0.0", HEALTH_PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("health server on :%d (/healthz, /latest.json)", HEALTH_PORT)


# ---------------------------------------------------------------- loop

def poll_once():
    cfg = sweep.load_targets(sweep.ROOT / "targets.yaml")
    fresh = os.environ.get("MONITOR_FRESH", "1") == "1"
    kept, notes = sweep.run_once(cfg, fresh=fresh)
    for n in notes:
        if any(k in n for k in ("FAILED", "returned 0", "empty", "stopped")):
            log.error("sweep note: %s", n)
        else:
            log.info("sweep note: %s", n)
    # A blocked or broken source is a DEGRADED poll, not a failed one: the other
    # sources' records are still worth evaluating and alerting on. Only a sweep
    # that yielded nothing at all is treated as an error, since that points at
    # something systemic (config, network, DB) rather than one site's 403.
    source_errors = [n for n in notes if "FAILED" in n or "returned 0" in n]
    STATE["source_errors"] = source_errors

    con = sqlite3.connect(sweep.DB)
    ensure_tables(con)
    hits = evaluate(con, kept, cfg)
    fresh_hits = [(r, why) for r, why in hits
                  if not already_alerted(con, r["url"], r["price"])]
    STATE["latest_hits"] = [
        {"model": r["model"], "family": r["family"], "capacity_tb": r["capacity_tb"],
         "interface": r["interface"], "price": r["price"],
         "price_per_tb": r["price_per_tb"], "condition": r["condition"],
         "source": r["source"], "url": r["url"], "reason": why}
        for r, why in hits]
    log.info("%d records kept, %d alert-worthy, %d fresh (not deduped)",
             len(kept), len(hits), len(fresh_hits))
    if fresh_hits and send_alert(fresh_hits) and APPRISE_URL:
        # dry-runs (no APPRISE_URL) skip dedupe bookkeeping so the first
        # real delivery isn't suppressed by an earlier test pass
        now = datetime.now(timezone.utc).isoformat()
        con.executemany(
            "INSERT INTO alerts (sku_url, price, reason, sent_at) VALUES (?,?,?,?)",
            [(r["url"], r["price"], why, now) for r, why in fresh_hits])
        con.commit()
        STATE["alerts_sent"] += len(fresh_hits)
    # market trend ("prices starting to drop") — separate email, own dedupe key
    mhits = market_floor_hits(con, kept, cfg)
    STATE["latest_market"] = [
        {"capacity_tb": r["capacity_tb"], "price_per_tb": r["price_per_tb"], "price": r["price"],
         "source": r["source"], "url": r["url"], "reason": why} for r, why in mhits]
    if mhits:
        caps = ", ".join(f"{r['capacity_tb']:.0f}TB ${r['price_per_tb']:.2f}/TB" for r, _ in mhits)
        log.info("MARKET drop detected: %s", caps)
        if send_alert(mhits, title=f"drive-sweep: PRICES DROPPING — {caps}") and APPRISE_URL:
            now = datetime.now(timezone.utc).isoformat()
            con.executemany(
                "INSERT INTO alerts (sku_url, price, reason, sent_at) VALUES (?,?,?,?)",
                [(r["_market_key"], r["price_per_tb"], why, now) for r, why in mhits])
            con.commit()
            STATE["alerts_sent"] += len(mhits)
    write_rollup(con)
    con.close()
    if source_errors:
        log.error("poll DEGRADED — %d source(s) failed, %d records still kept: %s",
                  len(source_errors), len(kept), "; ".join(source_errors))
    if not kept:
        raise RuntimeError(
            "sweep produced no records at all: " + "; ".join(source_errors or ["no notes"]))


def main():
    start_health_server()
    once = os.environ.get("POLL_ONCE") == "1"
    while True:
        STATE["runs"] += 1
        # Stamped before the poll and again after, so /healthz can tell "the
        # loop is running but a source is blocked" from "the loop is wedged".
        STATE["last_attempt"] = time.time()
        try:
            poll_once()
            STATE["last_ok"] = time.time()
            STATE["last_error"] = None
        except Exception as e:  # noqa: BLE001 — loop must survive; log loudly
            STATE["last_error"] = repr(e)
            log.exception("poll failed")
        STATE["last_attempt"] = time.time()
        if once:
            sys.exit(0 if STATE["last_error"] is None else 1)
        sleep_s = POLL_HOURS * 3600 + random.uniform(-1, 1) * JITTER_MIN * 60
        log.info("next poll in %.1f h", sleep_s / 3600)
        time.sleep(sleep_s)


if __name__ == "__main__":
    main()
