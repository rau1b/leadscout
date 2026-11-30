"""Lead score 0-100 = need for a website + ability to pay, with plain-English reasons."""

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
from leadscout.sources.common import DIRECTORY_DOMAINS, SOCIAL_DOMAINS, domain, domain_in

# A finding about the site itself decides the need alone: (points, reason).
NEED = {
    "no_website": (60, "No website at all"),
    "dead_google_site": (60, "Google listing links to a dead business.site page"),
    "domain_dead": (60, "Website domain no longer works (likely expired)"),
    "social_only": (55, "Only a social media page, no website"),
    "listing_only": (50, "Only a directory listing (Justdial etc.), no website"),
    "site_broken": (50, "Website is broken, parked or not loading"),
    "site_parked": (50, "Website is broken, parked or not loading"),
    "free_subdomain": (40, "Website is on a free subdomain"),
}
# A working site's findings add up, capped at 70; reasons are listed in this order. Step 5 (scoring v2) revisits the weights.
PAGE_NEED = (
    ("slow_mobile_score", lambda v: 30 if int(v) < 50 else 15, "PageSpeed mobile score {}/100"),
    ("slow_mobile_load", 10, "Main content takes {}s to load on mobile"),
    ("bad_certificate", 20, "Security certificate has a problem (some browsers and phones may warn visitors)"),
    ("no_https", 15, "No HTTPS (browsers show 'Not secure')"),
    ("no_mobile_viewport", 20, "Not built for mobile screens"),
    ("old_copyright", 10, "Footer still says © {}"),
    ("no_whatsapp", 5, "No WhatsApp chat button"),
    ("no_click_to_call", 5, "No tap-to-call button"),
)


def site_need(a, found: list[dict] | None = None) -> tuple[int, list[str]]:
    """Need points and reasons from the lead's findings (built from the audit row `a` when not given)."""
    by_code = {f["code"]: f for f in (findings.build(a, a) if found is None else found)}
    for code, (pts, why) in NEED.items():
        if code in by_code:
            return pts, [why]
    pts, why = 0, []
    for code, points, reason in PAGE_NEED:
        if code in by_code:
            value = by_code[code]["value"]
            pts += points(value) if callable(points) else points
            why.append(reason.format(value))
    return min(pts, 70), why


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
        elif google.get(r["id"], {}).get("businessStatus") == "CLOSED_PERMANENTLY":
            excluded = "Closed for good, according to Google"

        need, reasons = site_need(r, found.get(r["id"], []))
        value = 0
        if any(x in cat for x in sc["high_value"]):
            value += 15
            reasons.append("High-value category")
        if (r["confidence"] or 0) >= 0.8:
            value += 5
        if email:
            value += 10
            reasons.append("Email address found")
        if r["phone_type"] == "mobile":
            value += 5
        if (google.get(r["id"], {}).get("userRatingCount") or 0) >= WELL_REVIEWED:
            value += 5
            reasons.append("Well reviewed on Google")  # never Google's numbers: those may not be stored
        leads.append({"r": r, "email": email, "excluded": excluded, "score": min(100, need + value), "reasons": reasons,
                      "site": site_domain, "write": True})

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
    con.commit()
    return dict(stats)
