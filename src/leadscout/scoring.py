"""Lead score 0-100: the weighted mean of Need, Fit, Reach and Intent, each with plain-English reasons."""

import json
import math
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from leadscout import emailcheck
from leadscout.audit import findings
from leadscout.audit.classify import FREE_HOSTS
from leadscout.compliance import is_suppressed
from leadscout.db import jload, now
from leadscout.pitch.templates import is_local
from leadscout.sources.common import DIRECTORY_DOMAINS, SOCIAL_DOMAINS, domain, domain_in

# Scoring v2: four sub-scores 0-100 (Need, Fit, Reach, Intent), each with plain reasons; the total is their weighted
# mean, with weights from [scoring.weights]. leads.score holds the total, so everything that reads it is unchanged.

# A finding about the site itself decides Need alone, in this order.
SITE_NEED = {
    "no_website": (100, "No website at all"),
    "dead_google_site": (100, "Google listing links to a dead business.site page"),
    "domain_dead": (100, "Website domain no longer works (likely expired)"),
    "social_only": (90, "Only a social media page, no website"),
    "listing_only": (80, "Only a directory listing (Justdial etc.), no website"),
    "site_broken": (80, "Website is broken, parked or not loading"),
    "site_parked": (80, "Website is broken, parked or not loading"),
    "free_subdomain": (65, "Website is on a free subdomain"),
}
# A working site's findings add up by severity, capped at 100.
SEVERITY_POINTS = {3: 40, 2: 25, 1: 8}
# Reasons for a working site's findings: these keep their v1 wording and come first; others use the finding's label.
PAGE_REASONS = {
    "slow_mobile_score": "PageSpeed mobile score {}/100",
    "slow_mobile_load": "Main content takes {}s to load on mobile",
    "bad_certificate": "Security certificate has a problem (some browsers and phones may warn visitors)",
    "no_https": "No HTTPS (browsers show 'Not secure')",
    "no_mobile_viewport": "Not built for mobile screens",
    "old_copyright": "Footer still says © {}",
    "no_whatsapp": "No WhatsApp chat button",
    "no_click_to_call": "No tap-to-call button",
}
NOTHING_TO_FIX = "Nothing measured to fix"


def site_need(a, found: list[dict] | None = None) -> tuple[int, list[str]]:
    """Need 0-100 and reasons from the lead's findings (built from the audit row `a` when not given)."""
    found = findings.build(a, a) if found is None else found
    by_code = {f["code"]: f for f in found}
    for code, (pts, why) in SITE_NEED.items():
        if code in by_code:
            return pts, [why]
    why = [text.format(by_code[c]["value"]) for c, text in PAGE_REASONS.items() if c in by_code]
    why += [findings.LABELS.get(f["code"], f["code"]) for f in sorted(found, key=lambda f: -f["severity"])
            if f["code"] not in PAGE_REASONS]
    return min(100, sum(SEVERITY_POINTS[f["severity"]] for f in found)), why


def fit(r, cat: str, sc: dict, google: dict) -> tuple[int, list[str]]:
    """Can they pay: category, how sure the listing is, and (Places on) Google's review count and open status."""
    pts, why = 0, []
    if any(x in cat for x in sc["high_value"]):
        pts += 50
        why.append("High-value category")
    if (r["confidence"] or 0) >= 0.8:
        pts += 30
        why.append("Listing details are reliable")
    if (google.get("userRatingCount") or 0) >= WELL_REVIEWED:
        pts += 10
        why.append("Well reviewed on Google")  # never Google's numbers: those may not be stored
    if google.get("businessStatus") == "OPERATIONAL":
        pts += 10
        why.append("Open, according to Google")
    return pts, why


def reach(r, email: str | None, home: str) -> tuple[int, list[str]]:
    """Can we reach them: a deliverable email, a mobile number, and nearby."""
    pts, why = 0, []
    if email:
        pts += 60
        why.append("Email address found")
    if r["phone_type"] == "mobile":
        pts += 25
        why.append("Mobile number")
    if is_local(dict(r), home):
        pts += 15
        why.append("In your home area")
    return pts, why


def intent(found: list[dict], demo_viewed: bool, replied: bool) -> tuple[int, list[str]]:
    """Signs they may buy now: their domain is about to lapse, they opened our demo (contract C1), they replied."""
    pts, why = 0, []
    if any(f["code"] == "domain_expiring" for f in found):
        pts += 40
        why.append("Domain expires within 60 days")
    if demo_viewed:
        pts += 40
        why.append("Opened the demo we made")
    if replied:
        pts += 50
        why.append("Replied to us")
    return min(100, pts), why


def total(parts: dict[str, int], weights: dict) -> int:
    """Weighted mean of the sub-scores, 0-100."""
    w = {k: float(weights[k]) for k in parts}
    return round(sum(parts[k] * w[k] for k in parts) / (sum(w.values()) or 1))


# A chain word followed by one of these is a street or area named after it ("Subway Road Cafe"), not the chain.
STREET_WORDS = ("road", "rd", "street", "st", "marg", "lane", "nagar", "colony")


