#!/usr/bin/env python3
"""Handle owner-opened GitHub issues for checklist-sync and bid-request."""
import json
import os
import re
import sys
import urllib.error
import urllib.request

VALID_CATEGORIES = {
    "doors_windows_insulation",
    "plumbing_bath",
    "electrical_solar",
    "hvac_appliances",
    "flooring_cabinets",
    "tools_jobsite",
}


def extract_json(body: str) -> dict:
    s = (body or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S | re.I)
    if m:
        s = m.group(1)
    return json.loads(s)


def gh_api(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "localauctions-deals-bot/1.0",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def comment_and_close(repo: str, issue_num: str, token: str, comment: str) -> None:
    gh_api("POST", f"/repos/{repo}/issues/{issue_num}/comments", token, {"body": comment})
    gh_api("PATCH", f"/repos/{repo}/issues/{issue_num}", token, {"state": "closed"})


def handle_checklist_sync(payload: dict) -> str:
    with open("checklist.json", "r", encoding="utf-8") as fh:
        cl = json.load(fh)
    items = cl.get("items", [])
    by_id = {str(it["id"]): it for it in items}

    statuses = payload.get("statuses") or {}
    if not isinstance(statuses, dict):
        raise ValueError("statuses must be an object")
    updated = 0
    for item_id, st in statuses.items():
        if st not in ("needed", "bought"):
            raise ValueError(f"Invalid status for {item_id}: {st}")
        if str(item_id) in by_id and by_id[str(item_id)]["status"] != st:
            by_id[str(item_id)]["status"] = st
            updated += 1

    custom_items = payload.get("custom_items") or []
    if not isinstance(custom_items, list):
        raise ValueError("custom_items must be an array")
    added = 0
    for ci in custom_items:
        if not isinstance(ci, dict):
            continue
        cid = re.sub(r"[^a-z0-9_-]+", "-", str(ci.get("id", "")).lower()).strip("-")
        cat = str(ci.get("category", ""))
        label = str(ci.get("label", "")).strip()[:80]
        kws = [str(k).strip().lower() for k in (ci.get("keywords") or []) if str(k).strip()][:12]
        st = ci.get("status", "needed")
        if not cid or cat not in VALID_CATEGORIES or not label or not kws or st not in ("needed", "bought"):
            raise ValueError(f"Invalid custom item: {ci}")
        if cid in by_id:
            by_id[cid].update({"category": cat, "label": label, "keywords": kws, "status": st})
        else:
            new_item = {"id": cid, "category": cat, "label": label, "keywords": kws, "status": st}
            items.append(new_item)
            by_id[cid] = new_item
            added += 1

    cl["items"] = items
    with open("checklist.json", "w", encoding="utf-8") as fh:
        json.dump(cl, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    # Immediately filter any newly bought items out of existing deals.json too
    removed_deals = 0
    if os.path.exists("deals.json"):
        with open("deals.json", "r", encoding="utf-8") as fh:
            dj = json.load(fh)
        bought_kws = [
            kw.lower()
            for it in items
            if it.get("status") == "bought"
            for kw in it.get("keywords", [])
            if kw
        ]
        orig = dj.get("deals", [])
        kept = []
        for d in orig:
            tl = str(d.get("title", "")).lower()
            if any(kw in tl for kw in bought_kws):
                removed_deals += 1
            else:
                kept.append(d)
        if removed_deals:
            dj["deals"] = kept
            dj["shown_count"] = len(kept)
            with open("deals.json", "w", encoding="utf-8") as fh:
                json.dump(dj, fh, ensure_ascii=False, separators=(",", ":"))

    bought_total = sum(1 for it in items if it.get("status") == "bought")
    return (
        f"Checklist synced: {updated} status change(s), {added} custom item(s) added "
        f"({bought_total}/{len(items)} bought; {removed_deals} matching lot(s) removed from deals.json)."
    )


def handle_bid_request(payload: dict) -> str:
    required = ("lot_id", "auction_id", "lot_url", "title", "max_bid", "all_in_at_max", "closes_at")
    missing = [k for k in required if k not in payload or payload[k] in (None, "")]
    if missing:
        raise ValueError(f"Missing bid_request fields: {', '.join(missing)}")
    max_bid = float(payload["max_bid"])
    if max_bid <= 0:
        raise ValueError("max_bid must be > 0")

    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not webhook_url or not webhook_secret:
        raise RuntimeError("WEBHOOK_URL or WEBHOOK_SECRET is not configured")

    out = {
        "type": "bid_request",
        "lot_id": str(payload["lot_id"]),
        "auction_id": str(payload["auction_id"]),
        "lot_url": str(payload["lot_url"]),
        "title": str(payload["title"]),
        "max_bid": round(max_bid, 2),
        "all_in_at_max": round(float(payload["all_in_at_max"]), 2),
        "closes_at": str(payload["closes_at"]),
    }
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(out, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {webhook_secret}",
            "Content-Type": "application/json",
            "User-Agent": "localauctions-deals-bot/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        if resp.getcode() >= 300:
            raise RuntimeError(f"Webhook returned HTTP {resp.getcode()}")

    return "Sent to Clanker — confirm in Grok Bot chat"


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    issue_num = os.environ["ISSUE_NUMBER"]
    issue_title = (os.environ.get("ISSUE_TITLE") or "").strip()
    issue_body = os.environ.get("ISSUE_BODY") or ""
    gh_token = os.environ["GITHUB_TOKEN"]

    try:
        payload = extract_json(issue_body)
        if not isinstance(payload, dict):
            raise ValueError("Issue body JSON must be an object")
        req_type = str(payload.get("type", "")).strip()

        if issue_title.lower().startswith("checklist-sync") or req_type == "checklist_sync":
            msg = handle_checklist_sync(payload)
            comment_and_close(repo, issue_num, gh_token, msg)
            print(msg)
            return 0
        elif issue_title.lower().startswith("bid-request") or req_type == "bid_request":
            msg = handle_bid_request(payload)
            comment_and_close(repo, issue_num, gh_token, msg)
            print(msg)
            return 0
        else:
            print(f"Ignoring unrelated issue #{issue_num}: {issue_title}")
            return 0
    except Exception as exc:
        err_msg = f"Could not process issue: {exc}"
        comment_and_close(repo, issue_num, gh_token, err_msg)
        print(err_msg, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
