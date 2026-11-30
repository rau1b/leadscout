"""Findings: the problems worth pitching, one row per failed check, each with a stable code, a severity and evidence.

Severity: 3 = no working site or unusable on a phone, 2 = a clear problem a customer would notice, 1 = nice to fix.
A passed check writes nothing. Pitches, scoring and the lead page read these instead of the raw audit columns.
"""

import re
from datetime import date, timedelta

from leadscout.audit.site import EMAIL_RE, is_outdated
from leadscout.db import log_event
from leadscout.sources.common import domain

EXPIRING_DAYS = 60
# shortcut: WordPress below 6.0 (May 2022) counts as outdated; move the line up as releases age.
OLD_WORDPRESS = 6
BUILDERS = ("Wix", "Blogger", "Google Sites", "Linktree")
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")

LABELS = {
    "no_website": "No website",
    "social_only": "Only a social media page",
    "listing_only": "Only a directory listing",
    "dead_google_site": "Listing links to a dead business.site page",
    "domain_dead": "Website domain no longer works",
    "site_broken": "Website doesn't load",
    "site_parked": "Website is parked or empty",
    "free_subdomain": "Website on a free subdomain",
    "website_not_theirs": "Listing's website doesn't look like theirs: check by hand",
    "slow_mobile_score": "Low mobile speed score",
    "slow_mobile_load": "Slow to show its content on a phone",
    "no_mobile_viewport": "Not built for phone screens",
    "bad_certificate": "Security certificate problem",
    "no_https": "No HTTPS, browsers say \"Not secure\"",
    "old_copyright": "Old year in the footer",
    "domain_expiring": "Domain expires soon",
    "cert_expiring": "Security certificate expires soon",
    "outdated_tech": "Outdated technology",
    "site_builder": "Made with a site builder",
    "no_whatsapp": "No WhatsApp button",
    "no_click_to_call": "No tap-to-call link",
    "no_map": "No map",
    "no_contact_form": "No contact or booking form",
    "no_title": "No page title",
    "no_meta_description": "No description for Google",
    "no_local_schema": "No LocalBusiness data for Google",
    "phone_not_on_page": "Listed phone number not found on the site",
    "address_not_on_page": "Locality or pincode not on the site",
}
UNITS = {"slow_mobile_score": "/100", "slow_mobile_load": " s"}


def scrub(text) -> str | None:
    """Evidence snippet: no email address or phone number, at most 200 characters."""
    if not text:
        return None
    return PHONE_RE.sub("…", EMAIL_RE.sub("…", str(text)))[:200]


def _f(code: str, severity: int, value=None, url=None, text=None) -> dict:
    return {"code": code, "severity": severity, "value": None if value is None else str(value),
            "evidence_url": url, "evidence_text": scrub(text)}


def site_class(b, a):
    c, err, url = a.get("site_class"), a.get("fetch_error"), b.get("website")
    if c == "none":
        yield _f("no_website", 3)
    elif c in ("social_only", "directory_only", "dead_google_site", "free_subdomain"):
        code = {"directory_only": "listing_only"}.get(c, c)
        yield _f(code, 2 if c == "free_subdomain" else 3, domain(url), url)
    elif c == "broken" and err == "dns":
        yield _f("domain_dead", 3, None, url)
    elif c == "broken" and err:
        yield _f("site_broken", 3, err, url)
    elif c == "broken":
        yield _f("site_parked", 3, None, url)  # a parked or empty page is the only broken result without an error


def speed(b, a, url):
    p, lcp = a.get("perf_score"), a.get("lcp_s")
    if p is not None and p < 70:
        yield _f("slow_mobile_score", 2 if p < 50 else 1, p, url)
    if lcp and lcp > 4:
        yield _f("slow_mobile_load", 2, lcp, url)


def viewport(b, a, url):
    if a.get("viewport") == 0:
        yield _f("no_mobile_viewport", 3, None, url)


def https(b, a, url):
    if a.get("fetch_error") == "bad_certificate":
        yield _f("bad_certificate", 2, None, url)
    elif not a.get("https"):
        yield _f("no_https", 2, None, url)


def copyright_year(b, a, url):
    y = a.get("copyright_year")
    if is_outdated(y):
        yield _f("old_copyright", 1, y, url, f"© {y}")


def expiring(b, a, url):
    soon = date.today() + timedelta(days=EXPIRING_DAYS)
    for col, code in (("domain_expires", "domain_expiring"), ("cert_expires", "cert_expiring")):
        try:
            if a.get(col) and date.fromisoformat(a[col]) <= soon:
                yield _f(code, 2, a[col], url)
        except ValueError:
            continue  # an unreadable date is no evidence


def technology(b, a, url):
    tech, gen, ver = a.get("tech") or "", a.get("generator") or "", a.get("cms_version")
    old = re.findall(r"jQuery 1\.\d+", f"{tech} {gen}")[:1]
    if ver and ver.split(".")[0].isdigit() and int(ver.split(".")[0]) < OLD_WORDPRESS:
        old.insert(0, f"WordPress {ver}")
    if "Flash" in gen:
        old.append("Flash")
    builder = next((t for t in BUILDERS if t in tech.split(", ") or t in gen), None)
    if old:
        yield _f("outdated_tech", 2, ", ".join(old), url, tech or gen)
    elif builder:
        yield _f("site_builder", 1, builder, url, tech or gen)


