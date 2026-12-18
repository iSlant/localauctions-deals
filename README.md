# LocalAuctions Tiny-Home Deals

Static, mobile-first web page displaying qualifying Arizona [LocalAuctions.com](https://localauctions.com) deals for iSlant's tiny-home build, refreshed automatically via GitHub Actions with **zero AI/LLM calls**.

## Live Page
- **URL:** https://islant.github.io/localauctions-deals/
- **Refresh schedule:** Hourly from **6:00 AM to 10:00 PM MST** (`0 13-23,0-5 * * *` UTC) plus manual `workflow_dispatch`.

## How It Works
- `watch.py` (unmodified scanner) queries LocalAuctions public JSON endpoints and enforces qualification rules:
  - **West Valley** (≤15 mi from Surprise): `all_in < 50%` of retail, retail ≥ $75
  - **Far Phoenix huge deals** (15–50 mi): `all_in ≤ 35%` of retail, retail ≥ $300
  - **Condition:** `2 Day Guarantee` or `On Site Guarantee`; rejects `AS-IS`, `Untested`, `Incomplete`, `Damaged`, `Used`, and mixed pallets
- `export.py` imports `watch.py`, filters out lots matching any `"bought"` item in `checklist.json`, tags lots with matched needed checklist IDs, and writes a compact `deals.json` (top 150 deals).
- `notify_new.py` diffs `deals.json` against `notified.json` and wakes Clanker via webhook only when unseen open lots appear (first run seeds baseline without posting).

## `checklist.json` Schema
`checklist.json` holds the tiny-home build checklist across the six categories (`doors_windows_insulation`, `plumbing_bath`, `electrical_solar`, `hvac_appliances`, `flooring_cabinets`, `tools_jobsite`):

```json
{
  "version": 1,
  "items": [
    {
      "id": "exterior-door",
      "category": "doors_windows_insulation",
      "label": "Exterior door",
      "keywords": ["front door", "entry door", "exterior door", "prehung door"],
      "status": "needed"
    }
  ]
}
```

- `status`: `"needed"` or `"bought"`.
- On the web page, marking an item bought immediately hides matching lots (persisted in `localStorage`). Tapping **Sync checklist** opens a prefilled GitHub issue (`checklist-sync`); `issue-actions.yml` verifies the issue author is the repo owner, updates `checklist.json`, commits, and closes the issue.

## Bid Requests
Tapping **Bid…** on a card opens a modal showing current bid, live all-in cost at your max bid, and a confirmation warning. Confirming opens a prefilled GitHub issue (`bid-request lot <id> max $<max>`). `issue-actions.yml` (owner-only) forwards the JSON payload to Clanker's webhook so you can confirm one last time in Grok Bot chat before any real bid is placed.
