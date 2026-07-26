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

STATE = {"last_ok": None, "last_error": None, "runs": 0, "alerts_sent": 0,
         "latest_hits": [], "last_attempt": None, "source_errors": []}


# ---------------------------------------------------------------- alerts

def ensure_tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY, sku_url TEXT NOT NULL, price REAL,
        reason TEXT, sent_at TEXT NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sku ON alerts(sku_url, sent_at)")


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


def send_alert(hits):
    body_lines = []
    for r, why in hits:
        body_lines.append(
            f"{r['model'] or r['family']} {r['capacity_tb']:.0f}TB {r['interface']} "
            f"— ${r['price']:.2f} (${r['price_per_tb']:.2f}/TB) "
            f"[{r['condition']}, {r['source']}]\n  {why}\n  {r['url']}")
    body = "\n\n".join(body_lines)
    title = f"drive-sweep: {len(hits)} target hit(s)"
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
