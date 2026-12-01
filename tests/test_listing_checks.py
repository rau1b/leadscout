"""Never treat a website that isn't the business's own as theirs: listing sites, chains by name, and sites that don't
name the business. Offline: nothing touches the network."""

import json
import tomllib
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from leadscout import audit, config, db, scoring
from leadscout.audit import findings
from leadscout.audit.classify import classify_static
from leadscout.audit.site import check_html
from leadscout.pitch import templates

NEW_LISTING_SITES = ("pinterest.com", "yahoo.com", "bing.com", "oyorooms.com", "treebo.com", "fabhotels.com", "goibibo.com",
                     "agoda.com", "airbnb.com", "airbnb.co.in", "expedia.com", "hotels.com", "magicpin.in", "eazydiner.com",
                     "dineout.co.in")
CHAINS = config.DEFAULT_CHAIN_NAMES


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    return db.connect()


def _cfg():
    with open(Path(__file__).resolve().parents[1] / "config.example.toml", "rb") as f:
        return config.Config(tomllib.load(f))


def _business(con, bid, name="Al Akbar Restaurant", website="https://alakbar.in", **cols):
    row = {"id": bid, "source": "overture", "name": name, "website": website, "locality": "Mapusa",
           "phone": f"+9198220{abs(hash(bid)) % 100000:05d}", "category": "restaurant", "fetched_at": "2026-11-20", **cols}
    con.execute(f"insert into businesses ({', '.join(row)}) values ({', '.join('?' * len(row))})", tuple(row.values()))


# ---- listing, booking and search sites --------------------------------------------------------------

@pytest.mark.parametrize("site", NEW_LISTING_SITES)
def test_new_listing_sites_are_listings(site):
    assert classify_static(f"https://www.{site}/hotel/goa/al-akbar") == "directory_only"


def test_a_short_link_landing_on_google_search_is_a_listing(con):
    _business(con, "a", website="https://bit.ly/alakbar")
    con.commit()
    with respx.mock:
        respx.get("https://bit.ly/alakbar").mock(return_value=httpx.Response(301, headers={"location": "https://www.google.com/search?q=al+akbar"}))
        respx.get(url__startswith="https://www.google.com/search").mock(return_value=httpx.Response(
            200, html="<html><head><title>al akbar - Google Search</title></head><body>" + "Results for Al Akbar Mapusa. " * 10 + "</body></html>"))
        audit.audit_pending(con, run_psi=False)
    a = con.execute("select site_class, final_url, found_emails from audits").fetchone()
    assert a["site_class"] == "directory_only" and a["final_url"].startswith("https://www.google.com/search")
    assert [f["code"] for f in findings.latest(con, "a")["a"]] == ["listing_only"]


# ---- chains by name ----------------------------------------------------------------------------------

@pytest.mark.parametrize("name,chain", [
    ("Domino's Pizza", "domino"), ("Dominos Pizza Mapusa", "domino"), ("DOMINOS", "domino"),
    ("Pizza Hut", "pizza hut"), ("McDonald's Family Restaurant", "mcdonald"), ("Haldiram’s", "haldiram"),
    ("FabHotel Prime Sea View", "fabhotels"), ("OYO 11850 Lemonmint Svelton Manor", "oyo"),
    ("Barbeque Bay Restaurant at Club Mahindra Resort", "club mahindra"), ("Subway Mapusa", "subway"),
    ("Subway Road Cafe", None),  # a street named after it, not the chain
    ("Oyonia Guest House", None), ("Kfcorner Bites", None), ("Smile Dental", None),  # whole words only
])
def test_chain_names_match_whole_words(name, chain):
    assert scoring.chain_in_name(name, CHAINS) == chain


def test_chain_names_are_excluded_like_a_brand(con):
    _business(con, "dom", name="Dominos Pizza Mapusa", website=None)
    _business(con, "cafe", name="Subway Road Cafe", website=None)
    for bid in ("dom", "cafe"):
        con.execute("insert into audits (business_id, site_class, audited_at) values (?, 'none', 'x')", (bid,))
    con.commit()
    scoring.score_all(con, _cfg())
    reasons = {r[0]: json.loads(r[1]) for r in con.execute("select business_id, reasons from leads")}
    assert reasons["dom"] == ["Brand/chain (domino)"] and reasons["cafe"][0] == "No website at all"


