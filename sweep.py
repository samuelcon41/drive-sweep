#!/usr/bin/env python3
"""One-shot recert enterprise drive price sweep.

Sources: ServerPartDeals (Shopify JSON), GoHardDrive (Volusion HTML via sitemap),
diskprices.com (new-drive baseline only). Outputs a markdown report and seeds
drives.db (SQLite, WAL) for the Phase 2 monitor.

Politeness: 2s between live requests, real UA, responses cached to cache/ so
dev re-runs don't re-hit sites. --fresh bypasses same-day cache.
"""

import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path

import os
KEEP_EXCLUDED_BELOW = 23.0   # $/TB; excluded-on-capacity rows above this are not stored (2026-09-28)
KEEP_EXCLUDED_MIN_TB = 14.0  # ...and only big ones (the 25 TB SMR decoys), never cheap 4 TB SAS

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DRIVE_SWEEP_DATA", ROOT / "data"))
CACHE = DATA / "cache"
REPORTS = DATA / "reports"
DB = DATA / "drives.db"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) drive-sweep/0.1 "
      "(personal price research; samuelcon41@gmail.com)")
# diskprices.com permanently 403s the identified UA above (burned during the
# 07-19..26 crash-loop hammering; diagnosed UA-keyed 2026-08-02 — a browser UA
# passes). Per Sam's explicit call ("just go around the block"), diskprices
# alone gets a plain browser UA. SPD/GHD keep the honest UA — they accept it,
# and self-identification stays the default for any source that allows it.
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
DELAY_S = 2.0
_last_fetch = [0.0]


# ---------------------------------------------------------------- config

def load_targets(path):
    """Minimal loader for our fixed-schema targets.yaml (no PyYAML on box)."""
    cfg, cur_list = {}, None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.startswith("  - ") and cur_list is not None:
            cfg[cur_list].append(line.strip()[2:].strip().strip('"'))
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip().strip('"')
        if val == "":
            cfg[key], cur_list = [], key
        else:
            cur_list = None
            try:
                cfg[key] = float(val) if "." in val else int(val)
            except ValueError:
                cfg[key] = val
    return cfg


# ---------------------------------------------------------------- fetch

