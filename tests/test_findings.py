"""Findings engine (Phase 1 Step 4). Offline: nothing here touches the network."""

import base64
import itertools
import json
import random
from datetime import date, timedelta

import httpx
import pytest
import respx

from leadscout import audit, config, db, scoring
from leadscout.audit import findings, pagespeed, screenshots
from leadscout.audit.site import check_html, is_outdated

YEAR = date.today().year
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"  # a tiny (empty) JPEG
SHOT = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()
BUSINESS = {"name": "Smile Dental", "phone": "+919848012345", "locality": "Panaji", "postcode": "403001",
            "website": "https://smile.in"}

GOOD = f"""<html><head><title>Smile Dental, Panaji</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="Dentist in Panaji">
<script type="application/ld+json">{{"@context": "https://schema.org", "@graph": [{{"@type": ["Dentist"]}}]}}</script></head>
<body><p>Smile Dental, 18th June Road, Panaji 403001. Call 98480 12345.</p>
<a href="https://wa.me/919848012345">WhatsApp</a> <a href="tel:+919848012345">Call</a>
<iframe src="https://www.google.com/maps/embed?pb=1"></iframe><form><input name="q"></form>
<footer>© {YEAR} Smile Dental</footer></body></html>"""

BAD = """<html><head><meta name="generator" content="WordPress 4.9.8">
<script src="/js/jquery-1.12.4.min.js"></script></head>
<body><p>Welcome to our clinic. We look after your teeth with care, every day of the week.</p>
<footer>Copyright 2019. Write to info@smile.in.</footer></body></html>"""


def _audit(html, **facts):
    page = check_html(html, BUSINESS)
    page.pop("emails"), page.pop("parked")
    return {"site_class": "real", "final_url": "https://smile.in/", "https": 1, "perf_score": 92, "lcp_s": 1.8,
            "tech": "Hand-made", **page, **facts}


def codes(found):
    return {f["code"] for f in found}


# ---- every check, from fixture HTML ----------------------------------------------------------

def test_a_good_page_has_no_findings():
    assert findings.build(BUSINESS, _audit(GOOD, cert_expires=f"{YEAR + 2}-01-01", domain_expires=f"{YEAR + 2}-01-01")) == []


def test_a_bad_page_has_every_page_finding():
    soon = (date.today() + timedelta(days=10)).isoformat()
    a = _audit(BAD, https=0, perf_score=31, lcp_s=7.8, domain_expires=soon, cert_expires=soon,
               tech="WordPress, jQuery 1.12", cms_version="4.9.8")
    found = findings.build(BUSINESS, a)
    assert codes(found) == {
        "slow_mobile_score", "slow_mobile_load", "no_mobile_viewport", "no_https", "old_copyright", "domain_expiring",
        "cert_expiring", "outdated_tech", "no_whatsapp", "no_click_to_call", "no_map", "no_contact_form", "no_title",
        "no_meta_description", "no_local_schema", "phone_not_on_page", "address_not_on_page",
    }
    by = {f["code"]: f for f in found}
    assert (by["slow_mobile_score"]["value"], by["slow_mobile_score"]["severity"]) == ("31", 2)
    assert by["slow_mobile_load"]["value"] == "7.8" and by["no_mobile_viewport"]["severity"] == 3
    assert by["old_copyright"]["value"] == "2019" and by["old_copyright"]["evidence_text"] == "© 2019"
    assert by["outdated_tech"]["value"] == "WordPress 4.9.8, jQuery 1.12"
    assert by["address_not_on_page"]["value"] == "Panaji"
    assert by["phone_not_on_page"]["severity"] == 1 and findings.LABELS["phone_not_on_page"] == "Listed phone number not found on the site"
    assert all(f["evidence_url"] == "https://smile.in/" for f in found)
    assert "9848012345" not in json.dumps(found) and "@" not in json.dumps(found)  # never the phone or an email


def test_phone_and_locality_seen_on_any_crawled_page_count():
    page = check_html("<p>Call +91 98480-12345, Panaji</p>", BUSINESS)
    assert page["phone_on_page"] == 1 and page["address_on_page"] == 1
    assert check_html("<p>Nothing</p>")["phone_on_page"] is None  # no business details: unknown, not "missing"


