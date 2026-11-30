"""Scoring v2 (Phase 1 Step 5): Need, Fit, Reach, Intent and the weighted total. Offline: nothing touches the network."""

import json
import sqlite3
import tomllib
from pathlib import Path

import pytest

from leadscout import config, db, scoring
from leadscout.config import DEFAULT_WEIGHTS

# Values only Google knows. None of them may ever reach the database.
RATING, REVIEWS = 4.37, 987


def _cfg(**weights):
    with open(Path(__file__).resolve().parents[1] / "config.example.toml", "rb") as f:
        raw = tomllib.load(f)
    raw["sender"]["city"] = "Panaji"
    raw["enrich"] = {"places_enabled": False}
    if weights:
        raw["scoring"]["weights"] = weights
    return config.Config(raw)


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    return db.connect()


def _lead(con, bid, name=None, site_class="none", category="dentist", city="Panaji", phone_type=None, confidence=None, **audit):
    con.execute("insert into businesses (id, source, name, category, city, phone_type, confidence, website, fetched_at) "
                "values (?, 'overture', ?, ?, ?, ?, ?, ?, '2026-11-20')",
                (bid, name or f"Biz {bid}", category, city, phone_type, confidence, f"https://{bid}.in"))
    cols = {"business_id": bid, "site_class": site_class, "audited_at": "2026-11-20", **audit}
    con.execute(f"insert into audits ({', '.join(cols)}) values ({', '.join('?' * len(cols))})", tuple(cols.values()))
    con.commit()


def _scores(con, bid):
    r = con.execute("select * from scores where business_id = ?", (bid,)).fetchone()
    return {**dict(r), "reasons": json.loads(r["reasons_json"])}


def _lead_row(con, bid):
    return con.execute("select score, status, reasons from leads where business_id = ?", (bid,)).fetchone()


# ---- each sub-score from minimal rows ------------------------------------------------------------

def test_need_site_level_findings_decide_alone_in_order():
    for code, pts in (("no_website", 100), ("dead_google_site", 100), ("domain_dead", 100), ("social_only", 90),
                      ("listing_only", 80), ("site_broken", 80), ("site_parked", 80), ("free_subdomain", 65)):
        assert scoring.site_need({}, [{"code": code, "severity": 3, "value": None}, {"code": "no_map", "severity": 1, "value": None}])[0] == pts


def test_need_adds_a_working_sites_findings_by_severity():
    found = [{"code": "no_mobile_viewport", "severity": 3, "value": None}, {"code": "slow_mobile_score", "severity": 2, "value": "31"},
             {"code": "no_map", "severity": 1, "value": None}]
    assert scoring.site_need({}, found) == (40 + 25 + 8, ["PageSpeed mobile score 31/100", "Not built for mobile screens", "No map"])
    assert scoring.site_need({}, [])[0] == 0
    assert scoring.site_need({}, [{"code": "no_title", "severity": 3, "value": None}] * 5)[0] == 100  # capped


def test_fit():
    sc = _cfg().scoring
    assert scoring.fit({"confidence": 0.9}, "dentist", sc, {}) == (80, ["High-value category", "Listing details are reliable"])
    assert scoring.fit({"confidence": 0.5}, "hardware_store", sc, {}) == (0, [])
    google = {"userRatingCount": REVIEWS, "rating": RATING, "businessStatus": "OPERATIONAL"}
    assert scoring.fit({"confidence": None}, "hardware_store", sc, google) == (20, ["Well reviewed on Google", "Open, according to Google"])


def test_reach():
    assert scoring.reach({"phone_type": "mobile", "city": "Panjim"}, "a@b.in", "Panaji") == (
        100, ["Email address found", "Mobile number", "In your home area"])
    assert scoring.reach({"phone_type": "landline", "city": "Mumbai"}, None, "Panaji") == (0, [])


def test_intent():
    expiring = [{"code": "domain_expiring", "severity": 2, "value": "2026-12-20"}]
    assert scoring.intent(expiring, False, False) == (40, ["Domain expires within 60 days"])
    assert scoring.intent([], True, True) == (90, ["Opened the demo we made", "Replied to us"])
    assert scoring.intent(expiring, True, True)[0] == 100  # capped
    assert scoring.intent([], False, False) == (0, [])


def test_total_is_the_weighted_mean():
    assert scoring.total({"need": 100, "fit": 0, "reach": 0, "intent": 0}, DEFAULT_WEIGHTS) == 55
    assert scoring.total({"need": 60, "fit": 80, "reach": 25, "intent": 0}, {"need": 1, "fit": 1, "reach": 1, "intent": 1}) == 41


