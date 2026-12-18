#!/usr/bin/env python3
"""Diff deals.json against notified.json and wake Clanker webhook on newly seen lots.

First run (no notified.json): seeds notified.json with all current lots WITHOUT posting.
Subsequent runs: POSTs only unseen, open lots; skips POST when empty.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_PAGE_URL = "https://islant.github.io/localauctions-deals/"


def post_webhook(url: str, secret: str, payload: dict) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
            "User-Agent": "localauctions-deals-bot/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.getcode()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--deals", default="deals.json")
    ap.add_argument("--notified", default="notified.json")
    ap.add_argument("--page-url", default=os.environ.get("PAGE_URL", DEFAULT_PAGE_URL))
    args = ap.parse_args()

    with open(args.deals, "r", encoding="utf-8") as fh:
        deals_data = json.load(fh)

    now_ts = int(time.time())
    open_deals = [d for d in deals_data.get("deals", []) if not d.get("ends_unix") or d["ends_unix"] > now_ts]

    # First run baseline: seed notified.json without posting
    if not os.path.exists(args.notified):
        seen = {str(d["lot_id"]): now_ts for d in open_deals}
        with open(args.notified, "w", encoding="utf-8") as fh:
            json.dump({"seeded_at": now_ts, "seen": seen}, fh, indent=2, sort_keys=True)
        print(f"Baseline seeded {args.notified} with {len(seen)} lots (no webhook posted).")
        return 0

    with open(args.notified, "r", encoding="utf-8") as fh:
        notif_data = json.load(fh)
    seen: dict[str, int] = dict(notif_data.get("seen", {}))

    new_lots = [d for d in open_deals if str(d["lot_id"]) not in seen]

    if not new_lots:
        # Prune entries older than 30 days
        cutoff = now_ts - 30 * 86400
        seen = {k: v for k, v in seen.items() if isinstance(v, (int, float)) and v >= cutoff}
        with open(args.notified, "w", encoding="utf-8") as fh:
            json.dump({"updated_at": now_ts, "seen": seen}, fh, indent=2, sort_keys=True)
        print("No new lots; skipped webhook.")
        return 0

    compact_lots = [
        {
            "lot_id": d["lot_id"],
            "title": d["title"],
            "url": d["url"],
            "tier": d["tier"],
            "distance_mi": d["distance_mi"],
            "current_bid": d["current_bid"],
            "all_in": d["all_in"],
            "pct_of_retail": d["pct_of_retail"],
            "closes_at": d.get("ends_iso", ""),
            "pickup": d.get("pickup_window", ""),
            "thumb_url": d.get("thumb_url", ""),
        }
        for d in new_lots
    ]

    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if webhook_url and webhook_secret:
        payload = {
            "type": "new_lots",
            "lots": compact_lots,
            "page_url": args.page_url,
        }
        status = post_webhook(webhook_url, webhook_secret, payload)
        print(f"Posted {len(compact_lots)} new lots to webhook (HTTP {status}).")
    else:
        print(f"Found {len(compact_lots)} new lots, but WEBHOOK_URL/WEBHOOK_SECRET not set; skipping POST.")

    for d in new_lots:
        seen[str(d["lot_id"])] = now_ts
    cutoff = now_ts - 30 * 86400
    seen = {k: v for k, v in seen.items() if isinstance(v, (int, float)) and v >= cutoff}
    with open(args.notified, "w", encoding="utf-8") as fh:
        json.dump({"updated_at": now_ts, "seen": seen}, fh, indent=2, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
