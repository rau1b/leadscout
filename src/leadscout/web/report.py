"""Printable one-page audit report for a lead: /leads/<id>/report (Phase 1 Step 6). Registered by one import line
in web/app.py. Self-contained (fonts, screenshot and QR code are inline), so a saved copy prints the same."""

import base64
from datetime import datetime
from functools import cache
from pathlib import Path

import qrcode
import qrcode.image.svg
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from leadscout import config, db
from leadscout.audit import findings
from leadscout.compliance import lead_is_suppressed
from leadscout.pitch.templates import category_of, nice_category
from leadscout.web.app import app, tpl

MAX_FINDINGS = 5  # one A4 page
MIN_CHECKED = 5  # the locality line needs at least this many businesses, so it's never "1 of 1"

# What each finding means to a shop owner. The measured value, with its unit, follows the colon.
REPORT_LABELS = {
    "no_website": "No website yet: people who search for you have nothing to click",
    "social_only": "Only a social media page, no website of your own",
    "listing_only": "Only a directory listing, where your competitors appear next to you",
    "dead_google_site": "Your Google listing links to a website that no longer exists",
    "domain_dead": "Your website address has stopped working",
    "site_broken": "Your website doesn't open",
    "site_parked": "Your website shows an empty or placeholder page",
    "free_subdomain": "Your website is on a free address",
    "website_not_theirs": "The website on your listing doesn't look like yours",
    "slow_mobile_score": "Google's speed score on a phone",
    "slow_mobile_load": "Time before a phone shows your page",
    "no_mobile_viewport": "Hard to read on a phone: visitors have to pinch and zoom",
    "bad_certificate": "Security certificate problem: some phones warn visitors",
    "no_https": "Browsers mark your website \"Not secure\"",
    "old_copyright": "The footer shows an old year",
    "domain_expiring": "Your website address expires on",
    "cert_expiring": "Your security certificate expires on",
    "outdated_tech": "Built on old software",
    "site_builder": "Made with a free website builder",
    "no_whatsapp": "No WhatsApp button",
    "no_click_to_call": "No button to call you from a phone",
    "no_map": "No map showing where you are",
    "no_contact_form": "No contact or booking form",
    "no_title": "No page title, so Google shows a bare link",
    "no_meta_description": "No short description for Google to show under your name",
    "no_local_schema": "Your address and business type aren't written in a way Google reads",
    "phone_not_on_page": "Your listed phone number isn't on the website",
    "address_not_on_page": "Your area isn't mentioned on the website",
}
DATE_CODES = {"domain_expiring", "cert_expiring"}


def longdate(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%d %b %Y") if iso else ""


def items(found: list[dict]) -> list[dict]:
    """The most severe findings, in plain words with their value and unit."""
    out = []
    for f in found[:MAX_FINDINGS]:
        value = longdate(f["value"]) if f["code"] in DATE_CODES and f["value"] else f["value"]
        if f["code"] in ("site_broken", "listing_only", "social_only", "dead_google_site", "free_subdomain"):
            value = None  # an error code or a host name means nothing to a shop owner
        if value:
            value += findings.UNITS.get(f["code"], "")
        out.append({"severity": f["severity"], "label": REPORT_LABELS.get(f["code"], findings.LABELS.get(f["code"], f["code"])),
                    "value": value})
    return out


def screenshot_uri(rel: str | None) -> str | None:
    """The "before" screenshot (contract C2) as a data URI, only from data/screenshots; anything else is refused."""
    if not rel:
        return None
    folder = (config.data_dir() / "screenshots").resolve()
    p = (config.data_dir() / rel).resolve()
    if not p.is_relative_to(folder) or not p.is_file():
        return None
    return "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()


def locality(con, b) -> dict | None:
    """{"working", "checked", "kind", "place"} for this business's category in its locality, counted from our own
    audits. None below MIN_CHECKED. Never names another business."""
    cat = category_of(dict(b))
    col, place = ("locality", b["locality"]) if b["locality"] else ("city", b["city"])
    if not cat or not place:
        return None
    checked, working = con.execute(
        f"""select count(*), coalesce(sum(a.site_class = 'real'), 0) from businesses x join audits a on a.business_id = x.id
            where coalesce(nullif(x.basic_category, ''), x.category) = ? and lower(x.{col}) = lower(?)""",
        (cat, place),
    ).fetchone()
    if checked < MIN_CHECKED:
        return None
    return {"working": working, "checked": checked, "kind": nice_category(cat), "place": place}


def qr_target(con, business_id: str, cfg) -> tuple[str, str] | None:
    """(url, label): the lead's live demo (contract C1), else the studio portfolio, else None."""
    if con.execute("select 1 from sqlite_master where type = 'table' and name = 'demos'").fetchone():
        demo = con.execute("select url from demos where business_id = ? and url is not null and expires_at > ? order by built_at desc",
                           (business_id, db.now())).fetchone()
        if demo:
            return demo["url"], "Your concept website"
    portfolio = cfg.sender.get("portfolio")
    return (portfolio, "Our work") if portfolio else None


def qr_svg(url: str) -> str:
    return qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=0).to_string(encoding="unicode")


@cache
def fonts() -> dict[str, str]:
    d = Path(__file__).parent / "static" / "fonts"
    return {w: base64.b64encode((d / f"mukta-{w}.woff2").read_bytes()).decode() for w in ("400", "600")}


def facts(con, business_id: str) -> dict:
    """Everything the report shows. 404 for unknown, forgotten, suppressed or unaudited leads."""
    b = con.execute("select * from businesses where id = ?", (business_id,)).fetchone()
    if b is None or lead_is_suppressed(con, business_id):
        raise HTTPException(404, "No report for this lead")
    findings.backfill(con)  # an audit from before findings existed gets its run first
    run = con.execute("select * from audit_runs where business_id = ? order by id desc limit 1", (business_id,)).fetchone()
    if run is None:
        raise HTTPException(404, "No report for this lead")  # never audited: nothing measured to report
    a = con.execute("select site_class, screenshot_path from audits where business_id = ?", (business_id,)).fetchone()
    found = findings.latest(con, business_id).get(business_id, [])
    if any(f["code"] == "website_not_theirs" for f in found):
        raise HTTPException(404, "The listing's website doesn't look like theirs: check it by hand first")
    cfg = config.load()
    return {
        "b": b, "run": run, "checked_on": longdate(run["finished_at"] or run["started_at"]), "items": items(found),
        "site_class": a["site_class"],
        "screenshot": screenshot_uri(a["screenshot_path"]), "locality": locality(con, b), "qr": qr_target(con, business_id, cfg),
        "sender": cfg.sender, "not_ready": config.sender_problem(cfg),  # never print a report signed with placeholders
    }


tpl.env.globals["report_allowed"] = lambda business_id: not lead_is_suppressed(db.connect(), business_id)


def sheet(con, business_id: str) -> dict:
    """Everything _report_sheet.html needs for one lead, QR drawing included. 404 as facts()."""
    f = facts(con, business_id)
    qr = f["qr"]
    return {**f, "qr_svg": qr_svg(qr[0]) if qr else None, "qr_label": qr[1] if qr else None}


@app.get("/leads/{lead_id}/report", response_class=HTMLResponse)
def report(request: Request, lead_id: str):
    return tpl.TemplateResponse(request, "report.html", {**sheet(db.connect(), lead_id), "fonts": fonts()})
