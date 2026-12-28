"""
Lead Finder - daily lead collector.

What this file does, in plain English:
1. SAM.gov: asks for every federal notice posted in Washington over the last
   few weeks (one request, far under the free daily limit).
2. WEBS: reads Washington's public bid calendar, page by page.
3. Keeps only the bids that look like painting or woodwork jobs.
4. Merges them with leads found on earlier days, so we know which are new.
5. Saves everything to docs/leads.json, which the dashboard page reads.

If one website is down, the other still runs and yesterday's leads stay.
It runs automatically every morning on GitHub (.github/workflows/daily.yml).
Your SAM.gov key is never written in this file: GitHub hands it to the
script as a hidden "secret" called SAM_API_KEY.
"""

import html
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
    # Only construction jobs: NAICS codes starting with 23 are construction.
    # This drops supply orders like "wood screws" or "paint booth maintenance".
    if naics and not naics.startswith("23") and naics not in PAINTING_NAICS | WOODWORK_NAICS:
        return []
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
    return ", ".join(p for p in (city, state) if p) or "Location not listed"


US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def in_washington(notice):
    """True if the job is in Washington. SAM.gov's state filter also returns
    jobs elsewhere that a Washington office manages, so we check again."""
    pop_state = ((notice.get("placeOfPerformance") or {}).get("state") or {}).get("code") or ""
    if pop_state:
        return pop_state.upper() == STATE
    # No location given: look for a state in the title, like "Mobile, AL".
    for code in re.findall(r",\s*([A-Z]{2})\b", notice.get("title") or ""):
        if code in US_STATES and code != STATE:
            return False
    return True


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


# ---------- Source 2: WEBS (Washington state bid calendar) ----------
#
# WEBS shows its public bid calendar at BidCalendar.aspx, 25 bids per page.
# Pages 2, 3, 4... are reached the way the page's own number links do it:
# by sending the page's hidden form fields back with the page number to open.
# The calendar has no agency or county per bid, so those come from the bid
# itself when you open "View details" (that needs your WEBS login).

WEBS_URL = "https://pr-webs-vendor.des.wa.gov/BidCalendar.aspx"
WEBS_DETAILS = "https://pr-webs-vendor.des.wa.gov/Search_BidDetails.aspx?ID="
WEBS_MAX_PAGES = 10

# Words strong enough to count when they appear in a bid's description
# (titles use the full word lists above).
STRONG_DESCRIPTION_WORDS = {
    "Painting": [r"painting", r"repaint", r"paint"],
    "Woodwork": [r"carpentry", r"millwork", r"cabinetry", r"casework", r"finish carpentry"],
}


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(re.sub(r"\s+", " ", text)).strip()


def webs_request(cookie_opener, data=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(WEBS_URL, data=body, headers={"User-Agent": "LeadFinder/1.0 (daily bid check)"})
    with cookie_opener.open(req, timeout=90) as resp:
        return resp.read().decode("utf-8", "replace")


def parse_webs_page(page_html):
    bids = []
    rows = re.split(r'<tr class="grid_item(?:_alt)?">', page_html)[1:]
    for row in rows:
        link = re.search(r'_DetailsHyperlink" href="Search_BidDetails\.aspx\?ID=(\d+)">(.*?)</a>', row, re.S)
        if not link:
            continue
        date_cell = row[: link.start()]
        close = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", date_cell)
        after = row[link.end():]
        ref = re.search(r"Ref#:\s*([^<]*)", after)
        desc_html = after.split("_SolicitationsUpdatePanel")[0]
        desc_html = re.sub(r"^.*?Ref#:[^<]*<br\s*/?>", "", desc_html, count=1, flags=re.S)
        desc_html = desc_html.rsplit("<div", 1)[0]
        contact = re.search(r'<span class="grid_item_td">(.*?)</span>', after, re.S)
        bids.append({
            "id": link.group(1),
            "title": clean(link.group(2)),
            "ref": clean(ref.group(1)) if ref else "",
            "description": clean(desc_html),
            "close": close.group(1) if close else "",
            "contact": clean(contact.group(1)) if contact else "",
        })
    return bids


def webs_dates(value):
    try:
        return datetime.strptime(value, "%m/%d/%y").date()
    except ValueError:
        try:
            return datetime.strptime(value, "%m/%d/%Y").date()
        except ValueError:
            return None


def fetch_webs(old, today):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    page_html = webs_request(opener)
    seen_pages = {"1"}
    bids = []
    for _ in range(WEBS_MAX_PAGES):
        page_bids = parse_webs_page(page_html)
        bids.extend(page_bids)
        print(f"WEBS page {len(seen_pages)}: {len(page_bids)} bids")
        pager = re.findall(r"__doPostBack\(&#39;(DataGrid1\$_ctl\d+\$_ctl\d+)&#39;,&#39;&#39;\)\">(\d+)<", page_html)
        nxt = next(((target, num) for target, num in pager if num not in seen_pages), None)
        if not nxt:
            break
        seen_pages.add(nxt[1])
        form = dict(re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page_html))
        form = {k: html.unescape(v) for k, v in form.items()}
        form["__EVENTTARGET"] = nxt[0]
        form["__EVENTARGUMENT"] = ""
        page_html = webs_request(opener, form)

    leads = {}
    for b in bids:
        trades = []
        for trade, words in (("Painting", PAINTING_WORDS), ("Woodwork", WOODWORK_WORDS)):
            if word_match(words, b["title"]) or word_match(STRONG_DESCRIPTION_WORDS[trade], b["description"]):
                trades.append(trade)
        if not trades:
            continue
        lead_id = "webs-" + b["id"]
        deadline = webs_dates(b["close"])
        leads[lead_id] = {
            "id": lead_id,
            "title": b["title"],
            "agency": "WA public agency" + (f" · contact {b['contact']}" if b["contact"] else ""),
            "place": "Washington",
            "source": "WEBS",
            "group": "State",
            "trades": trades,
            "noticeType": ("Ref# " + b["ref"]) if b["ref"] else "",
            "setAside": "",
            "posted": "",
            "deadline": str(deadline) if deadline else "",
            "link": WEBS_DETAILS + b["id"],
            "firstSeen": old.get(lead_id, {}).get("firstSeen", today.isoformat()),
        }
    print(f"WEBS: {len(bids)} open bids checked, {len(leads)} painting/woodwork matches")
    return leads


