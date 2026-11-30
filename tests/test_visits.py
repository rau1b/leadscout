"""Visit planner (Phase 3 Step 5). Offline: Nominatim is mocked, nothing touches the network."""

import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from leadscout import audit, config, db
from leadscout.compliance import forget, is_opted_out, opt_out
from leadscout.sources import geo
from leadscout.web import visits
from leadscout.web.app import app

DAY = "2026-12-05"
SENDER = """[sender]
name = "Asha Rao"
business = "Kite Studio"
city = "Panaji"
phone = "+91 98765 43210"
email = "asha@kitestudio.in"
portfolio = ""
"""


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    rest = config.EXAMPLE.read_text(encoding="utf-8").split("[pitch]", 1)[1]
    (tmp_path / "config.toml").write_text(SENDER + "\n[pitch]" + rest, encoding="utf-8")
    geo._last_call[0] = 0.0  # no 1-second wait between tests
    return db.connect()


@pytest.fixture
def client():
    return TestClient(app, base_url="http://127.0.0.1:8000")


def _lead(con, bid, score=70, email=None, status="new", need=60, area="Mapusa, Goa", lat=15.59, lon=73.81, phone=None,
          locality="Bardez"):
    con.execute("insert into businesses (id, source, name, area, locality, address, phone, lat, lon, fetched_at) "
                "values (?, 'overture', ?, ?, ?, ?, ?, ?, ?, 'x')",
                (bid, f"Biz {bid}", area, locality, f"Shop {bid}, Market Road", phone or f"+9198220{abs(hash(bid)) % 100000:05d}", lat, lon))
    audit.save(con, bid, {"site_class": "none"})
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, ?, ?, ?, 'x')", (bid, score, status, email))
    con.execute("insert into scores (business_id, fit, need, reach, intent, total, reasons_json, weights_version, scored_at) "
                "values (?, 0, ?, 0, 0, ?, '{}', 'v2-1', 'x')", (bid, need, score))
    con.commit()


def _status(con, bid):
    return con.execute("select status from leads where business_id = ?", (bid,)).fetchone()[0]


# ---- which leads, in which order ---------------------------------------------------------------------

def test_lead_selection_and_order(con):
    _lead(con, "a", score=90, email="a@a.in")
    _lead(con, "b", score=80)
    _lead(con, "c", score=70)
    _lead(con, "drafted", score=60, status="drafted")
    _lead(con, "excluded", score=95, status="excluded")
    _lead(con, "contacted", score=95, status="contacted")
    _lead(con, "noneed", score=95, need=0)
    _lead(con, "optedout", score=95, phone="+919000000001")
    _lead(con, "elsewhere", score=95, area="Madgaon", locality="Salcete")
    _lead(con, "visited", score=95)
    _lead(con, "notthere", score=50)
    _lead(con, "today", score=95)
    opt_out(con, "+919000000001", "manual")
    con.execute("update leads set status = 'new' where business_id = 'optedout'")  # still on the opt-out list
    con.executemany("insert into visits (business_id, planned_for, outcome) values (?, ?, ?)",
                    [("visited", "2026-12-01", "visited"), ("notthere", "2026-12-01", "not_there"), ("today", DAY, None)])
    con.commit()
    got = [c["id"] for c in visits.candidates(con, "Mapusa", DAY)]
    assert got == ["b", "c", "drafted", "notthere", "a"]  # no email first, then score; "not there" comes back
    assert [c["id"] for c in visits.candidates(con, "bardez", DAY)] == got  # a locality works too


def test_at_most_twelve(con):
    for i in range(15):
        _lead(con, f"x{i:02d}", score=50 + i)
    assert len(visits.candidates(con, "Mapusa, Goa", DAY)) == visits.MAX_STOPS


# ---- walking order -------------------------------------------------------------------------------------

def _stop(sid, lat, lon):
    return {"id": sid, "lat": lat, "lon": lon}


def test_walking_order_nearest_neighbour():
    # On a line north from 15.50: A 15.50, C 15.52, D 15.53, B 15.60. Start at A, then nearest each time.
    stops = [_stop("A", 15.50, 73.80), _stop("B", 15.60, 73.80), _stop("C", 15.52, 73.80), _stop("D", 15.53, 73.80),
             _stop("nowhere", None, None)]
    order = visits.walking_order(stops)
    assert [s["id"] for s, _ in order] == ["A", "C", "D", "B", "nowhere"]
    assert [km for _, km in order] == [None, 2.2, 1.1, 7.8, None]
    from_north = visits.walking_order(stops, (15.61, 73.80))
    assert [s["id"] for s, _ in from_north][:2] == ["B", "D"] and from_north[0][1] == 1.1


def test_route_starts_at_a_lead_or_a_geocoded_address(con):
    _lead(con, "south", score=90, lat=15.50)
    _lead(con, "north", score=50, lat=15.60)
    con.executemany("insert into visits (business_id, planned_for) values (?, ?)", [("south", DAY), ("north", DAY)])
    con.commit()
    assert [s["id"] for s, _ in visits.route(con, DAY)[0]] == ["south", "north"]  # highest score first
    assert [s["id"] for s, _ in visits.route(con, DAY, start="north")[0]] == ["north", "south"]
    with respx.mock:
        nominatim = respx.get(geo.NOMINATIM).mock(return_value=httpx.Response(200, json=[{"lat": "15.61", "lon": "73.81"}]))
        assert [s["id"] for s, _ in visits.route(con, DAY, start_at="Mapusa Market")[0]] == ["north", "south"]
        visits.route(con, DAY, start_at="  mapusa   market ")  # same address: from the cache
        assert nominatim.call_count == 1 and nominatim.calls[0].request.headers["User-Agent"].startswith("LeadScout")
        respx.get(geo.NOMINATIM).mock(return_value=httpx.Response(200, json=[]))
        stops, problem = visits.route(con, DAY, start_at="Nowhere Lane")
        assert "Couldn't find that address" in problem and len(stops) == 2