def contact(b, a, url):
    for col, code in (("has_whatsapp", "no_whatsapp"), ("has_tel", "no_click_to_call"), ("has_maps", "no_map"),
                      ("has_form", "no_contact_form")):
        if a.get(col) == 0:
            yield _f(code, 1, None, url)


def seo(b, a, url):
    for col, code in (("has_title", "no_title"), ("has_description", "no_meta_description"), ("has_schema", "no_local_schema")):
        if a.get(col) == 0:
            yield _f(code, 1, None, url)


def contact_details(b, a, url):
    """Compared with the business row: the audit stored only whether they were seen, never the phone itself."""
    if a.get("phone_on_page") == 0 and b.get("phone"):
        # Severity 1: we look for the listing's number; the site may show another one, or one in an image.
        yield _f("phone_not_on_page", 1, None, url)
    place = b.get("locality") or b.get("postcode")
    if a.get("address_on_page") == 0 and place:
        yield _f("address_not_on_page", 1, place, url)


PAGE_CHECKS = (speed, viewport, https, copyright_year, expiring, technology, contact, seo, contact_details)


def not_theirs(b, a):
    """The listing's link opens a working site that never names the business, or shows no sign of being in India:
    probably someone else's site. Unknown (null) checks prove nothing. Your own verdict (site_verdicts) always wins."""
    verdict = a.get("site_verdict")
    if verdict == "not_theirs" or (verdict != "theirs" and (a.get("name_on_page") == 0 or a.get("india_on_page") == 0)):
        yield _f("website_not_theirs", 3, None, a.get("final_url") or b.get("website"),
                 "You marked it: not their website" if verdict else None)


def build(business_row, audit_row) -> list[dict]:
    """Every finding for one business, from its stored business and audit facts. Pure: no database, no network."""
    b, a = dict(business_row), dict(audit_row)
    found = list(site_class(b, a))
    if found or a.get("site_class") != "real":
        return found
    if mismatch := list(not_theirs(b, a)):
        return mismatch  # decides alone: nothing else on someone else's site is this business's problem
    url = a.get("final_url") or b.get("website")
    return [f for check in PAGE_CHECKS for f in check(b, a, url)]


RUN_COLS = ("started_at", "finished_at", "psi_score", "lcp_s", "cls", "inp_ms", "seo_score", "a11y_score",
            "best_practices_score", "field_data", "screenshot_path", "error")


def record(con, business_id: str, run: dict, actor: str = "system", log: bool = True) -> list[dict]:
    """Add an audit_runs row and its findings from the business's current audits row. Doesn't commit."""
    b = con.execute("select * from businesses where id = ?", (business_id,)).fetchone()
    a = con.execute("select a.*, v.verdict as site_verdict from audits a left join site_verdicts v on v.business_id = a.business_id "
                    "where a.business_id = ?", (business_id,)).fetchone()
    found = build(b, a)
    cur = con.execute(f"insert into audit_runs (business_id, {', '.join(RUN_COLS)}) values (?, {', '.join('?' * len(RUN_COLS))})",
                      (business_id, *(run.get(c) for c in RUN_COLS)))
    con.executemany("insert into findings (audit_run_id, code, severity, value, evidence_url, evidence_text) values (?, ?, ?, ?, ?, ?)",
                    [(cur.lastrowid, f["code"], f["severity"], f["value"], f["evidence_url"], f["evidence_text"]) for f in found])
    if log:  # codes and a count only: no email, phone or page text in events (C7)
        log_event(con, "findings_updated", business_id, actor=actor, codes=[f["code"] for f in found], count=len(found))
    return found


def refresh(con, business_id: str) -> list[dict]:
    """Rebuild this business's findings from its stored audit (e.g. after you mark whose website it is), as a new run
    copying the latest run's measurements. No network. Doesn't commit."""
    last = con.execute("select * from audit_runs where business_id = ? order by id desc limit 1", (business_id,)).fetchone()
    return record(con, business_id, {**dict(last or {}), "started_at": None}, actor="dashboard")


def backfill(con) -> int:
    """Give every audits row that has no run one, with findings from its stored columns. No network; running it
    again finds nothing to do. Returns the number of audits backfilled."""
    rows = con.execute("select * from audits a where not exists (select 1 from audit_runs r where r.business_id = a.business_id)").fetchall()
    for a in rows:
        record(con, a["business_id"], {"started_at": a["audited_at"], "finished_at": a["audited_at"], "psi_score": a["perf_score"],
                                       "lcp_s": a["lcp_s"], "cls": a["cls"], "screenshot_path": a["screenshot_path"],
                                       "error": a["fetch_error"] or a["psi_error"]}, log=False)
    if rows:
        con.commit()
    return len(rows)


def latest(con, business_id: str | None = None) -> dict[str, list[dict]]:
    """{business_id: findings of its latest run, most severe first}, for one business or all. Backfills first, so
    an audit stored before findings existed is never read as "nothing wrong"."""
    backfill(con)
    runs = "(select max(id) from audit_runs" + (" where business_id = ?)" if business_id else " group by business_id)")
    out = {}
    for r in con.execute(
        f"""select r.business_id, f.code, f.severity, f.value, f.evidence_url, f.evidence_text
            from findings f join audit_runs r on r.id = f.audit_run_id where r.id in {runs} order by f.severity desc, f.id""",
        (business_id,) if business_id else (),
    ):
        out.setdefault(r["business_id"], []).append({k: r[k] for k in r.keys() if k != "business_id"})
    return out