def test_missing_chain_names_key_uses_the_defaults():
    raw = {"scoring": {"min_score": 40, "high_value": [], "excluded": []}}
    assert config.Config(raw).scoring["chain_names"] == CHAINS
    raw["scoring"]["chain_names"] = ["sai"]
    assert config.Config(raw).scoring["chain_names"] == ["sai"]
    assert _cfg().scoring["chain_names"] == CHAINS  # the example file lists the same defaults


# ---- name on the page ------------------------------------------------------------------------------

BIZ = {"name": "Al Akbar Restaurant", "locality": "Mapusa", "phone": "+919822012345"}
# Twenty-odd neutral words, so a fixture is a real page and not "too empty to judge" (site.MIN_WORDS).
FILL = "<p>Open every day from morning until late in the evening with friendly service, warm welcome, good music and a quiet table for everyone who visits us.</p>"


def test_name_on_page():
    assert check_html("<html><head><title>Al Akbar | Mapusa</title></head><body>Hi</body></html>" + FILL, BIZ)["name_on_page"] == 1
    assert check_html("<p>Welcome to AL-AKBAR, the best biryani</p>" + FILL, BIZ)["name_on_page"] == 1
    # Only generic words and the locality match: that proves nothing.
    assert check_html("<p>The best restaurant in Mapusa, Goa</p>" + FILL, BIZ)["name_on_page"] == 0
    assert check_html("<p>Akbarpur Travels</p>" + FILL, BIZ)["name_on_page"] == 0  # whole words, not parts
    assert check_html("<p>Anything</p>" + FILL, {"name": "The Goa Restaurant & Bar", "locality": "Mapusa"})["name_on_page"] is None
    assert check_html("<p>Anything</p>" + FILL, {"name": "Mapusa Bakery", "locality": "Mapusa"})["name_on_page"] is None
    assert check_html("<p>Anything</p>" + FILL)["name_on_page"] is None


# ---- website_not_theirs ------------------------------------------------------------------------------

REAL = {"site_class": "real", "final_url": "https://hotel-chain.example/", "https": 1, "viewport": 1, "perf_score": 31}


@pytest.mark.parametrize("signals,flagged", [
    ({"name_on_page": 0, "india_on_page": 1}, True),
    ({"name_on_page": 1, "india_on_page": 0}, True),
    ({"name_on_page": 1, "india_on_page": 1, "phone_on_page": 0, "address_on_page": 0}, False),  # minor findings only
    ({"name_on_page": None, "india_on_page": None}, False),  # not checked yet: nothing changes
    ({"name_on_page": None, "india_on_page": 1}, False),
])
def test_website_not_theirs(signals, flagged):
    found = findings.build(BIZ, {**REAL, **signals})
    if flagged:
        assert [(f["code"], f["severity"]) for f in found] == [("website_not_theirs", 3)]
        assert findings.LABELS["website_not_theirs"] == "Listing's website doesn't look like theirs: check by hand"
    else:
        assert "website_not_theirs" not in {f["code"] for f in found} and "slow_mobile_score" in {f["code"] for f in found}


def test_website_not_theirs_is_never_pitched_scored_or_printed(con):
    _business(con, "a")
    _business(con, "b", name="Hotel Ruby Mapusa", website="https://ruby.in")
    audit.save(con, "a", {**REAL, "name_on_page": 0})
    audit.save(con, "b", {**REAL, "viewport": 0, "name_on_page": None})  # not checked yet: pitched as before
    con.commit()
    cfg = _cfg()
    scoring.score_all(con, cfg)
    leads = {r[0]: (r[1], r[2], json.loads(r[3])) for r in con.execute("select business_id, score, status, reasons from leads")}
    assert leads["a"] == (0, "excluded", ["Listing's website doesn't look like theirs: check by hand"])
    assert leads["b"][1] == "new"

    facts = {**BIZ, **REAL, "name_on_page": 0, "category": "restaurant", "website": "https://alakbar.in"}
    with pytest.raises(ValueError):
        templates.problem(facts)
    assert not templates.has_measured_problem(facts)

    from leadscout.web.app import app

    client = TestClient(app, base_url="http://127.0.0.1:8000")
    assert client.get("/leads/a/report").status_code == 404
    assert client.get("/leads/b/report").status_code == 200


# ---- audit --recheck --------------------------------------------------------------------------------

