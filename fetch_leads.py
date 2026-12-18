"""
Lead Finder - daily lead collector.

What this file does, in plain English:
1. Asks SAM.gov for every federal contract notice posted in Washington
   state over the last few weeks (one request, so we stay far under the
   daily limit for free API keys).
2. Keeps only the ones that look like painting or woodwork jobs.
3. Merges them with the leads we already found before, so we know which
   ones are "new today".
4. Saves everything to docs/leads.json, which the dashboard page reads.

It runs automatically every morning on GitHub (see .github/workflows/daily.yml).
Your API key is never written in this file: GitHub hands it to the script
as a hidden "secret" called SAM_API_KEY.
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------- Settings you can change ----------

STATE = "WA"            # place of performance
LOOKBACK_DAYS = 21      # how far back to look for newly posted notices
MAX_PAGES = 3           # up to 3 x 1000 notices per run (normally 1 is enough)
KEEP_EXPIRED_DAYS = 7   # drop leads whose bid deadline passed more than this long ago

# NAICS codes = the government's job-type numbers.
PAINTING_NAICS = {"238320"}                       # Painting and wall covering
WOODWORK_NAICS = {"238350", "238130", "337110"}   # Finish carpentry, framing, wood cabinets

# Words we look for in the notice title (whole words only, so "trim" does not
# match "tree trimming").
PAINTING_WORDS = [r"paint", r"painting", r"repaint", r"coating", r"coatings", r"wall ?covering"]
WOODWORK_WORDS = [r"carpentry", r"millwork", r"cabinet", r"cabinets", r"casework", r"trim",
                  r"wood", r"woodwork", r"deck", r"decking", r"siding", r"framing", r"door", r"doors"]

# Notice types we skip (these are not open bids).
SKIP_TYPES = {"award notice", "justification", "sale of surplus property", "intent to bundle requirements (dod-funded)"}

API_URL = "https://api.sam.gov/opportunities/v2/search"
OUT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "leads.json")

# ---------- Helpers ----------

def word_match(words, text):
    return any(re.search(r"\b" + w + r"\b", text, re.IGNORECASE) for w in words)


def classify(notice):
    """Return a list like ['Painting'] or ['Woodwork'] or both, or [] if it doesn't fit."""
    naics = str(notice.get("naicsCode") or "")
    title = notice.get("title") or ""
    trades = []
    if naics in PAINTING_NAICS or word_match(PAINTING_WORDS, title):
        trades.append("Painting")
    if naics in WOODWORK_NAICS or word_match(WOODWORK_WORDS, title):
        trades.append("Woodwork")
    return trades


def parse_date(value):
    """SAM.gov dates come as '2026-12-01' or '2026-12-20T14:00:00-08:00'. Return a date or None."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def place_text(notice):
    pop = notice.get("placeOfPerformance") or {}
    city = ((pop.get("city") or {}).get("name") or "").title()
    state = (pop.get("state") or {}).get("code") or ""
    return ", ".join(p for p in (city, state) if p) or "Washington"


def agency_text(notice):
    path = notice.get("fullParentPathName") or ""
    parts = [p.strip() for p in path.split(".") if p.strip()]
    if not parts:
        return "Federal agency"
    # Show the first and last level, e.g. "DEPT OF THE NAVY · NAVFAC NORTHWEST"
    return parts[0].title() if len(parts) == 1 else f"{parts[0].title()} · {parts[-1].title()}"


def fetch_page(api_key, posted_from, posted_to, offset):
    params = {
        "api_key": api_key,
        "postedFrom": posted_from,
        "postedTo": posted_to,
        "state": STATE,
        "limit": 1000,
        "offset": offset,
    }
    url = API_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "LeadFinder/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


# ---------- Main ----------

def main():
    api_key = os.environ.get("SAM_API_KEY", "").strip()
    if not api_key:
        sys.exit("SAM_API_KEY is missing. Add it under Settings > Secrets and variables > Actions.")

    now = datetime.now(timezone.utc)
    today = now.date()
    posted_from = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%m/%d/%Y")
    posted_to = today.strftime("%m/%d/%Y")

    # 1. Download notices
    notices = []
    for page in range(MAX_PAGES):
        data = fetch_page(api_key, posted_from, posted_to, page)
        batch = data.get("opportunitiesData") or []
        notices.extend(batch)
        total = int(data.get("totalRecords") or 0)
        print(f"Page {page + 1}: got {len(batch)} notices (total available: {total})")
        if len(notices) >= total or not batch:
            break

    # 2. Load what we found on earlier days
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            old = {l["id"]: l for l in json.load(f).get("leads", [])}
    except (FileNotFoundError, json.JSONDecodeError):
        old = {}

    # 3. Keep painting / woodwork notices that are still open
    found = {}
    for n in notices:
        if (n.get("type") or "").strip().lower() in SKIP_TYPES:
            continue
        if str(n.get("active", "Yes")).lower() == "no":
            continue
        trades = classify(n)
        if not trades:
            continue
        lead_id = "sam-" + str(n.get("noticeId"))
        deadline = parse_date(n.get("responseDeadLine"))
        found[lead_id] = {
            "id": lead_id,
            "title": (n.get("title") or "Untitled notice").strip(),
            "agency": agency_text(n),
            "place": place_text(n),
            "source": "SAM.gov",
            "group": "Federal",
            "trades": trades,
            "noticeType": n.get("type") or "",
            "setAside": n.get("typeOfSetAsideDescription") or n.get("setAside") or "",
            "posted": str(parse_date(n.get("postedDate")) or ""),
            "deadline": str(deadline) if deadline else "",
            "link": n.get("uiLink") or "",
            "firstSeen": old.get(lead_id, {}).get("firstSeen", today.isoformat()),
        }

    # 4. Keep older leads that weren't in today's download (posted before the lookback window),
    #    unless their deadline passed more than KEEP_EXPIRED_DAYS ago.
    for lead_id, lead in old.items():
        if lead_id in found:
            continue
        dl = parse_date(lead.get("deadline"))
        if dl and dl < today - timedelta(days=KEEP_EXPIRED_DAYS):
            continue
        found[lead_id] = lead

    leads = sorted(found.values(), key=lambda l: (l["deadline"] or "9999-12-31"))

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump({"updated": now.isoformat(timespec="minutes"), "leads": leads}, f, indent=1)

    new_today = sum(1 for l in leads if l["firstSeen"] == today.isoformat())
    print(f"Saved {len(leads)} leads ({new_today} new today).")


if __name__ == "__main__":
    main()