# ---------- Source 1 wrapper: SAM.gov ----------

def fetch_sam(old, today):
    api_key = os.environ.get("SAM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("SAM_API_KEY is missing. Add it under Settings > Secrets and variables > Actions.")
    posted_from = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%m/%d/%Y")
    posted_to = today.strftime("%m/%d/%Y")

    notices = []
    for page in range(MAX_PAGES):
        data = fetch_page(api_key, posted_from, posted_to, page)
        batch = data.get("opportunitiesData") or []
        notices.extend(batch)
        total = int(data.get("totalRecords") or 0)
        print(f"SAM.gov page {page + 1}: got {len(batch)} notices (total available: {total})")
        if len(notices) >= total or not batch:
            break

    leads = {}
    for n in notices:
        if (n.get("type") or "").strip().lower() in SKIP_TYPES:
            continue
        if str(n.get("active", "Yes")).lower() == "no":
            continue
        if not in_washington(n):
            continue
        trades = classify(n)
        if not trades:
            continue
        lead_id = "sam-" + str(n.get("noticeId"))
        deadline = parse_date(n.get("responseDeadLine"))
        leads[lead_id] = {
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
    print(f"SAM.gov: {len(leads)} painting/woodwork matches")
    return leads


# ---------- Main ----------

SOURCES = [("SAM.gov", fetch_sam), ("WEBS", fetch_webs)]
RULES_VERSION = 2


def main():
    now = datetime.now(timezone.utc)
    today = now.date()

    # Load what we found on earlier days
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        saved = {}
    # Leads saved by an older version of these rules are dropped once, so the
    # stricter rules (construction only, in Washington) clean up the list.
    old = {l["id"]: l for l in saved.get("leads", [])} if saved.get("rules") == RULES_VERSION else {}
    status = saved.get("sources", {})

    # Ask each source. If one fails, the others still run and its old leads stay.
    found = {}
    failures = []
    for name, fetch in SOURCES:
        try:
            found.update(fetch(old, today))
            status[name] = {"ok": True, "checked": now.isoformat(timespec="minutes")}
        except Exception as e:  # keep going if one website is down or changed
            print(f"!! {name} failed: {e}")
            failures.append(name)
            status[name] = {"ok": False, "checked": now.isoformat(timespec="minutes"), "error": str(e)[:200]}

    # Keep older leads that weren't in today's download, until their deadline is
    # more than KEEP_EXPIRED_DAYS in the past.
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
        json.dump({"updated": now.isoformat(timespec="minutes"), "rules": RULES_VERSION, "sources": status, "leads": leads}, f, indent=1)

    new_today = sum(1 for l in leads if l["firstSeen"] == today.isoformat())
    print(f"Saved {len(leads)} leads ({new_today} new today).")
    if len(failures) == len(SOURCES):
        sys.exit("Every source failed: see the messages above.")


if __name__ == "__main__":
    main()