def test_recheck_fills_new_checks_and_keeps_pagespeed(con, monkeypatch):
    _business(con, "scored")
    _business(con, "unscored", name="Hotel Ruby", website="https://ruby.in")
    _business(con, "nosite", name="Cafe Nil", website=None)
    audit.save(con, "scored", {"site_class": "real", "final_url": "https://alakbar.in/", "perf_score": 31, "lcp_s": 7.8})
    audit.save(con, "unscored", {"site_class": "real", "final_url": "https://ruby.in/"})
    audit.save(con, "nosite", {"site_class": "none"})
    con.commit()

    seen, psi = [], []

    async def site(client, url, business=None):
        seen.append(business["name"])
        return {"site_class": "real", "final_url": url, "https": 1, "name_on_page": 1}

    async def pagespeed(client, url, key="", con=None):
        psi.append(url)
        return {"perf_score": 88, "psi_error": None}

    monkeypatch.setattr(audit, "audit_site", site)
    monkeypatch.setattr(audit.pagespeed, "run", pagespeed)
    assert audit.recheck(con) == 2
    assert sorted(seen) == ["Al Akbar Restaurant", "Hotel Ruby"] and psi == ["https://ruby.in"]  # PageSpeed only where unscored
    got = {r[0]: tuple(r)[1:] for r in con.execute("select business_id, name_on_page, perf_score, lcp_s from audits")}
    assert got["scored"] == (1, 31, 7.8) and got["unscored"] == (1, 88, None) and got["nosite"] == (None, None, None)


# ---- the real cases from the Goa run (PR #22 follow-up) -------------------------------------------------

def _verdict(name, locality, url, html, **biz):
    page = check_html(html + FILL, {"name": name, "locality": locality, **biz}, url)
    audit_row = {**REAL, "final_url": url, "name_on_page": page["name_on_page"], "india_on_page": page["india_on_page"]}
    return "not theirs" if "website_not_theirs" in {f["code"] for f in findings.build({"name": name}, audit_row)} else "theirs"


@pytest.mark.parametrize("name,locality,url,html,expected", [
    # The name is only in the domain, or written as one word; India shows on the page or in the domain.
    ("Andrade's Dental Care - Orthodontic and Dental Multispeciality", "Panaji", "https://www.andradesdental.com/",
     "<title>Home</title><p>Smile makeovers and braces. Visit us in Panjim, Goa.</p>", "theirs"),
    ("Al Akbar Restaurant", "Salcete", "http://www.alakbar.in/", "<title>AlAkbar</title><p>Biryani and kebabs</p>", "theirs"),
    ("Navtara Veg Restaurant", "Bardez", "https://navtara.in/", "<title>Navtara | Pure Veg</title><p>Menu</p>", "theirs"),
    ("Caju Grove - The Big Yellow Goan House - Double Room", "Bardez", "https://cajugrove.in/",
     "<title>CajuGrove</title><p>Rooms in Assagao</p>", "theirs"),
    # Someone else's site.
    ("AJ Restaurant", "Margao", "https://togel288ning.com/", "<title>Togel288</title><p>Situs togel online terpercaya</p>",
     "not theirs"),
    ("Annapurna Restaurant", "Bardez", "https://annapurnaoakland.com/",
     "<title>Annapurna Indian Cuisine</title><p>Annapurna, 1234 Broadway, Oakland, CA 94612. (510) 555-0100</p>", "not theirs"),
    ("Royal Foods Mapusa", "Bardez", "https://www.royalfoods.co.uk/",
     "<title>Royal Foods Ltd</title><p>Wholesale foods, Manchester M1 2AB. +44 161 496 0000</p>", "not theirs"),
])
def test_real_cases(name, locality, url, html, expected):
    assert _verdict(name, locality, url, html) == expected


def test_name_matching_details():
    biz = {"name": "Andrade's Dental Care", "locality": "Panaji"}
    for text in ("Andrades clinic", "Dr Andrade, dentist", "ANDRADE'S"):
        assert check_html(f"<p>{text}</p>" + FILL, biz)["name_on_page"] == 1, text
    assert check_html("<p>Dentist</p>" + FILL, biz, "https://smile.in/")["name_on_page"] == 0
    assert check_html("<p>Dentist</p>" + FILL, {"name": "Navtara Veg Restaurant"}, "https://www.navtara.in/")["name_on_page"] == 1
    assert check_html("<p>x</p>" + FILL, {"name": "Joy Cafe"}, "https://joyful-stays.com/")["name_on_page"] == 0  # 3-letter words: page only