@pytest.mark.parametrize("facts,code,severity", [
    ({"site_class": "none"}, "no_website", 3),
    ({"site_class": "social_only"}, "social_only", 3),
    ({"site_class": "directory_only"}, "listing_only", 3),
    ({"site_class": "dead_google_site"}, "dead_google_site", 3),
    ({"site_class": "free_subdomain"}, "free_subdomain", 2),
    ({"site_class": "broken", "fetch_error": "dns"}, "domain_dead", 3),
    ({"site_class": "broken", "fetch_error": "HTTP 500"}, "site_broken", 3),
    ({"site_class": "broken"}, "site_parked", 3),
])
def test_site_class_is_the_only_finding(facts, code, severity):
    assert [(f["code"], f["severity"]) for f in findings.build(BUSINESS, {"viewport": 0, **facts})] == [(code, severity)]


def test_certificate_and_builder_findings():
    a = _audit(GOOD, https=0, fetch_error="bad_certificate", tech="Wix")
    assert codes(findings.build(BUSINESS, a)) == {"bad_certificate", "site_builder"}


def test_every_code_has_a_label():
    made = set()
    soon = (date.today() + timedelta(days=10)).isoformat()
    made |= codes(findings.build(BUSINESS, _audit(BAD, https=0, perf_score=31, lcp_s=7.8, domain_expires=soon, cert_expires=soon,
                                                  cms_version="4.9")))
    made |= codes(findings.build(BUSINESS, _audit(GOOD, https=0, fetch_error="bad_certificate", tech="Wix")))
    for c in ("none", "social_only", "directory_only", "dead_google_site", "free_subdomain"):
        made |= codes(findings.build(BUSINESS, {"site_class": c}))
    for err in ("dns", "HTTP 500", None):
        made |= codes(findings.build(BUSINESS, {"site_class": "broken", "fetch_error": err}))
    assert made == set(findings.LABELS)


def test_evidence_never_holds_an_email_or_phone():
    assert findings.scrub("Mail a@b.in or call +91 98480 12345 now " + "x" * 300) == "Mail … or call … now " + "x" * 179


# ---- PageSpeed: four categories, field data, screenshot ---------------------------------------

PSI_JSON = {
    "loadingExperience": {"metrics": {
        "LARGEST_CONTENTFUL_PAINT_MS": {"percentile": 5200},
        "CUMULATIVE_LAYOUT_SHIFT_SCORE": {"percentile": 12},
        "INTERACTION_TO_NEXT_PAINT": {"percentile": 340},
    }},
    "lighthouseResult": {
        "categories": {"performance": {"score": 0.31}, "seo": {"score": 0.82}, "accessibility": {"score": 0.67},
                       "best-practices": {"score": 0.75}},
        "audits": {
            "largest-contentful-paint": {"numericValue": 7800}, "total-blocking-time": {"numericValue": 950.4},
            "cumulative-layout-shift": {"numericValue": 0.25},
            "final-screenshot": {"details": {"type": "screenshot", "data": SHOT}},
        },
    },
}


def test_psi_reads_four_categories_field_data_and_inp():
    import asyncio

    async def go():
        async with httpx.AsyncClient() as c:
            return await pagespeed.run(c, "https://smile.in/", "k")

    with respx.mock:
        route = respx.get(pagespeed.PSI).mock(return_value=httpx.Response(200, json=PSI_JSON))
        r = asyncio.run(go())
    assert route.calls[0].request.url.params.get_list("category") == ["PERFORMANCE", "SEO", "ACCESSIBILITY", "BEST_PRACTICES"]
    assert (r["perf_score"], r["seo_score"], r["a11y_score"], r["best_practices_score"]) == (31, 82, 67, 75)
    assert (r["lcp_s"], r["cls"], r["inp_ms"], r["field_data"], r["tbt_ms"]) == (5.2, 0.12, 340, 1, 950)
    assert r["screenshot"] == SHOT

    lab = pagespeed.parse({**PSI_JSON, "loadingExperience": {}})
    assert (lab["lcp_s"], lab["cls"], lab["inp_ms"], lab["field_data"]) == (7.8, 0.25, None, 0)


