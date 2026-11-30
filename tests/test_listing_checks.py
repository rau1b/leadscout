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


def test_name_on_page():
    assert check_html("<html><head><title>Al Akbar | Mapusa</title></head><body>Hi</body></html>", BIZ)["name_on_page"] == 1
    assert check_html("<p>Welcome to AL-AKBAR, the best biryani</p>", BIZ)["name_on_page"] == 1
    # Only generic words and the locality match: that proves nothing.
    assert check_html("<p>The best restaurant in Mapusa, Goa</p>", BIZ)["name_on_page"] == 0
    assert check_html("<p>Akbarpur Travels</p>", BIZ)["name_on_page"] == 0  # whole words, not parts
    assert check_html("<p>Anything</p>", {"name": "The Goa Restaurant & Bar", "locality": "Mapusa"})["name_on_page"] is None
    assert check_html("<p>Anything</p>", {"name": "Mapusa Bakery", "locality": "Mapusa"})["name_on_page"] is None
    assert check_html("<p>Anything</p>")["name_on_page"] is None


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

    async def pagespeed(client, url, key=""):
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
    page = check_html(html, {"name": name, "locality": locality, **biz}, url)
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
        assert check_html(f"<p>{text}</p>", biz)["name_on_page"] == 1, text
    assert check_html("<p>Dentist</p>", biz, "https://smile.in/")["name_on_page"] == 0
    assert check_html("<p>Dentist</p>", {"name": "Navtara Veg Restaurant"}, "https://www.navtara.in/")["name_on_page"] == 1
    assert check_html("<p>x</p>", {"name": "Joy Cafe"}, "https://joyful-stays.com/")["name_on_page"] == 0  # 3-letter words: page only


@pytest.mark.parametrize("html,url,biz,india", [
    ("<p>Best stays in India</p>", "https://x.com/", {}, 1),
    ("<p>Near Calangute beach, Goa</p>", "https://x.com/", {}, 1),
    ("<p>Near the market, Mapusa</p>", "https://x.com/", {"city": "Mapusa"}, 1),
    ("<p>Off Feira Alta</p>", "https://x.com/", {"area": "Feira Alta, Mapusa"}, 1),
    ("<p>Call +91 832 2250000</p>", "https://x.com/", {}, 1),
    ('<a href="tel:9822012345">Call</a>', "https://x.com/", {}, 1),
    ("<p>PIN 403507</p>", "https://x.com/", {}, 1),
    ("<p>Nothing here</p>", "https://x.co.in/", {}, 1),
    ("<p>Nothing here</p>", "https://x.com/", {}, 0),
])
def test_india_signs(html, url, biz, india):
    assert check_html(html, biz, url)["india_on_page"] == india