# ---- plan, page and print ------------------------------------------------------------------------------

def test_plan_page_and_print(con, client):
    for bid, lat in (("p1", 15.50), ("p2", 15.51), ("p3", 15.52)):
        _lead(con, bid, score=80, lat=lat)
    page = client.get(f"/visits?area=Mapusa&day={DAY}").text
    assert 'href="/visits" aria-current="page">Visits' in page and "Plan these 3 for" in page
    r = client.post("/visits/plan", data={"area": "Mapusa", "day": DAY}, follow_redirects=False)
    assert r.status_code == 303 and con.execute("select count(*) from visits").fetchone()[0] == 3
    client.post("/visits/plan", data={"area": "Mapusa", "day": DAY})  # planning again adds no duplicates
    assert con.execute("select count(*) from visits").fetchone()[0] == 3
    assert client.post("/visits/plan", data={"area": "Mapusa", "day": "soon"}).status_code == 400

    opt_out(con, con.execute("select phone from businesses where id = 'p3'").fetchone()[0], "manual")  # after planning
    html = client.get(f"/visits/print?day={DAY}").text
    assert html.count('<article class="sheet') == 3  # the route sheet, then a report for p1 and p2
    assert ".sheet + .sheet { break-before: page; }" in html and "@page { size: A4" in html
    assert html.count("Google Maps</a>") == 3 and "(no report)" in html
    assert "Shop p1, Market Road" in html and "https://www.google.com/maps/search/?api=1&amp;query=15.5%2C73.81" in html


# ---- outcomes -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("outcome,before,after", [
    ("visited", "new", "contacted"), ("visited", "drafted", "contacted"), ("not_interested", "approved", "contacted"),
    ("interested", "new", "replied"), ("interested", "contacted", "replied"), ("not_there", "new", "new"),
    ("visited", "meeting", "meeting"), ("interested", "proposal", "proposal"), ("not_interested", "won", "won"),
    ("interested", "lost", "lost"),
])
def test_outcome_changes_status(con, client, outcome, before, after):
    _lead(con, "a", status=before)
    vid = con.execute("insert into visits (business_id, planned_for) values ('a', ?)", (DAY,)).lastrowid
    con.commit()
    r = client.post(f"/visits/{vid}/outcome", data={"outcome": outcome}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/visits?area=&day={DAY}")
    assert _status(con, "a") == after
    v = con.execute("select outcome, visited_at from visits").fetchone()
    assert v["outcome"] == outcome and v["visited_at"]
    ev = con.execute("select actor, data_json from events where type = 'visit_logged'").fetchone()
    assert ev["actor"] == "dashboard" and json.loads(ev["data_json"]) == {"outcome": outcome}  # C7: the word only


def test_not_there_can_be_planned_again(con, client):
    _lead(con, "a")
    vid = con.execute("insert into visits (business_id, planned_for) values ('a', ?)", (DAY,)).lastrowid
    con.commit()
    client.post(f"/visits/{vid}/outcome", data={"outcome": "not_there"})
    assert [c["id"] for c in visits.candidates(con, "Mapusa", "2026-12-12")] == ["a"]
    client.post(f"/visits/{vid}/outcome", data={"outcome": "visited"})
    assert visits.candidates(con, "Mapusa", "2026-12-12") == []


def test_asked_not_to_be_contacted_opts_them_out(con, client):
    _lead(con, "a", email="owner@a.in", status="drafted", phone="+919822011111")
    vid = con.execute("insert into visits (business_id, planned_for) values ('a', ?)", (DAY,)).lastrowid
    con.commit()
    client.post(f"/visits/{vid}/outcome", data={"outcome": "do_not_contact"})
    assert _status(con, "a") == "opted_out"
    assert is_opted_out(con, "owner@a.in") and is_opted_out(con, "+919822011111")
    reason = con.execute("select data_json from events where type = 'opted_out'").fetchone()[0]
    assert json.loads(reason) == {"reason": "in person"}


def test_bad_outcome_and_unknown_visit(con, client):
    _lead(con, "a")
    vid = con.execute("insert into visits (business_id, planned_for) values ('a', ?)", (DAY,)).lastrowid
    con.commit()
    assert client.post(f"/visits/{vid}/outcome", data={"outcome": "maybe"}).status_code == 400
    assert client.post("/visits/9999/outcome", data={"outcome": "visited"}).status_code == 404


def test_forget_removes_visits(con):
    _lead(con, "a", phone="+919822022222")
    con.execute("insert into visits (business_id, planned_for, outcome) values ('a', ?, 'visited')", (DAY,))
    con.commit()
    assert forget(con, "+91 98220 22222")[0] == 1
    assert con.execute("select count(*) from visits").fetchone()[0] == 0