@pytest.fixture
def con(tmp_path):
    return db.connect(tmp_path / "t.db")


def _business(con, bid, fetched_at="2026-11-20", **cols):
    row = {"id": bid, "source": "csv", "name": f"Biz {bid}", "fetched_at": fetched_at, **cols}
    con.execute(f"insert into businesses ({', '.join(row)}) values ({', '.join('?' * len(row))})", tuple(row.values()))


def test_screenshot_saved_under_a_windows_safe_name(con, tmp_path):
    _business(con, "csv:1a2b3c", phone="+919848012345")
    audit.save(con, "csv:1a2b3c", {"site_class": "real", "final_url": "https://smile.in/", "https": 1, "perf_score": 31,
                                   "screenshot": SHOT})
    con.commit()
    path = con.execute("select screenshot_path from audits").fetchone()[0]
    assert path == "screenshots/" + screenshots.file_name("csv:1a2b3c") and ":" not in path and "\\" not in path
    assert (tmp_path / path).read_bytes() == JPEG
    run = con.execute("select psi_score, screenshot_path from audit_runs").fetchone()
    assert tuple(run) == (31, path)


def test_reaudit_without_screenshot_deletes_the_old_one(con, tmp_path):
    _business(con, "csv:1a2b3c")
    audit.save(con, "csv:1a2b3c", {"site_class": "real", "final_url": "https://smile.in/", "screenshot": SHOT})
    shot = tmp_path / con.execute("select screenshot_path from audits").fetchone()[0]
    assert shot.exists()
    audit.save(con, "csv:1a2b3c", {"site_class": "broken", "fetch_error": "dns"})
    assert not shot.exists() and con.execute("select screenshot_path from audits").fetchone()[0] is None


def test_retry_pagespeed_saves_screenshot_and_refreshes_findings(con, tmp_path):
    _business(con, "b1")
    audit.save(con, "b1", {"site_class": "real", "final_url": "https://smile.in/", "https": 1, "viewport": 1})
    con.commit()
    assert findings.latest(con, "b1") == {}
    with respx.mock:
        respx.get(pagespeed.PSI).mock(return_value=httpx.Response(200, json=PSI_JSON))
        assert audit.retry_pagespeed(con, "k") == 1
    a = con.execute("select perf_score, screenshot_path from audits").fetchone()
    assert a["perf_score"] == 31 and (tmp_path / a["screenshot_path"]).exists()
    assert codes(findings.latest(con, "b1")["b1"]) == {"slow_mobile_score", "slow_mobile_load"}
    assert con.execute("select count(*) from audit_runs").fetchone()[0] == 2


# ---- runner events, backfill -------------------------------------------------------------------

def test_events_hold_no_email_or_phone(con):
    _business(con, "b1", phone="+919848012345", emails='["owner@smile.in"]', locality="Panaji")
    audit.save(con, "b1", {**_audit(BAD), "found_emails": {"info@smile.in"}})
    con.commit()
    events = dict(con.execute("select type, data_json from events").fetchall())
    assert set(events) == {"audit_done", "findings_updated"}
    data = json.loads(events["findings_updated"])
    assert data["count"] == len(data["codes"]) > 0 and "phone_not_on_page" in data["codes"]
    blob = json.dumps(events)
    assert "@" not in blob and "9848012345" not in blob and "Welcome" not in blob