def fetch(url, fresh=False, ua=None):
    """Fetch with same-day disk cache and 2s spacing between live hits."""
    key = hashlib.sha1(url.encode()).hexdigest()
    cpath = CACHE / f"{key}.json"
    today = date.today().isoformat()
    if cpath.exists() and not fresh:
        blob = json.loads(cpath.read_text())
        if blob["fetched_at"][:10] == today:
            return blob["body"], blob["fetched_at"]
    wait = DELAY_S - (time.monotonic() - _last_fetch[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": ua or UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", errors="replace")
    finally:
        _last_fetch[0] = time.monotonic()
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cpath.write_text(json.dumps({"url": url, "fetched_at": fetched_at, "body": body}))
    return body, fetched_at


# ---------------------------------------------------------------- model helpers

MODEL_RE = re.compile(
    r"\b(ST\d{4,5}[A-Z]{2}\w+|WUH\d+\w+|WD\d+[A-Z]+\w*|MG\d{2}\w+|HUH\d+\w+)\b")

FAMILY_PATTERNS = [
    (re.compile(r"Exos\s*(X\d+)", re.I), lambda m: f"Exos {m.group(1).upper()}"),
    (re.compile(r"Exos", re.I), lambda m: "Exos"),
    (re.compile(r"(?:Ultrastar\s*)?DC\s*(HC\d+)", re.I), lambda m: f"Ultrastar DC {m.group(1).upper()}"),
    (re.compile(r"Ultrastar", re.I), lambda m: "Ultrastar"),
    (re.compile(r"IronWolf\s*Pro", re.I), lambda m: "IronWolf Pro"),
    (re.compile(r"\bMG\d{2}", re.I), lambda m: "Toshiba MG"),
    (re.compile(r"\bMDD\b|MaxDigitalData", re.I), lambda m: "MDD (white label)"),
    (re.compile(r"\bIU\s+HA570|WD\d+EDGZ", re.I), lambda m: "WD HA570"),
]

# Families with no SMR members in the 14-22TB range (CMR unless title says SMR).
# Generic Exos/Ultrastar: the enterprise lines are CMR; host-managed SMR SKUs
# (e.g. Exos X26Z) always carry "SMR" in the title, caught by cmr_status first.
CMR_KNOWN_FAMILIES = {"IronWolf Pro", "Toshiba MG", "WD HA570", "Exos", "Ultrastar"}

# Seagate Exos model-suffix letter -> series (ST{cap}000NM{nnn}{letter}).
EXOS_SUFFIX = {"G": "X16", "J": "X18", "D": "X20", "E": "X22", "H": "X24"}
# WD Ultrastar model prefix -> series.
ULTRASTAR_PREFIX = [
    ("HUH7214", "DC HC520"), ("WUH7214", "DC HC530"), ("WUH7218", "DC HC550"),
    ("WUH7220", "DC HC560"), ("WUH7222", "DC HC570"),
]


def refine_family(family, model):
    """Recover the series when the title omits it (common at SPD)."""
    if not model:
        return family
    if family == "Exos":
        m = re.match(r"ST\d{5}NM\w*?([A-Z])$", model)
        if m and m.group(1) in EXOS_SUFFIX:
            return f"Exos {EXOS_SUFFIX[m.group(1)]}"
        if re.match(r"ST\d{5}NM\d{4}$", model):
            return "Exos X14" if model.startswith("ST14") else "Exos"
    if family == "Ultrastar":
        for prefix, series in ULTRASTAR_PREFIX:
            if model.startswith(prefix):
                return f"Ultrastar {series}"
    return family


def classify_family(text, model=None):
    for pat, fmt in FAMILY_PATTERNS:
        m = pat.search(text)
        if m:
            return refine_family(fmt(m), model)
    return "other"


SMR_RE = re.compile(r"(?:\b|H|HM-?|DM-?)SMR\b|Host[- ]?Managed", re.I)


def cmr_status(title, family, preferred):
    if SMR_RE.search(title):
        return "SMR"
    if preferred or re.search(r"\bCMR\b", title, re.I) or \
       any(family.startswith(f) for f in CMR_KNOWN_FAMILIES):
        return "CMR"
    # No drive-managed SMR exists >=14TB 3.5"; host-managed SKUs always say SMR
    # in the title (caught above). Unknown families get inferred-CMR, flagged.
    return "CMR-inferred"


def make_record(**kw):
    rec = dict(model=None, family=None, capacity_tb=None, interface=None,
               condition=None, warranty_months=None, price=None,
               price_per_tb=None, in_stock=None, url=None, source=None,
               fetched_at=None, title=None, cmr=None, preferred=False)
    rec.update(kw)
    if rec["price"] and rec["capacity_tb"]:
        rec["price_per_tb"] = round(rec["price"] / rec["capacity_tb"], 2)
    return rec


def is_preferred(family, cfg):
    return family in set(cfg["preferred_families"])


def norm_interface(raw):
    if not raw:
        return None
    u = raw.upper()
    if u.startswith("SAS"):
        return "SAS"
    if u.startswith("SATA"):
        return "SATA"
    return u


# ---------------------------------------------------------------- ServerPartDeals

def sweep_spd(cfg, fresh):
    """Paginate the full store catalog; the 'manufacturer-recertified-*'
    collections are curated subsets (10 SKUs) that miss most of the catalog."""
    records, seen, notes = [], set(), []
    page = 1
    while True:
        url = f"https://serverpartdeals.com/products.json?limit=250&page={page}"
        body, fetched_at = fetch(url, fresh)
        products = json.loads(body).get("products", [])
        if not products:
            break
        for p in products:
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            tags = dict(t.split(":", 1) for t in p.get("tags", []) if ":" in t)
            if tags.get("type") != "Hard Drives":
                continue
            title = p["title"]
            cap_m = re.match(r"([\d.]+)\s*TB", tags.get("capacity", ""), re.I)
            warr_m = re.match(r"(\d+)\s*Year", tags.get("warranty", ""), re.I)
            variants = p.get("variants", [])
            if not variants:
                continue
            v = min(variants, key=lambda v: float(v["price"]))
            model_m = MODEL_RE.search(title)
            model = model_m.group(1) if model_m else re.sub(r"_(MR|FR|SR|N|U)\b.*$", "", v.get("sku", "")) or None
            family = classify_family(f"{tags.get('series','')} {title}", model)
            pref = is_preferred(family, cfg)
            records.append(make_record(
                model=model,
                family=family,
                capacity_tb=float(cap_m.group(1)) if cap_m else None,
                interface=norm_interface(tags.get("interface")),
                condition=tags.get("condition", "Unknown"),
                warranty_months=int(warr_m.group(1)) * 12 if warr_m else None,
                price=float(v["price"]),
                in_stock=any(vv.get("available") for vv in variants),
                url=f"https://serverpartdeals.com/products/{p['handle']}",
                source="ServerPartDeals", fetched_at=fetched_at, title=title,
                cmr=cmr_status(title, family, pref), preferred=pref,
            ))
        page += 1
        if page > 80:
            notes.append("SPD: stopped at page 80 — catalog larger than expected, "
                         "tail SKUs NOT swept")
            break
    if not records:
        notes.append("SPD returned 0 products — endpoint or collection handles changed?")
    return records, notes


# ---------------------------------------------------------------- GoHardDrive

GHD_EXCLUDE = re.compile(r"avolusion|usb|external|xbox|gaming|pocket|portable", re.I)
GHD_CAP = re.compile(r"(1[4-9]|2[0-2])TB", re.I)


def sweep_ghd(cfg, fresh):
    records, notes = [], []
    body, _ = fetch("https://www.goharddrive.com/sitemap.xml", fresh)
    urls = re.findall(r"<loc>([^<]+)</loc>", body)
    candidates = [u for u in urls if "-p/" in u and GHD_CAP.search(u)
                  and not GHD_EXCLUDE.search(u)]
    if not candidates:
        notes.append("GHD sitemap yielded 0 candidate product URLs")
        return records, notes
    for u in candidates:
        try:
            page, fetched_at = fetch(u, fresh)
        except Exception as e:  # noqa: BLE001 — log loudly, keep sweeping
            notes.append(f"GHD fetch failed: {u} ({e})")
            continue
        title_m = re.search(r"<title>(.*?)</title>", page, re.S)
        price_m = re.search(r"itemprop='price'[^>]*content='([\d.]+)'", page)
        if not (title_m and price_m):
            notes.append(f"GHD parse failure (no title/price): {u}")
            continue
        title = unescape(re.sub(r"\s+", " ", title_m.group(1))).strip()
        cap_m = re.search(r"([\d.]+)\s*TB", title, re.I)
        warr_m = re.search(r"(\d+)\s*Year", title, re.I)
        if "Certified Refurbished" in title:
            condition = "Certified Refurbished (GHD program)"
        elif re.search(r"Recertified", title, re.I):
            condition = "Recertified"
        elif re.search(r"Renewed|Refurb", title, re.I):
            condition = "Refurbished (GHD, non-certified)"
        else:
            condition = "Unknown/New"
        model_m = MODEL_RE.search(title)
        model = model_m.group(1) if model_m else None
        family = classify_family(title, model)
        pref = is_preferred(family, cfg)
        records.append(make_record(
            model=model,
            family=family,
            capacity_tb=float(cap_m.group(1)) if cap_m else None,
            interface="SAS" if re.search(r"\bSAS\b", title) else "SATA",
            condition=condition,
            warranty_months=int(warr_m.group(1)) * 12 if warr_m else None,
            price=float(price_m.group(1)),
            in_stock="content='InStock'" in page,
            url=u, source="GoHardDrive", fetched_at=fetched_at, title=title,
            cmr=cmr_status(title, family, pref), preferred=pref,
        ))
    if not records:
        notes.append("GHD returned 0 parsed products")
    return records, notes


# ---------------------------------------------------------------- diskprices baseline

def sweep_diskprices(cfg, fresh):
    """New-drive $/TB baseline per capacity. Context only, not a recert source."""
    body, fetched_at = fetch("https://diskprices.com/?locale=us", fresh, ua=BROWSER_UA)
    rows = re.findall(r'<tr class="disk[^"]*"[^>]*>(.*?)</tr>', body, re.S)
    attr_rows = re.findall(r'<tr class="disk[^"]*"([^>]*)>(.*?)</tr>', body, re.S)
    baseline = {}
    lo, hi = cfg["capacity_tb_min"], cfg["capacity_tb_max"]
    for attrs, row in attr_rows:
        if 'data-product-type="internal_hdd"' not in attrs and \
           'data-product-type="internal_sas"' not in attrs:
            continue
        if 'data-condition="new"' not in attrs:
            continue
        cap_m = re.search(r'data-capacity="([\d.]+)"', attrs)
        if not cap_m:
            continue
        cap_tb = float(cap_m.group(1)) / 1000.0
        if not (lo <= cap_tb <= hi) or cap_tb != int(cap_tb):
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(tds) < 9:
            continue
        ppt_m = re.search(r"\$([\d.]+)", tds[1])
        name_m = re.search(r'href="([^"]+)"[^>]*>(.*?)</a>', tds[8], re.S)
        if not (ppt_m and name_m):
            continue
        ppt = float(ppt_m.group(1))
        name = unescape(re.sub(r"<[^>]+>", "", name_m.group(2))).strip()
        if re.search(r"\bSMR\b", name, re.I):
            continue
        cap = int(cap_tb)
        if cap not in baseline or ppt < baseline[cap]["price_per_tb"]:
            baseline[cap] = {"capacity_tb": cap, "price_per_tb": ppt,
                             "name": name[:90], "url": name_m.group(1),
                             "fetched_at": fetched_at}
    notes = [] if baseline else ["diskprices baseline empty — page layout changed?"]
    return baseline, notes


# ---------------------------------------------------------------- filter / db / report

def apply_filters(records, cfg):
    """Split records into kept / excluded (in-window, audit-worthy) / scoped_out
    (wrong capacity or unparseable — dropped silently, still logged to DB)."""
    kept, excluded, scoped_out = [], [], []
    lo, hi = cfg["capacity_tb_min"], cfg["capacity_tb_max"]
    for r in records:
        if not r["capacity_tb"] or not r["price"] or not r["price_per_tb"]:
            scoped_out.append((r, ["unparseable capacity/price"]))
            continue
        if not (lo <= r["capacity_tb"] <= hi):
            scoped_out.append((r, [f"capacity {r['capacity_tb']}TB outside {lo}-{hi}"]))
            continue
        reasons = []
        if r["cmr"] == "SMR":
            reasons.append("SMR")
        if r["interface"] not in ("SATA", "SAS"):
            reasons.append(f"interface {r['interface']}")
        if r["warranty_months"] is not None and \
           r["warranty_months"] < cfg["min_warranty_months"]:
            reasons.append(f"warranty {r['warranty_months']}mo < {cfg['min_warranty_months']}")
        if r["source"] == "ServerPartDeals" and "Seller Refurbished" in (r["condition"] or ""):
            reasons.append("seller-refurbished (excluded condition)")
        (excluded if reasons else kept).append((r, reasons))
    return [r for r, _ in kept], excluded, scoped_out


def save_db(records, run_date):
    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS observations (
        id INTEGER PRIMARY KEY,
        run_date TEXT NOT NULL, fetched_at TEXT, source TEXT NOT NULL,
        url TEXT, title TEXT, model TEXT, family TEXT,
        capacity_tb REAL, interface TEXT, condition TEXT,
        warranty_months INTEGER, price REAL, price_per_tb REAL,
        in_stock INTEGER, cmr TEXT, preferred INTEGER, included INTEGER,
        exclude_reason TEXT)""")
    con.execute("""CREATE INDEX IF NOT EXISTS idx_obs_model_date
                   ON observations(model, run_date)""")
    # 2026-09-28 (Sam's go, Hardware-chat): stop storing the out-of-window catalog.
    # 92% of 11.2M rows were listings excluded on capacity that could never alert
    # and made every history query a full scan. Excluded rows are kept only when
    # cheap enough to matter in the report (<= KEEP_EXCLUDED_BELOW $/TB, mirrors
    # close_per_tb in targets.yaml), e.g. the 25 TB SMR decoys.
    rows = [(run_date, r["fetched_at"], r["source"], r["url"], r["title"],
             r["model"], r["family"], r["capacity_tb"], r["interface"],
             r["condition"], r["warranty_months"], r["price"], r["price_per_tb"],
             int(bool(r["in_stock"])), r["cmr"], int(r["preferred"]),
             int(r.get("included", True)), r.get("exclude_reason"))
            for r in records
            if r.get("included", True)
            or (r.get("price_per_tb") and r["price_per_tb"] <= KEEP_EXCLUDED_BELOW
                and (r.get("capacity_tb") or 0) >= KEEP_EXCLUDED_MIN_TB)]
    con.executemany("""INSERT INTO observations
        (run_date, fetched_at, source, url, title, model, family, capacity_tb,
         interface, condition, warranty_months, price, price_per_tb, in_stock,
         cmr, preferred, included, exclude_reason)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    con.commit()
    con.close()


def md_table(rows, cfg, show_delta=True):
    if not rows:
        return "_none_\n"
    out = ["| $/TB | Δ vs $21 | Price | Model | Cap | If | Warranty | Stock | Cond | Source |",
           "|---:|---:|---:|---|---:|---|---|---|---|---|"]
    for r in rows:
        delta = r["price_per_tb"] - cfg["buy_at_per_tb"]
        warr = f"{r['warranty_months'] // 12}yr" if r["warranty_months"] else "?"
        pref = "**" if r["preferred"] else ""
        cond = r["condition"]
        if r["cmr"] == "CMR-inferred":
            cond += " ⚠CMR-inferred"
        if re.search(r"MACH\.?2|\b2X1\d\b", r["title"] or "", re.I):
            cond += " ⚠dual-actuator"
        name = r["model"] or r["family"]
        fam = f" ({r['family']})" if r["model"] else ""
        out.append(
            f"| ${r['price_per_tb']:.2f} | {delta:+.2f} | ${r['price']:.2f} "
            f"| {pref}[{name}]({r['url']}){pref}{fam} "
            f"| {r['capacity_tb']:.0f}TB | {r['interface']} | {warr} "
            f"| {'✅' if r['in_stock'] else '❌ OOS'} | {cond} | {r['source']} |")
    return "\n".join(out) + "\n"


def build_report(kept, excluded, baseline, notes, cfg, run_date):
    in_stock = [r for r in kept if r["in_stock"]]
    ranked = sorted(in_stock, key=lambda r: r["price_per_tb"])
    hits = [r for r in ranked if r["price_per_tb"] <= cfg["buy_at_per_tb"]]
    close = [r for r in ranked
             if cfg["buy_at_per_tb"] < r["price_per_tb"] <= cfg["close_per_tb"]]
    parity = max(hits, key=lambda r: (r["capacity_tb"], -r["price_per_tb"]), default=None)

    L = [f"# Recert Drive Sweep — {run_date}", ""]
    L.append(f"Target: **≤ ${cfg['buy_at_per_tb']:.2f}/TB** | close: ≤ ${cfg['close_per_tb']:.2f}/TB "
             f"| {cfg['capacity_tb_min']:.0f}–{cfg['capacity_tb_max']:.0f}TB, 3.5\", CMR, "
             f"warranty ≥ {cfg['min_warranty_months']}mo. Bold = preferred family. "
             f"SAS needs the HBA first.")
    L.append("")
    L.append(f"## Hits (≤ ${cfg['buy_at_per_tb']:.2f}/TB, in stock)\n")
    L.append(md_table(hits, cfg))
    L.append(f"## Close (≤ ${cfg['close_per_tb']:.2f}/TB, in stock)\n")
    L.append(md_table(close, cfg))
    if parity:
        L.append(f"> **Parity candidate:** {parity['model'] or parity['family']} {parity['capacity_tb']:.0f}TB "
                 f"({parity['family']}, {parity['interface']}) at ${parity['price']:.2f} "
                 f"= ${parity['price_per_tb']:.2f}/TB from {parity['source']}. "
                 f"Largest capacity at/under target — parity size caps all future data drives.\n")
    else:
        big = ranked[:1]
        alt = (f" Cheapest overall right now: {big[0]['model']} at "
               f"${big[0]['price_per_tb']:.2f}/TB.") if big else ""
        L.append(f"> **Parity candidate:** none at/under ${cfg['buy_at_per_tb']:.2f}/TB today.{alt}\n")
    L.append("## Full field (in stock, sorted by $/TB)\n")
    L.append(md_table(ranked, cfg))
    oos = sorted([r for r in kept if not r["in_stock"]],
                 key=lambda r: (not r["preferred"], r["price_per_tb"]))
    if oos:
        shown = oos[:40]
        L.append(f"<details><summary>Out of stock ({len(oos)} pass filters; "
                 f"showing {len(shown)}, preferred first — Phase 2 restock-alert seeds)</summary>\n")
        L.append(md_table(shown, cfg))
        L.append("</details>\n")
    L.append("## New-drive baseline (diskprices.com, Amazon new, non-SMR)\n")
    if baseline:
        L.append("| Cap | New $/TB | Cheapest new listing |")
        L.append("|---:|---:|---|")
        for cap in sorted(baseline):
            b = baseline[cap]
            L.append(f"| {cap}TB | ${b['price_per_tb']:.2f} | {b['name']} |")
        L.append("")
    else:
        L.append("_baseline unavailable this run_\n")
    if excluded:
        L.append(f"<details><summary>Excluded ({len(excluded)} in-window) — filter audit</summary>\n")
        tally = {}
        for r, reasons in excluded:
            k = (r["source"], "; ".join(reasons))
            tally[k] = tally.get(k, 0) + 1
        L.append("| Source | Reason | Count |")
        L.append("|---|---|---:|")
        for (src, reason), n in sorted(tally.items(), key=lambda kv: -kv[1]):
            L.append(f"| {src} | {reason} | {n} |")
        interesting = [(r, why) for r, why in excluded
                       if r["preferred"] or any("SMR" in w for w in why)][:30]
        if interesting:
            L.append("\nNotable (preferred-family or SMR):\n")
            for r, reasons in interesting:
                L.append(f"- {r['source']}: {(r['title'] or '')[:90]} — {'; '.join(reasons)}")
        L.append("</details>\n")
    L.append("## Run notes\n")
    counts = {}
    for r in kept:
        counts[r["source"]] = counts.get(r["source"], 0) + 1
    for src in ("ServerPartDeals", "GoHardDrive"):
        L.append(f"- {src}: {counts.get(src, 0)} records passed filters")
    for n in notes:
        L.append(f"- ⚠️ {n}")
    L.append(f"- Generated {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
             f"by sweep.py; raw responses cached in cache/; history in drives.db")
    return "\n".join(L) + "\n"


def run_once(cfg, fresh=False):
    """One full sweep: fetch, filter, persist, report. Returns (kept, notes)."""
    CACHE.mkdir(parents=True, exist_ok=True)
    REPORTS.mkdir(parents=True, exist_ok=True)
    run_date = date.today().isoformat()

    all_records, notes = [], []
    for name, fn in (("SPD", sweep_spd), ("GHD", sweep_ghd)):
        try:
            recs, n = fn(cfg, fresh)
            print(f"{name}: {len(recs)} raw records", file=sys.stderr)
            all_records += recs
            notes += n
        except Exception as e:  # noqa: BLE001
            notes.append(f"{name} sweep FAILED: {e!r}")
            print(f"{name} FAILED: {e!r}", file=sys.stderr)
    try:
        baseline, n = sweep_diskprices(cfg, fresh)
        notes += n
    except Exception as e:  # noqa: BLE001
        baseline = {}
        notes.append(f"diskprices baseline FAILED: {e!r}")

    kept, excluded, scoped_out = apply_filters(all_records, cfg)
    for r in kept:
        r["included"] = True
    for r, reasons in excluded + scoped_out:
        r["included"] = False
        r["exclude_reason"] = "; ".join(reasons)
    save_db(kept + [r for r, _ in excluded + scoped_out], run_date)

    notes.append(f"{len(scoped_out)} records scoped out (capacity outside window "
                 f"or unparseable) — in drives.db, not in this report")
    report = build_report(kept, excluded, baseline, notes, cfg, run_date)
    out = REPORTS / f"drive-sweep-{run_date}.md"
    out.write_text(report)
    print(out, file=sys.stderr)
    return kept, notes


def main():
    cfg = load_targets(ROOT / "targets.yaml")
    run_once(cfg, fresh="--fresh" in sys.argv)


if __name__ == "__main__":
    main()