# ---- Need 0 is never pitched ----------------------------------------------------------------------

def test_need_zero_is_excluded_whatever_the_rest(con):
    _lead(con, "good", site_class="real", phone_type="mobile", confidence=0.95, https=1, viewport=1)  # nothing wrong found
    scoring.score_all(con, _cfg(need=1, fit=10, reach=10, intent=0, version="x"))  # Fit and Reach alone would pass min_score
    s = _scores(con, "good")
    assert s["need"] == 0 and s["total"] >= 40
    row = _lead_row(con, "good")
    assert (row["score"], row["status"], json.loads(row["reasons"])) == (0, "excluded", ["Nothing measured to fix"])


# ---- Intent: demos (C1) and replies ---------------------------------------------------------------

def _demo(con, bid, viewed):
    con.execute("insert into demos (slug, business_id, template, built_at, expires_at, first_viewed_at) values (?, ?, 't', 'x', 'y', ?)",
                (f"s-{bid}", bid, "2026-11-25T10:00:00+05:30" if viewed else None))


def test_a_viewed_demo_raises_intent_and_nothing_else_does(con):
    for bid in ("viewed", "unviewed", "nodemo"):
        _lead(con, bid)
    _demo(con, "viewed", True)
    _demo(con, "unviewed", False)
    con.commit()
    scoring.score_all(con, _cfg())
    assert _scores(con, "viewed")["intent"] == 40 and _scores(con, "viewed")["reasons"]["intent"] == ["Opened the demo we made"]
    assert _scores(con, "unviewed")["intent"] == 0 and _scores(con, "nodemo")["intent"] == 0
    assert _scores(con, "unviewed")["total"] == _scores(con, "nodemo")["total"]


def test_missing_demos_table_changes_nothing(con):
    _lead(con, "a")
    scoring.score_all(con, _cfg())
    before = {k: v for k, v in _scores(con, "a").items() if k != "scored_at"}
    con.execute("drop table demos")
    scoring.score_all(con, _cfg())
    assert {k: v for k, v in _scores(con, "a").items() if k != "scored_at"} == before


def test_a_reply_raises_intent(con):
    _lead(con, "a")
    _lead(con, "b")
    con.execute("insert into replies (gmail_id, business_id, kind) values ('g1', 'a', 'replied')")
    con.commit()
    scoring.score_all(con, _cfg())
    assert _scores(con, "a")["intent"] == 50 and _scores(con, "b")["intent"] == 0


# ---- Google: no part when Places is off, never a number stored -------------------------------------

def _everything_stored(path) -> str:
    c = sqlite3.connect(path)
    tables = [r[0] for r in c.execute("select name from sqlite_master where type = 'table'")]
    return "\n".join(repr(row) for t in tables for row in c.execute(f'select * from "{t}"'))


def test_google_fit_only_with_places_on_and_no_number_stored(con, monkeypatch):
    from leadscout.enrich import places

    _lead(con, "a", category="hardware_store")
    con.execute("insert into source_records (business_id, source, source_id, fetched_at) values ('a', 'google', 'ChIJ-a', 'x')")
    con.commit()
    monkeypatch.setattr(places, "details", lambda con, cfg, pid: {"rating": RATING, "userRatingCount": REVIEWS, "businessStatus": "OPERATIONAL"})

    scoring.score_all(con, _cfg())  # Places off
    assert _scores(con, "a")["fit"] == 0 and _scores(con, "a")["reasons"]["fit"] == []

    monkeypatch.setattr(places, "enabled", lambda cfg: True)
    scoring.score_all(con, _cfg())
    assert _scores(con, "a")["reasons"]["fit"] == ["Well reviewed on Google", "Open, according to Google"]
    stored = _everything_stored(db.file_of(con))
    assert str(REVIEWS) not in stored and str(RATING) not in stored


# ---- weights ---------------------------------------------------------------------------------------

def test_missing_weights_section_uses_the_defaults():
    raw = {"scoring": {"min_score": 40, "high_value": [], "excluded": []}}
    assert config.Config(raw).scoring["weights"] == DEFAULT_WEIGHTS
    raw["scoring"]["weights"] = {"need": 70, "version": "mine"}
    assert config.Config(raw).scoring["weights"] == {**DEFAULT_WEIGHTS, "need": 70, "version": "mine"}
    assert "weights" not in raw["scoring"] or raw["scoring"]["weights"] == {"need": 70, "version": "mine"}  # raw untouched


def test_example_config_matches_the_defaults():
    assert _cfg().scoring["weights"] == DEFAULT_WEIGHTS