@pytest.mark.parametrize("html,url,biz,india", [
    ("<p>Best stays in India</p>", "https://x.com/", {}, 1),
    ("<p>Near Calangute beach, Goa</p>", "https://x.com/", {}, 1),
    ("<p>Near the market, Mapusa</p>", "https://x.com/", {"city": "Mapusa"}, 1),
    ("<p>Off Feira Alta</p>", "https://x.com/", {"area": "Feira Alta, Mapusa"}, 1),
    ("<p>Call +91 832 2250000</p>", "https://x.com/", {}, 1),
    ('<a href="tel:9822012345">Call</a>', "https://x.com/", {}, 1),
    ("<p>PIN 403507</p>", "https://x.com/", {"postcode": "403507"}, 1),
    ("<p>PIN 403521</p>", "https://x.com/", {"postcode": "403507"}, 1),  # same first 3 digits
    ("<p>Price 129792</p>", "https://x.com/", {"postcode": "403507"}, 0),  # a 6-digit price isn't their pincode
    ("<p>PIN 403507</p>", "https://x.com/", {}, 0),  # no postcode to compare with
    ("<p>Nothing here</p>", "https://andaluziagoa.com/", {}, 1),
    ("<p>Nothing here</p>", "https://indiabites.com/", {}, 1),
    ("<p>Nothing here</p>", "https://x.co.in/", {}, 1),
    ("<p>Nothing here</p>", "https://x.com/", {}, 0),
])
def test_india_signs(html, url, biz, india):
    assert check_html(html + FILL, biz, url)["india_on_page"] == india


# ---- last round: near-empty pages, landmarks, pincodes, for-sale pages, cards, your own verdict ----------

JS_SHELL = '<html><head><title>Andaluzia</title></head><body><div id="root"></div><script src="/app.js"></script></body></html>'


def test_near_empty_page_says_nothing_about_whose_site():
    page = check_html(JS_SHELL, {"name": "Andaluzia Homestay Goa", "locality": "Bardez"}, "https://andaluziagoa.com/")
    assert page["name_on_page"] is None and page["india_on_page"] is None
    assert _verdict("Andaluzia Homestay Goa", "Bardez", "https://andaluziagoa.com/", JS_SHELL) == "theirs"


def test_near_empty_home_with_a_readable_page_that_lacks_india(con):
    import asyncio

    from leadscout.audit.site import audit_site

    pages = {"/": JS_SHELL.replace("</body>", '<a href="/contact">Contact</a></body>'),
             "/contact": "<html><body><p>Annapurna, 1234 Broadway, Oakland, CA 94612.</p>" + FILL + "</body></html>"}

    async def go():
        async with httpx.AsyncClient() as client:
            return await audit_site(client, "https://annapurnaoakland.com/", {"name": "Annapurna Restaurant", "locality": "Bardez"})

    with respx.mock:
        respx.get("https://annapurnaoakland.com/robots.txt").mock(return_value=httpx.Response(404))
        for path, html in pages.items():
            respx.get(f"https://annapurnaoakland.com{path}").mock(return_value=httpx.Response(200, html=html))
        r = asyncio.run(go())
    assert (r["name_on_page"], r["india_on_page"]) == (1, 0)  # the readable contact page decides


def test_landmarks_and_food_words_are_not_the_name():
    pizza_hut = "<title>Pizza Hut India</title><p>Order pizza online from Pizza Hut.</p>"
    assert _verdict("US Pizza Official", "Salcete", "https://www.pizzahut.co.in/", pizza_hut) == "not theirs"
    dominos = "<title>Domino's Pizza India</title><p>Order pizza online from Domino's.</p>"
    assert _verdict("Grill Chicken Near Dominos Madgaon", "Margao", "https://www.dominos.co.in/", dominos) == "not theirs"
    assert check_html("<p>Grill chicken</p>" + FILL, {"name": "Grill Chicken Opp. Bus Stand"})["name_on_page"] is None