def test_backfill_covers_old_audits_and_is_idempotent(con):
    for i, (cls, extra) in enumerate([("none", {}), ("real", {"perf_score": 31, "viewport": 0}), ("real", {"perf_score": 95, "https": 1})]):
        _business(con, f"b{i}")
        cols = {"business_id": f"b{i}", "site_class": cls, "audited_at": "2026-11-01", **extra}
        con.execute(f"insert into audits ({', '.join(cols)}) values ({', '.join('?' * len(cols))})", tuple(cols.values()))
    con.commit()
    assert findings.backfill(con) == 3
    counts = [con.execute(f"select count(*) from {t}").fetchone()[0] for t in ("audit_runs", "findings")]
    assert counts == [3, 4]  # no_website; slow score + no viewport + no https; nothing for the good site
    assert findings.backfill(con) == 0
    assert [con.execute(f"select count(*) from {t}").fetchone()[0] for t in ("audit_runs", "findings")] == counts
    latest = findings.latest(con)
    assert codes(latest["b1"]) == {"slow_mobile_score", "no_mobile_viewport", "no_https"} and "b2" not in latest
    assert con.execute("select started_at from audit_runs where business_id = 'b0'").fetchone()[0] == "2026-11-01"


def test_backfill_command(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from leadscout.cli import app

    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    c = db.connect()
    _business(c, "b1")
    c.execute("insert into audits (business_id, site_class, audited_at) values ('b1', 'none', 'x')")
    c.commit()
    out = CliRunner().invoke(app, ["findings", "backfill"])
    assert out.exit_code == 0 and "Backfilled 1 audits." in out.output


# ---- forget, purge, restore remove findings and screenshots ----------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    return db.connect()


def _audited(con, bid, **cols):
    _business(con, bid, **cols)
    audit.save(con, bid, {"site_class": "real", "final_url": "https://x.in/", "perf_score": 31, "screenshot": SHOT})
    con.execute("insert into leads (business_id, score, status, updated_at) values (?, 70, 'new', 'x')", (bid,))
    con.commit()
    return screenshots.folder(con) / screenshots.file_name(bid)


def test_forget_removes_findings_and_screenshot(home):
    from leadscout.compliance import forget

    gone, kept = _audited(home, "csv:gone", phone="+919848012345"), _audited(home, "keep", phone="+919000000001")
    assert gone.exists() and kept.exists()
    assert forget(home, "+91 98480 12345")[0] == 1
    assert not gone.exists() and kept.exists()
    left = {r[0] for r in home.execute("select business_id from audit_runs")}
    assert left == {"keep"} and home.execute("select count(*) from findings").fetchone()[0] == len(findings.latest(home)["keep"])


def test_purge_removes_findings_and_screenshot(home):
    from leadscout.compliance import purge_stale

    old = _audited(home, "old", fetched_at="2020-01-01")
    new = _audited(home, "new", fetched_at="2099-01-01")
    assert purge_stale(home, 90) == 1
    assert not old.exists() and new.exists()
    assert home.execute("select count(*) from audit_runs").fetchone()[0] == 1


def test_restore_leaves_no_orphan_screenshots(home):
    from leadscout import backups

    copy = backups.backup_now(home, db.default_path(), "test")  # holds no businesses
    shot = _audited(home, "later")
    home.close()
    backups.restore(db.default_path(), copy)
    assert not shot.exists()


# ---- pitches cite only findings ----------------------------------------------------------------

def test_pitch_citing_a_number_not_in_findings_is_rejected(con):
    from leadscout.pitch.jobs import unmeasured_numbers

    _business(con, "b1")
    audit.save(con, "b1", {"site_class": "real", "final_url": "https://smile.in/", "https": 1, "perf_score": 31, "lcp_s": 7.8,
                           "tbt_ms": 950, "status_code": 200})
    con.execute("insert into leads (business_id, score, status, updated_at) values ('b1', 70, 'new', 'x')")
    con.commit()
    cfg = config.load()
    ok = {"subject": "Your site takes 7.8s", "body": "It scores 31/100 on Google's test."}
    assert unmeasured_numbers(con, cfg, "b1", ok) == []
    assert unmeasured_numbers(con, cfg, "b1", {"subject": "Hi", "body": "Blocked for 950 ms, HTTP 200."}) == ["200", "950"]


# ---- scores are the same as before findings ----------------------------------------------------

def legacy_site_need(a) -> tuple[int, list[str]]:
    """scoring.site_need as it was before findings (commit adde248), kept here as the reference."""
    if a["site_class"] in LEGACY_NEED:
        pts, why = LEGACY_NEED[a["site_class"]]
        if a["site_class"] == "broken" and a["fetch_error"] == "dns":
            pts, why = 60, "Website domain no longer works (likely expired)"
        return pts, [why]
    pts, why = 0, []
    if a["perf_score"] is not None and a["perf_score"] < 50:
        pts += 30
        why.append(f"PageSpeed mobile score {a['perf_score']}/100")
    elif a["perf_score"] is not None and a["perf_score"] < 70:
        pts += 15
        why.append(f"PageSpeed mobile score {a['perf_score']}/100")
    if a["lcp_s"] and a["lcp_s"] > 4:
        pts += 10
        why.append(f"Main content takes {a['lcp_s']}s to load on mobile")
    if a["fetch_error"] == "bad_certificate":
        pts += 20
        why.append("Security certificate has a problem (some browsers and phones may warn visitors)")
    elif not a["https"]:
        pts += 15
        why.append("No HTTPS (browsers show 'Not secure')")
    if a["viewport"] == 0:
        pts += 20
        why.append("Not built for mobile screens")
    if is_outdated(a["copyright_year"]):
        pts += 10
        why.append(f"Footer still says © {a['copyright_year']}")
    if a["has_whatsapp"] == 0:
        pts += 5
        why.append("No WhatsApp chat button")
    if a["has_tel"] == 0:
        pts += 5
        why.append("No tap-to-call button")
    return min(pts, 70), why


LEGACY_NEED = {
    "none": (60, "No website at all"),
    "dead_google_site": (60, "Google listing links to a dead business.site page"),
    "social_only": (55, "Only a social media page, no website"),
    "directory_only": (50, "Only a directory listing (Justdial etc.), no website"),
    "broken": (50, "Website is broken, parked or not loading"),
    "free_subdomain": (40, "Website is on a free subdomain"),
}


def test_scores_are_unchanged_on_a_seeded_database(con, monkeypatch):
    rng = random.Random(4)
    real = list(itertools.product((None, 31, 55, 90), (None, 3.1, 7.8), (0, 1), (None, "bad_certificate", "blocked (403)"),
                                  (None, 0, 1), (None, 2019, YEAR), (None, 0, 1), (None, 0, 1)))
    rows = [("real", *facts) for facts in rng.sample(real, 250)]
    rows += [(c, None, None, None, e, None, None, None, None) for c, e in
             [("none", None), ("social_only", None), ("directory_only", None), ("dead_google_site", None), ("free_subdomain", None),
              ("broken", "dns"), ("broken", "HTTP 500"), ("broken", None)]]
    cols = ("site_class", "perf_score", "lcp_s", "https", "fetch_error", "viewport", "copyright_year", "has_whatsapp", "has_tel")
    for i, r in enumerate(rows):
        _business(con, f"b{i}", website=f"https://site{i}.in", category="dentist", lat=15 + i / 100, lon=73.8)
        con.execute(f"insert into audits (business_id, audited_at, {', '.join(cols)}) values (?, 'x', {', '.join('?' * len(cols))})",
                    (f"b{i}", *r))
    con.commit()
    cfg = config.load()

    latest = findings.latest(con)
    for a in con.execute("select * from audits"):
        assert scoring.site_need(a, latest.get(a["business_id"], [])) == legacy_site_need(a), dict(a)

    scoring.score_all(con, cfg)
    after = con.execute("select business_id, score, reasons, status from leads order by business_id").fetchall()
    monkeypatch.setattr(scoring, "site_need", lambda a, found=None: legacy_site_need(a))
    scoring.score_all(con, cfg)
    before = con.execute("select business_id, score, reasons, status from leads order by business_id").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before] and len(after) == len(rows)


def test_lead_page_shows_the_findings_panel(home):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    _audited(home, "csv:a1")
    page = TestClient(app, base_url="http://127.0.0.1:8000").get("/leads/csv:a1").text
    assert '<section class="findings">' in page and "Low mobile speed score: <strong>31/100</strong>" in page
    assert '<span class="sev">Problem</span>' in page and 'href="https://x.in/"' in page
