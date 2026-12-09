> **MOVED TO TOWER — 2026-09-28 14:47 PDT (Hardware-chat, Sam's go 14:27).** The
> live monitor runs on Tower at `/mnt/disk1/drive-sweep/` (compose + `.env` there,
> code in `app/`, SQLite in `data/drives.db` on the Tank array disk, health at
> `http://192.168.68.68:8790/healthz`). This directory is the SOURCE copy: edit
> here, `scp sweep.py monitor.py root@192.168.68.68:/mnt/disk1/drive-sweep/app/`,
> then `docker compose restart` there. `data.pre-move-20260928/` is the 6.8 GB
> rollback copy of the database as it left the mini — delete after 2026-10-05.
> Nightly `~/bin/drive-sweep-rollup-pull` copies Tower's `daily_floors.csv` into
> Claude Drive (`Projects/drive-sweep/`) so the floor history stays under Backblaze.

# drive-sweep — recert enterprise drive price sweep (Phase 1)

Per handoff spec 2026-07-02 (parent: unraid-server-build-plan.md, Phase 2 drive acquisition).

## Run

    python3 sweep.py            # same-day cache reused
    python3 sweep.py --fresh    # force live fetches

Outputs `reports/drive-sweep-YYYY-MM-DD.md` and appends to `drives.db`
(SQLite WAL, table `observations` — Phase 2 price-history seed).
No third-party deps; `targets.yaml` is parsed by a built-in minimal loader
(no PyYAML on this box) — keep its current flat format.

## Open items from spec — resolved

1. **SPD platform `[VERIFY]` → AGREE, better than hoped.** Shopify confirmed.
   robots.txt explicitly welcomes crawlers/agents. But the
   `/collections/manufacturer-recertified-*/products.json` endpoints are
   curated 10-SKU subsets — the sweep paginates the full
   `/products.json` catalog (~4,300 HDD SKUs) and filters by structured tags
   (`condition:`, `capacity:`, `interface:`, `warranty:` all present).
2. **GHD platform `[VERIFY]` → Volusion**, not Shopify/BigCommerce; no JSON
   API. Sweep = sitemap.xml → filter product URLs (14–22TB, non-external) →
   fetch ~40 pages → parse `itemprop='price'` / `itemprop='availability'`
   microdata. Cloudflare-fronted but does not block polite curl-level fetches.
3. **GHD warranty structured? `[CAN'T TELL]` → resolved: prose but reliable.**
   Warranty is in the `<title>` ("… - 5 Year Warranty") on every product page
   sampled; parsed with a regex. `warranty_months` is trustworthy for GHD.
4. **eBay fallback → not needed.** Both primary sources parse politely.

## Adversarial findings vs spec

- **DISAGREE — SMR risk framing.** No drive-managed SMR exists ≥14TB 3.5″;
  only host-managed SKUs (Exos X20z/X26Z, Ultrastar HC620/Hs14), which always
  self-identify in the title. So unknown-family drives in-window are included
  as `CMR-inferred` with a ⚠ flag instead of being dropped (spec's letter said
  exclude; dropping them would have hidden the cheapest hits). Real SMR is
  still excluded — regex catches SMR/HSMR/HM-SMR/Host-Managed (plain `\bSMR\b`
  missed "HSMR"; found and fixed during verify).
- **DISAGREE (mild) — condition taxonomy.** GHD sells almost nothing labeled
  "manufacturer recertified". Their inventory is house-program refurb:
  `-cr` = "Certified Refurbished" and `-crb`/plain = "Refurbished", both with
  3–5 yr GHD warranty. Spec intent (GHD is a source, warranty-backed recerts
  OK, bare used/pulls excluded) is honored by keeping both, labeled honestly.
  SPD "Seller Refurbished" (1-yr warranty typical) stays excluded.
- **CAN'T TELL — MDD provenance.** MDD/MaxDigitalData is GHD's white label
  (relabeled enterprise drives, 5-yr warranty, OEM unknown). They dominate the
  Hits table on $/TB. The 2X14/2X18 "MACH.2" units are relabeled Seagate Exos
  dual-actuator drives — flagged `⚠dual-actuator` (on SAS they present as two
  LUNs; awkward for Unraid parity — treat as avoid unless researched).
- **AGREE — diskprices as baseline only.** Parses clean (one page, all rows,
  client-side filtering via data attributes; no robots.txt exists).

## Files

- `sweep.py` — fetch → parse → normalize → filter → report + DB
- `targets.yaml` — buy-at targets and filters (config-driven)
- `cache/` — raw responses, same-day reuse (dev re-runs don't re-hit sites)
- `reports/` — dated markdown reports
- `drives.db` — `observations` table, one row per SKU per run

## Phase 2 — monitor (built 2026-07-02; alert channel: email)

`monitor.py` in a container: sweep every 6h (±30min jitter), evaluate
alert conditions (≤ buy-at $/TB; ≥8% drop vs SKU 7-day low; preferred model
back in stock), de-dupe per SKU+price per 72h, deliver via Apprise.
`/healthz` (503 if last good poll > 2 poll intervals old) and `/latest.json`
(Homepage-widget-ready) on :8790. Data (db/cache/reports) lives in `data/`,
mounted as the container's `/data`.

Verified so far: image builds; container polls and serves 200 `/healthz`;
synthetic hit (`buy_at_per_tb: 999`) fired 41 alerts in dry-run and was
reverted. Dry-run mode (empty `APPRISE_URL`) intentionally skips dedupe
bookkeeping so the first real email isn't suppressed.

### Deployed 2026-07-02 (all VERIFY items passed except the 48h soak)

Live in the torrent-stack compose as `drive-sweep` (autoheal-labeled,
`restart: unless-stopped`); credential is `DRIVE_SWEEP_APPRISE_URL` in
`~/torrent-stack/.env` (Gmail app password "Sweep App").

- Real E2E: first poll emailed "drive-sweep: 6 target hit(s)" — confirmed
  received in Gmail inbox.
- Synthetic hit: `buy_at_per_tb: 999` → 41 alert-worthy, 35 fresh (the 6
  already-alerted SKUs deduped), email sent, config reverted.
- Restart: post-restart poll → same 6 alert-worthy, 0 fresh, no duplicate
  email; jittered 6h scheduling resumed.

### Remaining (Sam)

- Uptime Kuma (:3001 UI): add HTTP monitor for `http://localhost:8790/healthz`
  (or `http://drive-sweep:8790/healthz` from inside the docker network).
- 48h soak: glance at `docker logs drive-sweep` for ERROR lines — parse
  failures log loudly, never zero-fill.
- Rotate the Gmail app password if it was ever pasted anywhere public.
