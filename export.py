#!/usr/bin/env python3
"""Export qualifying LocalAuctions tiny-home deals to a compact deals.json.

Imports watch.py unmodified so qualification rules stay identical to chat alerts.
Reads checklist.json to filter out items marked "bought" and tag lots with matched
needed checklist item IDs. Stdlib Python 3 only — zero AI/LLM calls.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import watch  # noqa: E402

MST = dt.timezone(dt.timedelta(hours=-7), name="MST")

RETAIL_PREFIX_RE = re.compile(
    r"^\(?\s*(?:retail\s*(?:price)?\s*[:\-]?\s*)?\$?\s*[\d,]+(?:\.\d{1,2})?\s*\)?\s*(?:[-–—:|,]\s*|\s+)(?=[A-Za-z])",
    re.I,
)
COND_PREFIX_RE = re.compile(
    r"^(?:factory\s*sealed|new\s*open\s*box|open\s*box|brand\s*new|new)\s*[-–—:|]?\s*",
    re.I,
)
STOCK_NOTE_RE = re.compile(
    r"\(?\s*stock\s*photos?[^)]*\)?\s*$",
    re.I,
)
SEE_PHOTOS_RE = re.compile(
    r"\s*[-–—|]?\s*(?:stock\s*photos?\s*for\s*reference\s*only|see\s*additional\s*photos?\s*for\s*details|see\s*photos?\s*for\s*details|check\s*photos?).*$",
    re.I,
)


def clean_title(raw: str) -> str:
    s = watch.clean(raw)
    for _ in range(2):
        s2 = RETAIL_PREFIX_RE.sub("", s).strip()
        if s2 and len(s2) >= 12:
            s = s2
        s3 = COND_PREFIX_RE.sub("", s).strip()
        if s3 and len(s3) >= 12:
            s = s3
    s = SEE_PHOTOS_RE.sub("", s).strip()
    s = STOCK_NOTE_RE.sub("", s).strip()
    s = re.sub(r"\s*[-–—|,/]+\s*$", "", s).strip()
    if len(s) > 130:
        s = s[:127].rstrip() + "..."
    return s or watch.clean(raw)[:130]


def norm_img_url(u: str) -> str:
    if not u:
        return ""
    u = str(u).strip()
    if u.startswith("//"):
        return "https:" + u
    return u


def pick_images(images) -> tuple[str, str]:
    if not images:
        return "", ""
    im = images[0] if isinstance(images, list) else {}
    thumb = norm_img_url(im.get("thumb_url") or im.get("image_url") or "")
    full = norm_img_url(im.get("image_url") or im.get("thumb_url") or "")
    return thumb, full


def to_mst_iso(ts: float | int | None) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(ts, tz=MST).isoformat(timespec="seconds")


def load_checklist(path: str) -> list[dict]:
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data.get("items", []) if isinstance(data, dict) else []


def match_checklist(title: str, items: list[dict]) -> tuple[bool, list[str]]:
    """Return (is_bought, matched_needed_ids)."""
    tl = title.lower()
    needed_ids = []
    for item in items:
        kws = [str(k).strip().lower() for k in item.get("keywords", []) if str(k).strip()]
        if not kws:
            continue
        if any(kw in tl for kw in kws):
            if item.get("status") == "bought":
                return True, []
            needed_ids.append(str(item["id"]))
    return False, needed_ids


def main() -> int:
    ap = argparse.ArgumentParser(description="Export LocalAuctions deals to deals.json")
    ap.add_argument("--output", default=os.path.join(SCRIPT_DIR, "deals.json"))
    ap.add_argument("--checklist", default=os.path.join(SCRIPT_DIR, "checklist.json"))
    ap.add_argument("--limit", type=int, default=150)
    ap.add_argument("--use-cache", default=None, help="Optional path to an existing watch.py cache.json")
    ap.add_argument("--refresh", action="store_true", help="Force live scan (default when no --use-cache)")
    args = ap.parse_args()

    t0 = time.time()
    if args.use_cache and os.path.exists(args.use_cache) and not args.refresh:
        with open(args.use_cache, "r", encoding="utf-8") as fh:
            scan = json.load(fh)
        scan["from_cache"] = True
    else:
        scan = watch.load_scan(refresh=True)
        if os.path.exists(watch.CACHE_PATH):
            try:
                os.remove(watch.CACHE_PATH)
            except OSError:
                pass

    now_ts = time.time()
    if not scan.get("auctions"):
        print("ERROR: scan returned 0 auctions (likely blocked from runner IP); refusing to overwrite deals.json", file=sys.stderr)
        return 2

    passed, _near, stats, _rejects, _auctions_info = watch.evaluate(scan, now_ts)
    checklist_items = load_checklist(args.checklist)

    img_index = {}
    for _aid, blob in scan.get("auctions", {}).items():
        for it in blob.get("items", []):
            img_index[str(it.get("id"))] = it.get("images") or []

    deals = []
    dropped_bought = 0
    for rec in passed:
        is_bought, matched_ids = match_checklist(rec["title"], checklist_items)
        if is_bought:
            dropped_bought += 1
            continue
        if len(deals) >= args.limit:
            continue
        thumb_url, image_url = pick_images(img_index.get(rec["lot_id"]))
        deals.append({
            "lot_id": rec["lot_id"],
            "auction_id": str(rec["auction_id"]),
            "title": clean_title(rec["title"]),
            "url": rec["url"],
            "thumb_url": thumb_url,
            "image_url": image_url,
            "seller": rec["seller"],
            "city": rec["pickup_city"],
            "distance_mi": rec["distance_mi"],
            "tier": rec["tier"],
            "categories": rec["categories"],
            "checklist_ids": matched_ids,
            "retail": round(rec["retail"], 2),
            "current_bid": round(rec["current_bid"], 2),
            "starting_bid": round(rec["starting_bid"], 2),
            "bid_count": rec["bid_count"],
            "buyer_premium_pct": round(rec["buyer_premium_pct"], 2),
            "tax_pct": round(rec["tax_pct"], 2),
            "all_in": round(rec["all_in"], 2),
            "pct_of_retail": rec["pct_of_retail"],
            "ends_unix": rec["ends_unix"],
            "ends_iso": to_mst_iso(rec["ends_unix"]),
            "pickup_window": rec["pickup_times"],
            "condition_label": rec["condition_label"],
            "flags": rec["flags"],
            "guarantee": rec["guarantee"],
            "deal_score": rec["deal_score"],
        })

    payload = {
        "generated_at": to_mst_iso(now_ts),
        "generated_unix": int(now_ts),
        "az_auctions": len(scan.get("auctions", {})),
        "lots_scanned": stats.get("lots_seen", 0),
        "total_qualifying": len(passed) - dropped_bought,
        "dropped_bought": dropped_bought,
        "shown_count": len(deals),
        "deals": deals,
    }

    tmp_path = args.output + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp_path, args.output)

    wv = sum(1 for d in deals if d["tier"] == "west_valley")
    far = sum(1 for d in deals if d["tier"] == "farther_metro")
    print(
        f"Wrote {args.output}: {len(deals)} deals ({wv} West Valley, {far} Far Phoenix, "
        f"{dropped_bought} dropped as bought) from {len(passed)} qualifying / {payload['lots_scanned']} lots "
        f"in {time.time() - t0:.1f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