def chain_in_name(name: str | None, chains: list[str]) -> str | None:
    """The chain a business name belongs to, matched as whole words, singular or plural, with or without an
    apostrophe ("Domino's", "Dominos", "FabHotel"). None when there's no match."""
    low = (name or "").lower().replace("’", "'")
    for chain in chains:
        base = re.escape(chain.lower().strip().removesuffix("s"))
        if re.search(rf"\b{base}(?:'?s)?\b(?!\s+(?:{'|'.join(STREET_WORDS)})\b)", low):
            return chain
    return None


def _demo_viewed(con) -> set[str]:
    """Businesses that opened their demo (contract C1). Find & qualify works without the demos table."""
    if not con.execute("select 1 from sqlite_master where type = 'table' and name = 'demos'").fetchone():
        return set()
    return {bid for (bid,) in con.execute("select business_id from demos where first_viewed_at is not null")}


# Which copy of a duplicated place to keep: the one furthest along with you. Opted-out, bounced and lost
# rank high too, so their twin listing never gets pitched instead.
STATUS_RANK = {"won": 9, "replied": 8, "meeting": 8, "proposal": 8, "contacted": 7, "opted_out": 7, "bounced": 7, "lost": 7, "approved": 5,
               "drafted": 4, "hidden": 3, "new": 1, "excluded": 0}
SAME_PLACE_KM = 15  # the same name this close is the same business (branches get one pitch, not two)


