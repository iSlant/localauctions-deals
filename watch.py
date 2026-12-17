#!/usr/bin/env python3
"""LocalAuctions.com tiny-home deal watcher (read-only; never logs in or bids).

Modes:
  --mode digest  [--top N] [--download-photos M]
  --mode closing [--window-hours H] [--top N] [--download-photos M] [--mark-alerted]

Data sources (no auth needed):
  * Bubble Data API  https://localauctions.com/api/1.1/obj/current-auction-data-card
      -> which auctions are currently listed (and their state)
  * Bidding site     https://online.localauctions.com/api/auctions/{id}
      -> seller, pickup address, buyer's premium, tax, preview/pickup text
  * Bidding site     POST https://online.localauctions.com/api/getitems
      -> lots (60/page, page goes in filters[page]) incl. images, current bid,
         bid count, end time, extra_info (guarantee label)
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(BASE_DIR, "cache.json")
ALERTED_PATH = os.path.join(BASE_DIR, "alerted.json")
INSPECT_DIR = os.path.join(BASE_DIR, "inspect")
CACHE_TTL_SEC = 20 * 60
WORKERS = 8
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
BUBBLE = "https://localauctions.com"
BID = "https://online.localauctions.com"

SURPRISE = (33.6292, -112.3679)
WEST_VALLEY_MAX_MI = 15.0
METRO_MAX_MI = 50.0
WV_MAX_PCT = 0.50      # strictly less than
WV_MIN_RETAIL = 75.0
FAR_MAX_PCT = 0.35     # less than or equal
FAR_MIN_RETAIL = 300.0
DEFAULT_START_BID = 5.0

PREFERRED_SELLERS = ("save-n-go", "fara", "casa de bargains", "local liquidators")

# ---------------------------------------------------------------- http helpers

def _request(url, data=None, timeout=40, retries=2):
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["X-Requested-With"] = "XMLHttpRequest"
        data = urllib.parse.urlencode(data).encode()
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError("HTTP %s for %s" % (e.code, url))
        except Exception as e:  # noqa
            last = e
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError("request failed %s: %s" % (url, last))


def get_json(url):
    return json.loads(_request(url).decode("utf-8", "replace"))


def post_json(url, data):
    return json.loads(_request(url, data=data).decode("utf-8", "replace"))


def clean(s):
    s = html.unescape(str(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()

# ---------------------------------------------------------------- fetching

def fetch_current_cards():
    rows, cursor = [], 0
    while True:
        d = get_json("%s/api/1.1/obj/current-auction-data-card?limit=100&cursor=%d" % (BUBBLE, cursor))["response"]
        rows += d["results"]
        if d.get("remaining", 0) <= 0 or not d["results"]:
            break
        cursor += len(d["results"])
    return rows


def fetch_bubble_auction_data_for(ids):
    """Bubble auction-data rows (lat/lng) for the given auction ids, via 'in' constraint."""
    out = {}
    ids = [str(i) for i in ids]
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        cons = json.dumps([{"key": "auction_id_number", "constraint_type": "in", "value": chunk}])
        url = "%s/api/1.1/obj/auction-data?limit=100&constraints=%s" % (BUBBLE, urllib.parse.quote(cons))
        try:
            for r in get_json(url)["response"]["results"]:
                out[str(r.get("Auction ID"))] = r
        except Exception as e:
            print("[warn] bubble auction-data lookup failed: %s" % e, file=sys.stderr)
    return out


def norm_aid(aid):
    if isinstance(aid, float) and aid.is_integer():
        return str(int(aid))
    return str(aid)


def fetch_items_page(aid, page):
    d = post_json("%s/api/getitems" % BID, {"auction_id": aid, "lotnum": 0, "filters[page]": page})
    return d.get("items") or [], int(d.get("total_pages") or 1)


def fetch_auction(aid):
    """Auction detail + all lot pages (fetched sequentially per auction; auctions run in parallel)."""
    try:
        a = get_json("%s/api/auctions/%s" % (BID, aid)).get("data") or {}
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return {"auction": {}, "items": [], "gone": True}  # closed/removed auction
        raise
    try:
        items, total_pages = fetch_items_page(aid, 1)
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return {"auction": a, "items": []}  # closed/empty auction
        raise
    for p in range(2, total_pages + 1):
        try:
            items += fetch_items_page(aid, p)[0]
        except RuntimeError as e:
            if "HTTP 404" in str(e):
                break
            raise
    seen, uniq = set(), []
    for it in items:
        k = str(it.get("id"))
        if k not in seen:
            seen.add(k)
            uniq.append(it)
    return {"auction": a, "items": uniq}


def load_scan(refresh=False, ttl=CACHE_TTL_SEC):
    now = time.time()
    if not refresh and os.path.exists(CACHE_PATH):
        try:
            c = json.load(open(CACHE_PATH))
            if now - c.get("fetched_at", 0) < ttl:
                c["from_cache"] = True
                return c
        except Exception:
            pass
    t0 = time.time()
    cards = fetch_current_cards()
    nowdt = dt.datetime.now(dt.timezone.utc)
    az_ids, seen = [], set()
    for c in cards:
        aid = c.get("Auction ID")
        if aid is None:
            continue
        state = (c.get("State") or "").upper()
        end = c.get("End-Date-Function")
        try:
            if float(aid) >= 999999000:
                continue  # brand/marketing placeholder cards, not auctions
        except Exception:
            continue
        if not end:
            continue
        try:
            endt = dt.datetime.fromisoformat(end.replace("Z", "+00:00")) if end else None
        except Exception:
            endt = None
        # keep auctions whose listed end is within the last 12h (lots close staggered,
        # so later lots can still be open) or in the future; lot end times decide later.
        if endt and endt < nowdt - dt.timedelta(hours=12):
            continue
        if state != "AZ":
            continue
        aid = norm_aid(aid)
        if aid in seen or not aid.isdigit():
            continue
        seen.add(aid)
        az_ids.append((aid, state))
    bubble = fetch_bubble_auction_data_for([a for a, _ in az_ids])
    auctions, errors = {}, {}
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fetch_auction, aid): (aid, st) for aid, st in az_ids}
        for f in cf.as_completed(futs):
            aid, st = futs[f]
            try:
                blob = f.result()
            except Exception as e:
                errors[aid] = str(e)
                continue
            a = blob["auction"]
            st2 = (a.get("state_abbreviation") or st or "").upper()
            if st2 != "AZ":
                continue
            auctions[aid] = blob
    data = {
        "fetched_at": now,
        "fetched_at_local": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "fetch_seconds": round(time.time() - t0, 1),
        "auctions": auctions,
        "bubble": {k: {"Full-Address": v.get("Full-Address"), "Address": v.get("Address")} for k, v in bubble.items()},
        "errors": errors,
        "from_cache": False,
    }
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, CACHE_PATH)
    n_lots = sum(len(v["items"]) for v in auctions.values())
    print("[scan] fetched %d AZ auctions / %d lots in %ss%s" % (
        len(auctions), n_lots, data["fetch_seconds"], (" (errors: %s)" % errors) if errors else ""), file=sys.stderr)
    return data

# ---------------------------------------------------------------- geocoding

ADDR_WORDS = {
    "west": "w", "east": "e", "north": "n", "south": "s",
    "street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "lane": "ln",
    "boulevard": "blvd", "suite": "", "ste": "", "unit": "", "building": "", "bldg": "",
}


def addr_key(street):
    s = clean(street).lower()
    s = s.split(",")[0] if s else s
    s = re.sub(r"[.#,]", " ", s)
    toks = [ADDR_WORDS.get(t, t) for t in s.split()]
    toks = [t for t in toks if t]
    return " ".join(toks[:3])


# Known AZ pickup locations keyed by normalized "number dir street".
# Bubble lat/lng is only a fallback, and only when the Bubble address matches the
# bidding-site pickup address (Bubble listed 2406 S 24th for auction 30877 while the
# real pickup is 4006 S 23rd St).
KNOWN_ADDRS = {
    "4006 s 23rd": (33.4108, -112.0318),
    "2406 s 24th": (33.4258196, -112.0312954),
    "2915 e washington": (33.4475746, -112.0187225),
    "6632 w myrtle": (33.5425605, -112.2017352),
    "5609 w glendale": (33.5384196, -112.1804785),
    "5237 w montebello": (33.519548, -112.1719666),
    "6065 w maui": (33.6210553, -112.1900642),
    "7577 w mountain": (33.5737997, -112.22294),
    "11357 e apache": (33.4146474, -111.5853252),
    "580 n 54th": (33.3115874, -111.9692974),
    "760 w main": (33.4153013, -111.8477509),
    "3458 e southern": (33.3946078, -111.7562945),
    "1350 s longmore": (33.3892722, -111.8656012),
    "2665 e broadway": (33.4065913, -111.7735801),
    "1457 w southern": (33.3925298, -111.8623998),
    "3131 n 35th": (33.4850342, -112.1336136),
    "2732 w mcdowell": (33.4671991, -112.1184157),
    "2225 w peoria": (33.5811417, -112.1072675),
    "1000 w vista": (33.6964659, -112.0870722),
    "4225 w indian": (33.4936447, -112.1502869),
    "4846 s 40th": (33.4014472, -111.9960632),
    "1015 n 21st": (33.4587899, -112.1040042),
    "221 n 48th": (33.4500554, -112.162039),
    "4202 e elwood": (33.4158841, -111.9906417),
    "3102 w thomas": (33.4809013, -112.1263481),
    "3654 w osborn": (33.4880653, -112.138198),
    "2710 w bell": (33.6430093, -112.1181402),
    "111 maricopa fwy": (33.4272265, -112.072335),
}

CITY_CENTROIDS = {
    "phoenix": (33.4484, -112.0740), "glendale": (33.5387, -112.1860), "peoria": (33.5806, -112.2374),
    "mesa": (33.4152, -111.8315), "chandler": (33.3062, -111.8413), "apache junction": (33.4150, -111.5496),
    "tempe": (33.4255, -111.9400), "scottsdale": (33.4942, -111.9261), "surprise": SURPRISE,
    "goodyear": (33.4353, -112.3577), "avondale": (33.4356, -112.3496), "tolleson": (33.4500, -112.2593),
    "buckeye": (33.3703, -112.5838), "gilbert": (33.3528, -111.7890), "tucson": (32.2226, -110.9747),
    "prescott": (34.5400, -112.4685), "prescott valley": (34.6100, -112.3157), "flagstaff": (35.1983, -111.6513),
}


def haversine(a, b):
    R = 3958.8
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    return 2 * R * math.asin(math.sqrt(math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))


def geocode(auction, bubble_row):
    street = clean(auction.get("address"))
    city = clean(auction.get("city"))
    key = addr_key(street)
    if key in KNOWN_ADDRS:
        return KNOWN_ADDRS[key], "known_address_table"
    for k, v in KNOWN_ADDRS.items():
        if key.startswith(k + " ") or key == k:
            return v, "known_address_table"
    if bubble_row:
        baddr = bubble_row.get("Full-Address") or (bubble_row.get("Address") or {}).get("address") or ""
        b = bubble_row.get("Address") or {}
        if b.get("lat") and addr_key(baddr) == key:
            return (b["lat"], b["lng"]), "bubble_latlng_address_match"
    # learn new addresses from Bubble when they match, and remember them in the table file
    c = CITY_CENTROIDS.get(city.lower())
    if c:
        return c, "city_centroid_approx"
    return None, "unknown"

# ---------------------------------------------------------------- parsing

NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"


def to_float(s):
    try:
        return float(str(s).replace(",", "").replace("$", "").strip())
    except Exception:
        return None


def extract_retail(title, extra_info=""):
    t = clean(title)
    # multi-quantity lots: "Total Value $ 1,328.04" is the lot's retail
    m = re.search(r"(?i)total\s*value\s*\$?\s*" + NUM, t)
    if m:
        v = to_float(m.group(1))
        if v:
            return v, "total_value"
    patterns = [
        ("paren_dollar", r"\(\s*\$\s*" + NUM + r"\s*\)"),
        ("retail", r"(?i)\b(?:retail(?:s|\s*price|\s*value)?|msrp)(?:\s*for)?\s*:?\s*\$?\s*" + NUM),
        ("dollar_retail", r"\$\s*" + NUM + r"\s*(?i:retail)"),
        ("dollar", r"\$\s*" + NUM),
    ]
    for name, p in patterns:
        m = re.search(p, t)
        if m:
            v = to_float(m.group(1))
            if v and v > 0:
                tail = t[m.end():m.end() + 8].lower()
                if "/case" in tail or "each" in tail or "/ea" in tail or "/ case" in tail:
                    return None, "per_unit_price_only"
                return v, name
    e = clean(extra_info)
    m = re.search(r"(?i)guarantee\s*:\s*\$?\s*" + NUM, e)
    if m and to_float(m.group(1)):
        return to_float(m.group(1)), "extra_info"
    return None, "none"


GUARANTEE_OK = re.compile(r"(?i)\b(2\s*day\s*guarantee|on\s*site\s*guarantee)\b")

HARD_EXCLUDE = [
    ("AS-IS", r"\bas[\s\-]*is\b"),
    ("UNTESTED", r"\buntested\b"),
    ("INCOMPLETE", r"\bincomplete\b"),
    ("BROKEN", r"\bbroken\b"),
    ("CRACKED", r"\bcrack(?:ed|s)?\b"),
    ("SHATTERED", r"\bshatter(?:ed)?\b"),
    ("DEFECTIVE", r"\bdefective\b"),
    ("FOR PARTS", r"\bfor\s*parts\b"),
    ("PARTS ONLY", r"\bparts\s*only\b"),
    ("MISSING", r"\bmissing\b"),
    ("PARTIAL SET", r"\bpartial\s*set\b"),
    ("NON-WORKING", r"\bnon[\s\-]*working\b|\bnot\s+working\b"),
    ("DOES NOT WORK", r"\b(?:does\s*not|doesn'?t|won'?t|will\s*not)\s*work\b"),
    ("NO POWER", r"\bno\s*power\b"),
    ("USED", r"\bused\b"),
    ("PRE-OWNED", r"\bpre[\s\-]*owned\b"),
    ("SALVAGE", r"\bsalvage\b"),
    ("PRE-INSTALLED", r"\bpre[\s\-]*installed\b"),
    ("MIXED PALLET", r"\bmixed\s*pallet\b"),
    ("PALLET OF", r"\bpallet\s*of\b"),
    ("MYSTERY", r"\bmystery\b"),
    ("RESELLER LOT", r"\breseller\s*lot\b"),
    ("LOT OF ASSORTED", r"\blot\s*of\s*assorted\b"),
]
HARD_EXCLUDE += [
    ("DENT/SCRATCH/BENT note (defect note)", r"\b(?:dents?|dented|scratch(?:es|ed)?|bent|chips?|chipped)\b"),
    ("NOT TESTED", r"\bnot\s+tested\b"),
    ("FOR REPAIR", r"\b(?:for|needs?)\s+repairs?\b"),
]
HARD_EXCLUDE = [(n, re.compile(p, re.I)) for n, p in HARD_EXCLUDE]
DAMAGE_RE = re.compile(r"\bdamag(?:e|ed|es)\b", re.I)
BOX_DAMAGE_RE = re.compile(
    r"\b(?:damaged\s*box|box\s*damaged?|damaged?\s*(?:to\s*)?(?:the\s*)?box|box\s*(?:is\s*)?damaged)\b", re.I)

NEW_PATTERNS = [
    ("new_open_box", r"\bnew\s*open\s*box\b"),
    ("factory_sealed", r"\bfactory\s*sealed\b|\bsealed\b"),
    ("open_box", r"\bopen\s*box\b"),
    ("new_no_box", r"\bnew\s*no\s*box\b"),
    ("new", r"\bnew\b|\bnib\b"),
]
NEW_PATTERNS = [(n, re.compile(p, re.I)) for n, p in NEW_PATTERNS]
NEW_LABELS = {"factory_sealed", "new_open_box", "open_box", "new_no_box", "new"}


def condition_label(title):
    t = clean(title)
    for name, rx in NEW_PATTERNS:
        if rx.search(t):
            return name
    return "unmarked"


def condition_check(title, extra_info):
    """Return (ok, condition_label, flags, reasons). Checks title + extra_info (lot notes)."""
    t, e = clean(title), clean(extra_info)
    flags, reasons = [], []
    if not GUARANTEE_OK.search(e):
        reasons.append("guarantee_rejected:%s" % (e[:40] or "blank"))
    text = t + " || " + e
    for name, rx in HARD_EXCLUDE:
        if rx.search(text):
            reasons.append("keyword:" + name)
    label = condition_label(t)
    if DAMAGE_RE.search(text):
        stripped = BOX_DAMAGE_RE.sub(" ", text)
        if DAMAGE_RE.search(stripped):
            reasons.append("keyword:DAMAGED")
        elif label in NEW_LABELS:
            flags.append("box_damage_note")
        else:
            reasons.append("box_damage_but_item_not_marked_new")
    return (not reasons), label, flags, reasons

# ---------------------------------------------------------------- categories

def W(*words):
    return [re.compile(r"(?<![a-z0-9])" + w + r"(?![a-z0-9])", re.I) for w in words]


CATEGORIES = {
    "doors_windows_insulation": {
        "pos": W(r"pre[\s\-]*hung\s+(?:\S+\s+){0,5}doors?", r"exterior\s+(?:\S+\s+){0,4}doors?",
                 r"interior\s+(?:\S+\s+){0,4}doors?", r"barn\s+doors?",
                 r"sliding\s+(?:patio\s+|glass\s+)?doors?", r"entry\s+doors?",
                 r"front\s+(?:\S+\s+){0,4}doors?", r"patio\s+doors?", r"french\s+doors?",
                 r"vinyl\s+(?:\S+\s+){0,4}windows?", r"double[\s\-]*pane(?:\s+\S+){0,4}\s+windows?",
                 r"sliding\s+windows?", r"single[\s\-]*hung\s+(?:\S+\s+){0,3}windows?",
                 r"insulation", r"batts?", r"r[\s\-]*30", r"r[\s\-]*19", r"r[\s\-]*13", r"foam\s*board",
                 r"house\s*wrap", r"tyvek", r"sheathing", r"metal\s+roofing", r"standing\s+seam",
                 r"framing\s+(?:lumber|studs?)", r"joists?", r"skylights?"),
        "neg": W(r"picture\s+fram\w*", r"photo\s+fram\w*", r"window\s+(?:air\s+condition\w*|ac|fan|clean\w*|film|security|camera)",
                 r"air\s+condition\w*", r"door\s*bell", r"doorbell",
                 r"door\s*(?:mat|stop|stopper|handles?|knobs?|locks?|draft|sweep|closer)",
                 r"handleset", r"deadbolt", r"curtains?", r"doll\s*house", r"toys?",
                 r"pet\s+door", r"dog\s+door", r"cat\s+door", r"baby\s+gate",
                 r"screen\s+protector", r"car\s+window", r"insulation\s+tester", r"draft",
                 r"window\s+insulation\s+kit", r"cooler", r"evaporative", r"refrigerators?", r"fridge", r"freezer",
                 r"microwave", r"oven", r"cabinets?"),
    },
    "plumbing_bath": {
        "pos": W(r"vanit(?:y|ies)", r"toilets?", r"toto", r"kohler", r"moen",
                 r"delta\s+(?:\S+\s+){0,3}faucets?", r"faucets?", r"shower\s+doors?", r"shower\s+pans?",
                 r"shower\s+kits?", r"bath\s*tubs?", r"sinks?", r"tankless\s+(?:\S+\s+){0,3}water\s+heater",
                 r"water\s+heaters?", r"pex", r"pumps?", r"cisterns?", r"pressure\s+tanks?",
                 r"garbage\s+disposal", r"filtration"),
        "neg": W(r"make[\s\-]*up", r"vanity\s+(?:desk|mirror|table|stool)", r"lighted\s+mirror",
                 r"tea\s+kettle", r"kettle", r"bike\s+pump", r"air\s+pump", r"pump\s+sprayer",
                 r"breast\s+pump", r"pool\s+(?:pump|filter)", r"toys?", r"plunger", r"restraining\s+strap",
                 r"aquarium", r"fuel\s+pump", r"delta\s+children", r"pets?", r"dog", r"cats?",
                 r"toilet\s+(?:brush|paper|cleaner|training|plunger)", r"sink\s+(?:caddy|mat)",
                 r"water\s+heater\s+(?:strap|stand)", r"pump\s+up", r"inflat\w*", r"heat\s+pump\s+dryer",
                 r"sprinkler", r"soap\s+dish(?:es)?", r"towel\s+(?:bars?|rings?|racks?)",
                 r"dry\s+sink", r"vanity\s+(?:wall\s+)?mirror", r"bathroom\s+mirror", r"robe\s+hooks?"),
    },
    "electrical_solar": {
        "pos": W(r"breaker\s+panels?", r"load\s+centers?", r"csed", r"main\s+(?:breaker\s+)?panels?", r"square\s*d",
                 r"siemens", r"romex", r"nm[\s\-]*b", r"electrical\s+wire", r"recessed\s+(?:\S+\s+){0,2}lights?",
                 r"ceiling\s+fans?", r"gfci", r"outlets?", r"solar\s+panels?", r"inverters?", r"lifepo4",
                 r"battery\s+bank", r"charge\s+controller", r"transfer\s+switch", r"generators?"),
        "neg": W(r"jack\s*hammer", r"demolition", r"breaker\s+bar", r"concrete\s+breaker", r"pavement",
                 r"microwave", r"siemens\s+(?:dishwasher|washer|dryer|oven|range)", r"hydrogen",
                 r"water\s+bottle", r"toys?", r"kids?", r"ozone\s+generator", r"night\s+lights?", r"mounting\s+pad", r"generator\s+(?:pad|cover)",
                 r"car\s+(?:inverter|power)", r"vehicle", r"outlet\s+(?:covers?|shelf)", r"usb\s+outlets?\s+strip",
                 r"makeup", r"vanity", r"power\s+strip", r"refrigerator", r"washer", r"dryer"),
    },
    "hvac_appliances": {
        "pos": W(r"mini[\s\-]*split", r"heat\s+pump", r"ductless", r"air\s+condition\w*", r"refrigerators?",
                 r"fridge", r"ranges?", r"induction\s+cooktop", r"cooktops?", r"microwaves?", r"dishwashers?",
                 r"washers?", r"dryers?", r"range\s+hoods?", r"dehumidifiers?", r"exhaust\s+fans?"),
        "neg": W(r"pressure\s+washer", r"hair\s+dryers?", r"blow\s+dryer", r"range\s+finder", r"long\s+range",
                 r"shooting\s+range", r"free\s+range", r"toys?", r"kids?", r"play\s*(?:set|kitchen)",
                 r"washer\s+fluid", r"cars?", r"vehicle", r"stock\s+pot", r"reach[\s\-]*in",
                 r"commercial\s+(?:\S+\s+){0,3}(?:oven|range)", r"prep\s+table", r"display\s+case",
                 r"hose\s+only", r"remote\s+only", r"beverage", r"wine", r"mini\s+fridge\s+toy",
                 r"dryer\s+(?:vent\s+kit|balls?|sheets?)", r"ice\s+(?:ball\s+)?maker", r"washer\s+(?:hoses?|pans?)\s+only",
                 r"air\s+conditioner\s+(?:cover|filter)\s+only", r"grill"),
    },
    "flooring_cabinets": {
        "pos": W(r"vinyl\s+plank", r"lvp", r"laminate\s+(?:\S+\s+){0,2}flooring", r"hardwood\s+flooring", r"flooring",
                 r"tiles?", r"kitchen\s+(?:\S+\s+){0,2}cabinets?", r"pantry\s+(?:\S+\s+){0,2}cabinets?",
                 r"base\s+(?:\S+\s+){0,2}cabinet", r"wall\s+cabinet", r"countertops?", r"butcher\s+block",
                 r"quartz", r"grout", r"underlayment"),
        "neg": W(r"tile\s+(?:saw|cutter|spacers?|leveling|tracker)", r"air\s*tag", r"smart\s*tag",
                 r"peel\s+(?:and|&)\s+stick", r"toys?", r"kids?", r"puzzles?",
                 r"quartz\s+(?:watch|heater)", r"flooring\s+(?:tools?|cutter|nailer)",
                 r"cabinet\s+(?:knobs?|pulls?|handles?|locks?|lights?|organizers?|liners?)",
                 r"countertop\s+(?:microwave|oven|ice\s+maker|blender|dishwasher)",
                 r"tile\s+(?:stickers?|decals?|cleaner)", r"grout\s+(?:cleaner|brush)", r"rugs?", r"mats?", r"ice\s+(?:ball\s+)?maker", r"heaters?", r"microwave", r"tile\s+surround",
                 r"wall\s+surround",
                 r"storage\s+cabinet\s+toy"),
    },
    "tools_jobsite": {
        "pos": W(r"miter\s+saw", r"table\s+saw", r"circular\s+saw", r"track\s+saw", r"framing\s+nailer",
                 r"finish\s+nailer", r"brad\s+nailer", r"impact\s+drivers?", r"hammer\s+drills?", r"rotary\s+hammer",
                 r"laser\s+level", r"air\s+compressors?", r"scaffolding", r"ladders?", r"saw\s*horses?",
                 r"milwaukee", r"dewalt", r"makita", r"bosch", r"rigid", r"ridgid", r"metabo"),
        "neg": W(r"pants", r"shirts?", r"jackets?", r"hoodies?", r"sweatshirts?", r"boots?",
                 r"gloves?", r"socks", r"toys?", r"kids?", r"jump\s+starter", r"vacuum\s+attachments?",
                 r"bosch\s+(?:dishwasher|washer|oven|range|microwave)", r"rigid\s+(?:plastic|foam|conduit)",
                 r"batter(?:y|ies)\s+only", r"charger\s+only", r"tool\s+bag\s+only", r"work\s+pants",
                 r"heated\s+(?:jacket|hoodie)", r"sawzall\s+blades?\s+only", r"socks?", r"beanies?", r"caps?",
                 r"hats?", r"cooler", r"radio", r"speaker", r"light\s+only", r"vacuum\s+(?:hose|filter)", r"filter\s+kit",
                 r"hose\s+kit", r"storage\s+chest"),
    },
}


def categorize(title):
    t = clean(title)
    hits = []
    for cat, spec in CATEGORIES.items():
        if any(rx.search(t) for rx in spec["pos"]) and not any(rx.search(t) for rx in spec["neg"]):
            hits.append(cat)
    return hits

# ---------------------------------------------------------------- evaluation

def lot_end_unix(it):
    """Lot end_time epochs are the local (MST) wall clock encoded as if UTC, i.e. 7h early.
    Verified on 17,540 lots: end_time - time_offset equals display_end_time exactly."""
    for k in ("end_time", "ends"):
        try:
            v = int(float(it.get(k)))
            if v > 0:
                try:
                    off = int(float(it.get("time_offset")))
                except Exception:
                    off = -25200
                return v - off
        except Exception:
            pass
    return None


def fmt_local(ts):
    return dt.datetime.fromtimestamp(ts).astimezone().strftime("%a %m/%d %I:%M %p %Z") if ts else ""


def pickup_text(a):
    rm = clean(a.get("removal_info"))
    m = re.search(r"Pick\s*Up\s*Times:\s*(.*?)\s*(Winning bidders|Removal:|$)", rm, re.I)
    return (m.group(1) if m else rm)[:160]


def evaluate(scan, now_ts=None):
    now_ts = now_ts or time.time()
    stats = {"lots_seen": 0, "lots_open": 0, "category_hits": 0, "category_hits_no_retail": 0,
             "category_hits_condition_rejected": 0, "passed": 0}
    reject_reasons = {}
    passed, near_misses = [], []
    auctions_info = {}
    for aid, blob in scan["auctions"].items():
        a = blob["auction"]
        coords, geo_src = geocode(a, scan.get("bubble", {}).get(aid))
        dist = round(haversine(SURPRISE, coords), 1) if coords else None
        seller = clean(a.get("aff_company_name"))
        bp = to_float(a.get("buyer_premium")) or 0.0
        tax = to_float(a.get("tax_rate")) or 0.0
        auctions_info[aid] = {
            "auction_id": aid, "title": clean(a.get("title")), "seller": seller,
            "pickup_address": ", ".join(x for x in [clean(a.get("address")), clean(a.get("city")),
                                                    "AZ " + clean(a.get("zip"))] if x),
            "distance_mi": dist, "geo_source": geo_src, "buyer_premium_pct": bp, "tax_pct": tax,
            "pickup_times": pickup_text(a), "preview": clean(a.get("preview_info"))[:80],
            "lots": len(blob["items"]),
        }
        for it in blob["items"]:
            stats["lots_seen"] += 1
            end_ts = lot_end_unix(it)
            if it.get("closed") in (True, "1", 1) or (end_ts and end_ts <= now_ts):
                continue
            stats["lots_open"] += 1
            title = clean(it.get("title"))
            cats = categorize(title)
            if not cats:
                continue
            stats["category_hits"] += 1
            retail, retail_src = extract_retail(title, it.get("extra_info"))
            ok, cond_label, flags, reasons = condition_check(title, it.get("extra_info"))
            cur = to_float(it.get("current_bid")) or 0.0
            start = to_float(it.get("starting_bid")) or DEFAULT_START_BID
            basis = max(cur, start, DEFAULT_START_BID)
            lot_bp = to_float(it.get("buyer_premium"))
            lot_bp = bp if lot_bp is None else lot_bp
            all_in = basis * (1 + lot_bp / 100.0) * (1 + tax / 100.0)
            rec = {
                "lot_id": str(it.get("id")), "auction_id": aid, "lot_number": it.get("lot_number"),
                "title": title, "categories": cats, "seller": seller,
                "guarantee": clean(it.get("extra_info"))[:40], "condition_label": cond_label, "flags": flags,
                "retail": retail, "retail_source": retail_src,
                "current_bid": cur, "starting_bid": start, "bid_basis": basis,
                "bid_count": int(to_float(it.get("bid_count")) or 0),
                "buyer_premium_pct": lot_bp, "tax_pct": tax,
                "all_in": round(all_in, 2),
                "pct_of_retail": round(all_in / retail, 3) if retail else None,
                "savings": round(retail - all_in, 2) if retail else None,
                "ends_unix": end_ts, "ends_local": fmt_local(end_ts),
                "hours_to_close": round((end_ts - now_ts) / 3600.0, 2) if end_ts else None,
                "pickup_address": auctions_info[aid]["pickup_address"], "pickup_city": clean(a.get("city")),
                "distance_mi": dist, "geo_source": geo_src, "pickup_times": auctions_info[aid]["pickup_times"],
                "preview": auctions_info[aid]["preview"],
                "photo_count": len(it.get("images") or []),
                "stock_photo_note": bool(re.search(r"(?i)stock\s*photos?", title)),
                "url": it.get("item_url") or ("%s/auction/%s/item/%s/" % (BID, aid, it.get("id"))),
            }
            fail = list(reasons)
            if not ok:
                stats["category_hits_condition_rejected"] += 1
            if not retail:
                stats["category_hits_no_retail"] += 1
                fail.append("no_retail_price")
            tier = None
            if dist is None:
                fail.append("distance_unknown")
            elif dist <= WEST_VALLEY_MAX_MI:
                tier = "west_valley"
                if retail and not (retail >= WV_MIN_RETAIL and all_in < WV_MAX_PCT * retail):
                    fail.append("wv_rule")
            elif dist <= METRO_MAX_MI:
                tier = "farther_metro"
                if retail and not (retail >= FAR_MIN_RETAIL and all_in <= FAR_MAX_PCT * retail):
                    fail.append("far_rule")
            else:
                fail.append("beyond_50mi")
            rec["tier"] = tier
            if fail:
                rec["fail_reasons"] = fail
                for rr in fail:
                    k = rr.split(":")[0]
                    reject_reasons[k] = reject_reasons.get(k, 0) + 1
                if ok and retail and tier:
                    near_misses.append(rec)
                continue
            pct = rec["pct_of_retail"]
            cond_pts = {"factory_sealed": 8, "new": 7, "new_open_box": 6, "open_box": 5, "new_no_box": 5}.get(cond_label, 2)
            seller_pts = 5 if any(p in seller.lower() for p in PREFERRED_SELLERS) else 0
            score = (1 - pct) * 100 + cond_pts + seller_pts + min(rec["savings"], 1500) / 100.0
            if "box_damage_note" in flags:
                score -= 3
            if tier == "farther_metro":
                score -= 2
            rec["deal_score"] = round(score, 1)
            rec["preferred_seller"] = seller_pts > 0
            passed.append(rec)
    passed.sort(key=lambda r: -r["deal_score"])
    near_misses.sort(key=lambda r: (r["pct_of_retail"] if r["pct_of_retail"] is not None else 9))
    stats["passed"] = len(passed)
    return passed, near_misses, stats, reject_reasons, auctions_info

# ---------------------------------------------------------------- photos

def image_dims(path):
    try:
        from PIL import Image  # optional; stdlib fallback below
        with Image.open(path) as img:
            return img.size
    except Exception:
        pass
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(data[i + 5:i + 7], "big")
                    w = int.from_bytes(data[i + 7:i + 9], "big")
                    return w, h
                seg = int.from_bytes(data[i + 2:i + 4], "big")
                i += 2 + seg
    except Exception:
        pass
    return None, None


def download_photos(rec, images):
    """Save photo 1, the LAST photo and a middle photo, using full-size image_url
    (image_url is ~800px; thumb_url / *_t.jpg is 300px; the JSON width/height fields
    describe the thumbnail, not the file)."""
    lid = rec["lot_id"]
    outdir = os.path.join(INSPECT_DIR, "lot_%s" % lid)
    os.makedirs(outdir, exist_ok=True)
    n = len(images)
    if n == 0:
        return {"dir": outdir, "files": [], "note": "no photos"}
    idx = [0]
    if n > 3:
        idx.append(n // 2)
    if n > 1:
        idx.append(n - 1)
    files = []
    for i in sorted(set(idx)):
        im = images[i]
        url = im.get("image_url") or im.get("thumb_url") or ""
        if url.startswith("//"):
            url = "https:" + url
        ext = os.path.splitext(urllib.parse.urlparse(url).path)[1] or ".jpg"
        label = "first" if i == 0 else ("last" if i == n - 1 else "mid%d" % (i + 1))
        fn = os.path.join(outdir, "%02d_%s%s" % (i + 1, label, ext.lower()))
        try:
            data = _request(url, timeout=30)
            with open(fn, "wb") as fh:
                fh.write(data)
            w, h = image_dims(fn)
            files.append({"file": fn, "photo_index": i + 1, "of": n, "label": label, "url": url,
                          "bytes": len(data), "width": w, "height": h})
        except Exception as e:
            files.append({"photo_index": i + 1, "url": url, "error": str(e)})
    return {"dir": outdir, "files": files}

# ---------------------------------------------------------------- output

def md_table(rows):
    if not rows:
        return "_No lots passed all rules._\n"
    lines = ["| # | Score | Lot | Category | Seller | Cond. | Retail | Bid (n) | All-in | % retail | Savings | Dist | Closes | Flags |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        flags = ", ".join(r["flags"] + (["stock_photo_note"] if r["stock_photo_note"] else []))
        t = r["title"].replace("|", "/")
        t = (t[:90] + "...") if len(t) > 90 else t
        lines.append("| %d | %s | [%s](%s) | %s | %s | %s / %s | $%s | $%s (%d) | $%s | %.1f%% | $%s | %s mi (%s) | %s | %s |" % (
            i, r["deal_score"], t, r["url"], ", ".join(r["categories"]), r["seller"], r["condition_label"], r["guarantee"],
            format(r["retail"], ",.2f"), format(r["current_bid"], ",.2f"), r["bid_count"], format(r["all_in"], ",.2f"),
            r["pct_of_retail"] * 100, format(r["savings"], ",.2f"), r["distance_mi"], r["pickup_city"], r["ends_local"], flags))
    out = "\n".join(lines) + "\n"
    for i, r in enumerate(rows, 1):
        out += "\n- #%d lot %s pickup: %s - %s" % (i, r["lot_id"], r["pickup_address"], r["pickup_times"] or "pickup times n/a")
        if r.get("photos"):
            out += " - photos: %s" % r["photos"]["dir"]
    return out + "\n"


def load_alerted():
    try:
        return json.load(open(ALERTED_PATH))
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser(description="LocalAuctions tiny-home deal watcher (read-only)")
    ap.add_argument("--mode", choices=["digest", "closing"], required=True)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--download-photos", type=int, default=None)
    ap.add_argument("--window-hours", type=float, default=2.5)
    ap.add_argument("--mark-alerted", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="ignore cache")
    ap.add_argument("--cache-ttl", type=int, default=CACHE_TTL_SEC)
    ap.add_argument("--json-only", action="store_true")
    ap.add_argument("--show-near-misses", type=int, default=5)
    args = ap.parse_args()
    t0 = time.time()
    photos_n = args.download_photos if args.download_photos is not None else (8 if args.mode == "digest" else 5)

    ttl = args.cache_ttl if args.mode == "digest" else min(args.cache_ttl, 10 * 60)
    scan = load_scan(refresh=args.refresh, ttl=ttl)
    now_ts = time.time()
    passed, near, stats, rejects, auctions_info = evaluate(scan, now_ts)

    if args.mode == "closing":
        alerted = load_alerted()
        horizon = now_ts + args.window_hours * 3600.0
        picks = [r for r in passed if r["ends_unix"] and now_ts < r["ends_unix"] <= horizon
                 and r["lot_id"] not in alerted]
        skipped = sum(1 for r in passed if r["lot_id"] in alerted and r["ends_unix"]
                      and now_ts < r["ends_unix"] <= horizon)
        if args.top:
            picks = picks[:args.top]
        if not picks:
            print("NO_CLOSING_DEALS")
            print(json.dumps({"mode": "closing", "window_hours": args.window_hours, "passed_total": len(passed),
                              "already_alerted_in_window": skipped,
                              "scan_fetched_at": scan.get("fetched_at_local"), "from_cache": scan.get("from_cache"),
                              "runtime_sec": round(time.time() - t0, 1)}), file=sys.stderr)
            return 0
    else:
        picks = passed[:args.top]

    if photos_n > 0:
        img_index = {}
        for aid, blob in scan["auctions"].items():
            for it in blob["items"]:
                img_index[str(it.get("id"))] = it.get("images") or []
        for r in picks[:photos_n]:
            r["photos"] = download_photos(r, img_index.get(r["lot_id"], []))

    if args.mode == "closing" and args.mark_alerted:
        alerted = load_alerted()
        stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        for r in picks:
            alerted[r["lot_id"]] = {"alerted_at": stamp, "title": r["title"][:120], "ends_local": r["ends_local"]}
        cutoff = time.time() - 14 * 86400
        for k in list(alerted):
            try:
                if dt.datetime.fromisoformat(alerted[k]["alerted_at"]).timestamp() < cutoff:
                    del alerted[k]
            except Exception:
                pass
        json.dump(alerted, open(ALERTED_PATH, "w"), indent=1)

    result = {
        "mode": args.mode,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scan_fetched_at": scan.get("fetched_at_local"),
        "from_cache": scan.get("from_cache"),
        "fetch_seconds": scan.get("fetch_seconds"),
        "az_auctions": len(scan["auctions"]),
        "scan_errors": scan.get("errors"),
        "rules": {
            "west_valley": "<= %g mi: all_in < 50%% retail and retail >= $75" % WEST_VALLEY_MAX_MI,
            "farther_metro": "> %g and <= %g mi: all_in <= 35%% retail and retail >= $300" % (WEST_VALLEY_MAX_MI, METRO_MAX_MI),
            "condition": "extra_info must be 2 Day Guarantee or On Site Guarantee; hard-exclude defect/used/lot keywords",
            "all_in": "max(current_bid, starting_bid, $5) * (1+BP) * (1+tax)",
        },
        "stats": stats,
        "reject_reason_counts": dict(sorted(rejects.items(), key=lambda x: -x[1])),
        "picks": picks,
        "near_misses": near[:args.show_near_misses] if args.mode == "digest" else [],
        "auctions": sorted(auctions_info.values(), key=lambda a: (a["distance_mi"] is None, a["distance_mi"] or 0)),
        "runtime_sec": round(time.time() - t0, 1),
    }
    if args.mode == "closing":
        result["window_hours"] = args.window_hours
        result["marked_alerted"] = bool(args.mark_alerted)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    if not args.json_only:
        print("\n\n---\n")
        print("## LocalAuctions tiny-home %s - %s (%d AZ auctions, scan %s%s)\n" % (
            args.mode, result["generated_at"], result["az_auctions"], result["scan_fetched_at"],
            ", cached" if result["from_cache"] else ""))
        print(md_table(picks))
        if args.mode == "digest" and near:
            print("\n### Closest near-misses (passed condition, failed price rule)\n")
            for r in near[:args.show_near_misses]:
                print("- %s - %s - retail $%s, all-in $%s (%.0f%%), %s mi, closes %s - %s" % (
                    r["title"][:100], r["seller"], format(r["retail"], ",.2f"), format(r["all_in"], ",.2f"),
                    (r["pct_of_retail"] or 0) * 100, r["distance_mi"], r["ends_local"], r["url"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