def test_for_sale_page_is_parked(con):
    import asyncio

    from leadscout.audit.site import audit_site

    sale = "<html><head><title>ROYALFOODS.CO.UK - For Sale</title></head><body><p>Make an offer: 129792</p>" + FILL + "</body></html>"
    assert check_html(sale, {"name": "Royal Foods Mapusa", "postcode": "403507"})["parked"] is True
    assert check_html(sale, {"name": "Royal Foods Mapusa", "postcode": "403507"})["india_on_page"] is None

    async def go():
        async with httpx.AsyncClient() as client:
            return await audit_site(client, "https://www.royalfoods.co.uk/", {"name": "Royal Foods Mapusa"})

    with respx.mock:
        respx.get("https://www.royalfoods.co.uk/").mock(return_value=httpx.Response(200, html=sale))
        r = asyncio.run(go())
    assert r["site_class"] == "broken" and r.get("fetch_error") is None
    assert [f["code"] for f in findings.build({"name": "Royal Foods Mapusa"}, r)] == ["site_parked"]


@pytest.mark.parametrize("url", ["https://qr.webcard.in/kerala-cafe", "https://bio.link/x", "https://beacons.ai/x", "https://taplink.cc/x"])
def test_cards_and_link_in_bio_pages_are_listings(url):
    assert classify_static(url) == "directory_only"


# ---- your own verdict -----------------------------------------------------------------------------------

@pytest.fixture
def client():
    from leadscout.web.app import app

    return TestClient(app, base_url="http://127.0.0.1:8000")


def _working_lead(con, bid, name_on_page):
    _business(con, bid, name=f"Clinic {bid}", website=f"https://{bid}.in", category="dentist", phone_type="mobile")
    audit.save(con, bid, {**REAL, "viewport": 0, "name_on_page": name_on_page, "india_on_page": 1})
    con.execute("insert into leads (business_id, score, status, updated_at) values (?, 0, 'new', 'x')", (bid,))
    con.commit()
    scoring.score_all(con, _cfg())


def _state(con, bid):
    codes = {f["code"] for f in findings.latest(con, bid).get(bid, [])}
    status = con.execute("select status from leads where business_id = ?", (bid,)).fetchone()[0]
    return "website_not_theirs" in codes, status


def test_your_verdict_beats_the_rule_both_ways(con, client):
    _working_lead(con, "flagged", name_on_page=0)
    _working_lead(con, "clean", name_on_page=1)
    assert _state(con, "flagged") == (True, "excluded") and _state(con, "clean") == (False, "new")

    r = client.post("/leads/flagged/site-verdict", data={"verdict": "theirs"}, follow_redirects=False)
    assert r.status_code == 303 and "Marked%20as%20their%20website" in r.headers["location"]
    assert _state(con, "flagged") == (False, "new")  # rescored on click
    assert client.get("/leads/flagged/report").status_code == 200
    assert "You marked: their website." in client.get("/leads/flagged").text

    client.post("/leads/clean/site-verdict", data={"verdict": "not_theirs"})
    assert _state(con, "clean") == (True, "excluded")
    assert client.get("/leads/clean/report").status_code == 404
    shown = findings.latest(con, "clean")["clean"][0]
    assert shown["evidence_text"] == "You marked it: not their website"

    # A re-audit doesn't undo it.
    audit.save(con, "flagged", {**REAL, "viewport": 0, "name_on_page": 0, "india_on_page": 0})
    con.commit()
    assert _state(con, "flagged")[0] is False

    client.post("/leads/flagged/site-verdict", data={"verdict": "clear"})
    assert _state(con, "flagged") == (True, "excluded")
    assert con.execute("select count(*) from site_verdicts").fetchone()[0] == 1


def test_verdict_buttons_only_for_working_sites_and_bad_values_refused(con, client):
    _working_lead(con, "w", name_on_page=1)
    _business(con, "n", website=None)
    audit.save(con, "n", {"site_class": "none"})
    con.execute("insert into leads (business_id, score, status, updated_at) values ('n', 70, 'new', 'x')")
    con.commit()
    assert 'name="verdict" value="not_theirs"' in client.get("/leads/w").text
    assert 'name="verdict"' not in client.get("/leads/n").text
    assert client.post("/leads/n/site-verdict", data={"verdict": "theirs"}).status_code == 404
    assert client.post("/leads/w/site-verdict", data={"verdict": "maybe"}).status_code == 400


def test_forget_removes_the_verdict(con, client):
    from leadscout.compliance import forget

    _working_lead(con, "a", name_on_page=0)
    client.post("/leads/a/site-verdict", data={"verdict": "theirs"})
    phone = con.execute("select phone from businesses where id = 'a'").fetchone()[0]
    assert forget(con, phone)[0] == 1
    assert con.execute("select count(*) from site_verdicts").fetchone()[0] == 0