def name_key(name: str | None) -> str:
    """"Rajrudra Developers." and "rajrudra  developers" are the same name."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split())


def km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


class DuplicateFinder:
    """Remembers kept leads; a later listing with the same phone, own website, or name nearby is a duplicate."""

    def __init__(self):
        self.keys: set[tuple] = set()
        self.names: dict[str, list[tuple]] = {}

    def seen_before(self, r, site_domain: str) -> bool:
        keys = set()
        if r["phone"]:
            keys.add(("phone", r["phone"]))
        if site_domain and site_domain not in FREE_HOSTS and not domain_in(r["website"], SOCIAL_DOMAINS + DIRECTORY_DOMAINS):
            keys.add(("site", site_domain))
        name = name_key(r["name"])
        here = (r["lat"], r["lon"]) if r["lat"] is not None and r["lon"] is not None else None
        city = (r["city"] or "").strip().lower()
        phone = r["phone"]
        same_name_nearby = any(
            (km_between(here, there) <= SAME_PLACE_KM if here and there else city == other_city)
            and not (phone and other_phone and phone != other_phone)  # "Sai Dental" twice, two phones: two clinics
            for there, other_city, other_phone in self.names.get(name, [])
        )
        dup = same_name_nearby or bool(keys & self.keys)
        self.keys |= keys
        if name:
            self.names.setdefault(name, []).append((here, city, phone))
        return dup


# Leads whose email address is in use: rescoring never clears it.
IN_CONTACT = ("approved", "contacted", "replied", "meeting", "proposal", "won")


def chain_domains(con, min_count: int = 3) -> set[str]:
    """Domains used by several listings are chains, hospitals or aggregators: skip them."""
    counts = Counter()
    for (w,) in con.execute("select website from businesses where website is not null"):
        if not domain_in(w, SOCIAL_DOMAINS + DIRECTORY_DOMAINS) and domain(w) not in FREE_HOSTS:
            counts[domain(w)] += 1  # sites.google.com etc. host many unrelated businesses
    return {d for d, n in counts.items() if n >= min_count}


WELL_REVIEWED = 20  # Google reviews: an established business that can likely pay for a website
EARLY = (None, "new", "excluded", "drafted", "approved")  # statuses whose score still decides anything


def _google_details(con, cfg, rows, only) -> dict:
    """Live Google details for the leads rescored here that have a place id, in memory only (Google's terms).
    Empty when Places is off; stops quietly at the monthly cap or on a network error."""
    import httpx

    from leadscout.enrich import places

    if not places.enabled(cfg):
        return {}
    ids = dict(con.execute("select business_id, source_id from source_records where source = ?", (places.SOURCE,)).fetchall())
    out = {}
    for r in rows:
        pid = ids.get(r["id"])
        if pid and (not only or r["id"] == only) and r["lead_status"] in EARLY:
            try:
                out[r["id"]] = places.details(con, cfg, pid)
            except places.CapReached:
                break
            except (httpx.HTTPError, ValueError):
                continue  # one lookup failing never stops scoring
    return out


def score_all(con, cfg, only: str | None = None) -> dict:
    """Score every lead, or with `only`, just that business (duplicate checks still see every listing)."""
    sc = cfg.scoring
    chains = chain_domains(con)
    rows = con.execute(
        """select b.*, a.site_class, a.perf_score, a.lcp_s, a.https, a.viewport, a.copyright_year,
                  a.has_whatsapp, a.has_tel, a.found_emails, a.fetch_error, l.status as lead_status, l.email as lead_email, l.score as lead_score
           from businesses b join audits a on a.business_id = b.id
           left join leads l on l.business_id = b.id"""
    ).fetchall()
    # Check every email domain in parallel up front (cached), instead of one slow DNS lookup at a time.
    domains = {e.rsplit("@", 1)[1].lower() for r in rows if not only or r["id"] == only
               for e in jload(r["emails"]) + jload(r["found_emails"]) if "@" in e}
    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(emailcheck.domain_accepts_mail, domains))
    google = _google_details(con, cfg, rows, only)
    found = findings.latest(con, only)
    weights, home = sc["weights"], cfg.sender.get("city") or ""
    viewed = _demo_viewed(con)
    # A real reply only: bounces and opt-outs are stored in replies too.
    replied = {bid for (bid,) in con.execute("select distinct business_id from replies where kind = 'replied' and business_id is not null")}
    leads = []
    for r in rows:
        if only and r["id"] != only:
            # Not rescored, but still in the running for "which copy of a duplicate to keep", with its stored values.
            leads.append({"r": r, "email": r["lead_email"], "excluded": "kept" if r["lead_status"] == "excluded" else None,
                          "score": r["lead_score"] or 0, "reasons": [], "site": domain(r["website"]), "write": False})
            continue
        cat = f"{r['category'] or ''} {r['category_path'] or ''}".lower()
        site_domain = domain(r["website"])
        candidates = jload(r["emails"]) + jload(r["found_emails"])
        email = emailcheck.best_email(candidates, site_domain) if candidates else None
        old_email = r["lead_email"]
        if email is None and old_email and (r["lead_status"] in IN_CONTACT or emailcheck.is_deliverable(old_email) is None):
            email = old_email  # never drop an address we're talking to, or one DNS just couldn't check right now
        excluded = None
        if any(x in cat for x in sc["excluded"]):
            excluded = "Category not worth pitching"
        elif r["brand"]:
            excluded = f"Brand/chain ({r['brand']})"
        elif site_domain in chains:
            excluded = f"Chain or aggregator domain ({site_domain})"
        elif is_suppressed(con, email, r["phone"]):
            excluded = "On the opt-out list"
        elif chain := chain_in_name(r["name"], sc["chain_names"]):
            excluded = f"Brand/chain ({chain})"
        elif google.get(r["id"], {}).get("businessStatus") == "CLOSED_PERMANENTLY":
            excluded = "Closed for good, according to Google"
        fs = found.get(r["id"], [])
        if excluded is None and any(f["code"] == "website_not_theirs" for f in fs):
            excluded = findings.LABELS["website_not_theirs"]  # never pitched until you've checked it by hand

        need = site_need(r, fs)
        if excluded is None and need[0] == 0:
            excluded = NOTHING_TO_FIX  # we sell fixes to measured problems: no finding, no pitch
        parts = {"need": need, "fit": fit(r, cat, sc, google.get(r["id"], {})), "reach": reach(r, email, home),
                 "intent": intent(fs, r["id"] in viewed, r["id"] in replied)}
        scores = {k: v[0] for k, v in parts.items()}
        by_part = {k: v[1] for k, v in parts.items()}
        leads.append({"r": r, "email": email, "excluded": excluded, "score": total(scores, weights), "scores": scores,
                      "reasons": [why for k in parts for why in by_part[k]], "by_part": by_part, "site": site_domain,
                      "write": True})

    # One place, one lead. Keep the copy you've already worked on, else the best lead; the rest are duplicates.
    leads.sort(key=lambda x: (-STATUS_RANK.get(x["r"]["lead_status"], 0), x["excluded"] is not None, -x["score"],
                              x["email"] is None, -(x["r"]["confidence"] or 0)))
    finder = DuplicateFinder()
    stats = Counter()
    for x in leads:
        r = x["r"]
        is_dup = finder.seen_before(r, x["site"])
        if not x["write"]:
            continue
        excluded = "Duplicate listing" if is_dup else x["excluded"]
        score, reasons = (0, [excluded]) if excluded else (x["score"], x["reasons"])

        status = r["lead_status"]
        if status in (None, "new", "excluded") or (is_dup and status in ("drafted", "approved")):
            # A duplicate's draft is dropped too: nothing was sent, and its twin carries on.
            status = "excluded" if excluded or score < sc["min_score"] else "new"
        stats[status] += 1
        con.execute(
            """insert into leads (business_id, score, reasons, status, email, email_ok, updated_at)
               values (?, ?, ?, ?, ?, ?, ?)
               on conflict(business_id) do update set score = excluded.score, reasons = excluded.reasons,
                   status = excluded.status, email = excluded.email, email_ok = excluded.email_ok,
                   updated_at = excluded.updated_at""",
            (r["id"], score, json.dumps(reasons), status, x["email"], int(bool(x["email"])), now()),
        )
        con.execute(  # sub-scores for every lead, excluded and duplicate ones too
            """insert or replace into scores (business_id, fit, need, reach, intent, total, reasons_json, weights_version, scored_at)
               values (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (r["id"], *(x["scores"][k] for k in ("fit", "need", "reach", "intent")), x["score"], json.dumps(x["by_part"]),
             str(weights.get("version", "")), now()),
        )
    con.commit()
    return dict(stats)