def test_weights_version_is_stored(con):
    _lead(con, "a")
    scoring.score_all(con, _cfg(version="v9-test", need=1, fit=1, reach=1, intent=1))
    assert _scores(con, "a")["weights_version"] == "v9-test"


def test_excluded_and_duplicate_leads_keep_their_sub_scores(con):
    _lead(con, "a", name="Smile Dental")
    _lead(con, "b", name="Smile Dental")  # same name, same city: a duplicate
    scoring.score_all(con, _cfg())
    statuses = {r[0]: (r[1], r[2]) for r in con.execute("select business_id, score, status from leads")}
    dup = next(b for b, (score, st) in statuses.items() if score == 0)
    assert json.loads(_lead_row(con, dup)["reasons"]) == ["Duplicate listing"]
    assert _scores(con, dup)["need"] == 100 and _scores(con, dup)["total"] > 0


def test_forget_removes_the_scores_row(con):
    from leadscout.compliance import forget

    _lead(con, "a")
    con.execute("update businesses set phone = '+919848012345'")
    con.commit()
    scoring.score_all(con, _cfg())
    assert forget(con, "+91 98480 12345")[0] == 1
    assert con.execute("select count(*) from scores").fetchone()[0] == 0


def test_leads_list_still_sorts_by_total(con):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    _lead(con, "low", name="Low Lead", site_class="free_subdomain", category="hardware_store", city="Mumbai")
    _lead(con, "high", name="High Lead", phone_type="mobile", confidence=0.9)
    scoring.score_all(con, _cfg())
    totals = dict(con.execute("select business_id, score from leads").fetchall())
    assert totals["high"] > totals["low"] > 0
    page = TestClient(app, base_url="http://127.0.0.1:8000").get("/leads?status=all").text
    assert page.index("High Lead") < page.index("Low Lead")


def test_lead_page_shows_four_bars(con):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    _lead(con, "a", phone_type="mobile", confidence=0.9)
    scoring.score_all(con, _cfg())
    page = TestClient(app, base_url="http://127.0.0.1:8000").get("/leads/a").text
    for label in ("Fit", "Need", "Reach", "Intent"):
        assert f'aria-label="{label}: ' in page
    assert 'style="width: 100%"' in page and "<li>No website at all</li>" in page


# ---- review follow-ups ---------------------------------------------------------------------------

def test_bounces_and_opt_outs_add_no_intent(con):
    for bid, kind in (("bounced", "bounced"), ("optout", "opted_out"), ("real", "replied")):
        _lead(con, bid)
        con.execute("insert into replies (gmail_id, business_id, kind) values (?, ?, ?)", (f"g-{bid}", bid, kind))
    con.commit()
    scoring.score_all(con, _cfg())
    assert _scores(con, "bounced")["intent"] == 0 and _scores(con, "optout")["intent"] == 0
    assert _scores(con, "real")["intent"] == 50


def test_pitch_jobs_carry_only_need_reasons(con, monkeypatch):
    from leadscout import emailcheck
    from leadscout.enrich import places
    from leadscout.pitch import jobs

    _lead(con, "a", phone_type="mobile", confidence=0.95, domain_expires="2026-12-01")
    con.execute("update businesses set emails = '[\"owner@a.in\"]' where id = 'a'")
    con.execute("insert into source_records (business_id, source, source_id, fetched_at) values ('a', 'google', 'ChIJ-a', 'x')")
    _demo(con, "a", True)
    con.execute("insert into replies (gmail_id, business_id, kind) values ('g1', 'a', 'replied')")
    con.commit()
    monkeypatch.setattr(emailcheck, "best_email", lambda candidates, site="": candidates[0])
    monkeypatch.setattr(places, "enabled", lambda cfg: True)
    monkeypatch.setattr(places, "details", lambda con, cfg, pid: {"userRatingCount": REVIEWS, "businessStatus": "OPERATIONAL"})
    cfg = _cfg()
    scoring.score_all(con, cfg)
    s = _scores(con, "a")
    assert all(s["reasons"][k] for k in ("fit", "reach", "intent"))  # every other part has reasons to leak
    con.execute("update leads set status = 'new'")  # replied leads aren't pitched; this checks what a job would carry
    con.commit()
    jobs.prepare_jobs(con, cfg, 10)
    lead = json.loads(jobs.jobs_path().read_text(encoding="utf-8"))["leads"][0]
    assert lead["reasons"] == ["No website at all"] == s["reasons"]["need"]
    text = json.dumps(lead)
    for why in s["reasons"]["fit"] + s["reasons"]["reach"] + s["reasons"]["intent"]:
        assert why not in text
