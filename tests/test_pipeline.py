"""Phase 4 Step 1: the pipeline board (contract C6 moves, C7 stage_changed event, read-only suppressed leads). Offline."""

import json

import pytest

from leadscout import compliance, db
from leadscout.crm import pipeline
from leadscout.demos import preview

STAMP = "2026-11-20T10:00:00+05:30"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    c = db.connect()
    yield c
    c.close()


def test_bounce_notice_is_not_a_reply(con):
    """replies also stores bounce notices and "stop" mails; only a real reply puts an opted-out or bounced lead on the board."""
    lead(con, "b", "bounced", name="Bounced Co")
    con.execute("insert into replies (gmail_id, business_id, received_at, kind) values ('g-b', 'b', ?, 'bounced')", (STAMP,))
    con.commit()
    assert pipeline.board(con)["out"] == []


def lead(con, bid, status, name=None, email=None, phone=None, replied=False):
    con.execute(
        "insert into businesses (id, source, name, locality, phone, phone_type, fetched_at) values (?, 'overture', ?, 'Panaji', ?, 'mobile', ?)",
        (bid, name or f"Shop {bid}", phone, STAMP),
    )
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 50, ?, ?, ?)", (bid, status, email, STAMP))
    con.execute("insert into audits (business_id, site_class, audited_at) values (?, 'none', ?)", (bid, STAMP))
    if replied:
        con.execute("insert into replies (gmail_id, business_id, received_at, kind) values (?, ?, ?, 'replied')", (f"g-{bid}", bid, STAMP))
    con.commit()


def status(con, bid):
    return con.execute("select status, won_at from leads where business_id = ?", (bid,)).fetchone()


def events(con, bid):
    return [(r["type"], r["actor"], json.loads(r["data_json"])) for r in con.execute(
        "select type, actor, data_json from events where business_id = ? order by id", (bid,))]


@pytest.mark.parametrize("old,new", [(o, n) for o in pipeline.MOVABLE for n in pipeline.TARGETS if o != n])
def test_allowed_moves(con, old, new):
    lead(con, "a", old)
    assert pipeline.move(con, "a", new) == old
    r = status(con, "a")
    assert r["status"] == new
    assert (r["won_at"] is not None) == (new == "won")
    assert events(con, "a") == [("stage_changed", "dashboard", {"from": old, "to": new})]  # only the two stages (C7)


@pytest.mark.parametrize("old,new", [
    ("won", "meeting"), ("lost", "proposal"), ("won", "lost"),  # won and lost are final
    ("new", "meeting"), ("contacted", "proposal"), ("drafted", "won"),  # only replied, meeting or proposal may move (C6)
    ("replied", "replied"), ("meeting", "meeting"),  # not a move
    ("replied", "contacted"), ("meeting", "replied"), ("replied", "opted_out"), ("replied", "nonsense"),  # not a target
    ("opted_out", "meeting"), ("bounced", "proposal"),
])
def test_refused_moves(con, old, new):
    lead(con, "a", old)
    with pytest.raises(pipeline.MoveRefused):
        pipeline.move(con, "a", new)
    assert status(con, "a")["status"] == old
    assert events(con, "a") == []


def test_unknown_lead_is_refused(con):
    with pytest.raises(pipeline.MoveRefused):
        pipeline.move(con, "nobody", "meeting")


@pytest.mark.parametrize("reason", ["unsubscribe link", "bounced"])
def test_suppressed_lead_never_moves(con, reason):
    """Still 'replied', but the phone or email is on the suppression list (a bounce counts too): read-only."""
    lead(con, "p", "replied", phone="+919812345678")
    lead(con, "e", "meeting", email="owner@shop.in")
    compliance.suppress(con, "+919812345678", reason)
    compliance.suppress(con, "owner@shop.in", reason)
    con.commit()
    for bid in ("p", "e"):
        with pytest.raises(pipeline.MoveRefused):
            pipeline.move(con, bid, "proposal")
    assert status(con, "p")["status"] == "replied" and status(con, "e")["status"] == "meeting"


def test_board_columns_and_read_only_cards(con):
    lead(con, "r", "replied", name="Replied Co")
    lead(con, "m", "meeting", name="Meeting Co")
    lead(con, "w", "won", name="Won Co")
    lead(con, "s", "replied", name="Suppressed Co", phone="+919800000001")
    lead(con, "o", "opted_out", name="Gone Co", replied=True)
    lead(con, "n", "new", name="New Co")
    lead(con, "x", "opted_out", name="Never Replied Co")  # opted out before any reply: not pipeline business
    compliance.suppress(con, "+919800000001", "unsubscribe link")
    con.commit()
    b = pipeline.board(con)
    names = {col: [c["name"] for c in cards] for col, cards in b.items()}
    assert sorted(names["replied"]) == ["Replied Co", "Suppressed Co"]
    assert names["meeting"] == ["Meeting Co"] and names["won"] == ["Won Co"] and names["out"] == ["Gone Co"]
    assert "New Co" not in str(names) and "Never Replied Co" not in str(names)
    by_name = {c["name"]: c for cards in b.values() for c in cards}
    assert by_name["Replied Co"]["movable"] and not by_name["Replied Co"]["locked"]
    assert by_name["Suppressed Co"]["locked"] and not by_name["Suppressed Co"]["movable"]
    assert by_name["Gone Co"]["locked"]
    assert not by_name["Won Co"]["movable"] and not by_name["Won Co"]["locked"]  # final, but not suppressed


def test_demo_status_on_cards(con):
    lead(con, "a", "replied")
    assert pipeline.board(con)["replied"][0]["demo"] == "No demo"
    con.execute("insert into demos (business_id, slug, template, url, built_at, expires_at, view_count) values ('a', 's1', 'general', ?, ?, ?, ?)",
                (None, STAMP, "2099-01-01T00:00:00+05:30", 0))
    con.commit()
    assert pipeline.board(con)["replied"][0]["demo"] == "Demo built, not online"
    con.execute("update demos set url = 'https://demo.example/s1/', view_count = 3")
    con.commit()
    assert pipeline.board(con)["replied"][0]["demo"] == "Demo viewed 3×"
    con.execute("update demos set expires_at = ?", (STAMP,))
    con.commit()
    assert pipeline.board(con)["replied"][0]["demo"] == "Demo expired"


@pytest.fixture
def client(con, monkeypatch):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    monkeypatch.setattr(preview, "start_hourly_sync", lambda: None)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def test_page_and_move_buttons(con, client):
    lead(con, "r", "replied", name="Replied Co")
    lead(con, "s", "replied", name="Suppressed Co", phone="+919800000001")
    compliance.suppress(con, "+919800000001", "unsubscribe link")
    con.commit()
    page = client.get("/pipeline").text
    assert 'href="/pipeline" aria-current="page"' in page and "Replied Co" in page and "Suppressed Co" in page
    assert 'action="/pipeline/r/move"' in page and 'id="move-r-meeting"' in page
    assert 'action="/pipeline/s/move"' not in page  # read-only card: no move controls
    assert 'data-confirm="Mark Replied Co as Won? This is final."' in page
    assert "/static/alpine-3.17.5.min.js" in page

    r = client.post("/pipeline/r/move", data={"to": "meeting"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/pipeline")
    assert status(con, "r")["status"] == "meeting"

    r = client.post("/pipeline/s/move", data={"to": "meeting"}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert status(con, "s")["status"] == "replied"

    assert client.post("/pipeline/r/move", data={"to": "won"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert status(con, "r")["status"] == "meeting"  # the dashboard's cross-site rule still holds


def test_meeting_and_proposal_have_labels_everywhere(client):
    from leadscout.web.app import STATUS_LABELS

    assert STATUS_LABELS["meeting"] == "Meeting" and STATUS_LABELS["proposal"] == "Proposal"


def test_alpine_is_vendored():
    from pathlib import Path

    from leadscout.web import app as web_app

    js = Path(web_app.__file__).parent / "static" / "alpine-3.17.5.min.js"
    assert js.stat().st_size > 40_000  # the real file, served locally: no CDN request from the dashboard


@pytest.mark.parametrize("old", ["replied", "meeting", "proposal", "won", "lost"])
@pytest.mark.parametrize("to", ["won", "lost", "replied", "new"])
def test_deal_form_never_changes_a_pipeline_stage(con, client, old, to):
    """The old Deals form keeps only the amounts for pipeline leads; stage changes go through the board (C6, C7)."""
    lead(con, "d", old)
    client.post("/leads/d/deal", data={"status": to, "quote_inr": "15,000"}, follow_redirects=False)
    r = con.execute("select l.status, l.won_at, d.quote_inr from leads l join deals d using (business_id) where business_id = 'd'").fetchone()
    assert (r["status"], r["won_at"], r["quote_inr"]) == (old, None, 15000)
    assert events(con, "d") == []


def test_deal_form_still_records_a_reply_for_a_contacted_lead(con, client):
    lead(con, "c", "contacted")
    client.post("/leads/c/deal", data={"status": "won"}, follow_redirects=False)
    assert status(con, "c")["status"] == "contacted"  # won only from replied, meeting or proposal (C6)
    client.post("/leads/c/deal", data={"status": "replied"}, follow_redirects=False)
    assert status(con, "c")["status"] == "replied"


def test_lead_page_sends_stage_changes_to_the_board(con, client):
    lead(con, "m", "meeting", name="Meeting Co")
    page = client.get("/leads/m").text
    assert 'action="/leads/m/deal"' in page and 'href="/pipeline#card-m"' in page
    assert 'value="won"' not in page and 'value="lost"' not in page


# ---- The old /leads/{id}/status route can't go around the board (C6, C7) ---------------------------------------------

@pytest.mark.parametrize("old,to,expect,event", [
    ("replied", "won", "won", {"from": "replied", "to": "won"}),
    ("proposal", "lost", "lost", {"from": "proposal", "to": "lost"}),
    ("contacted", "won", "contacted", None),  # won only from replied, meeting or proposal
    ("won", "lost", "won", None),  # won and lost are final
    ("meeting", "replied", "meeting", None),  # no way back out of meeting
    ("meeting", "new", "meeting", None),
    ("lost", "new", "lost", None),
    ("replied", "new", "replied", None),
    ("bounced", "new", "bounced", None),
    ("contacted", "replied", "replied", None),
    ("drafted", "new", "new", None),
])
def test_status_route_follows_the_board_rules(con, client, old, to, expect, event):
    lead(con, "x", old)
    r = client.post("/leads/x/status", data={"status": to}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/leads/x")
    row = status(con, "x")
    assert row["status"] == expect
    assert (row["won_at"] is not None) == (expect == "won" and old != "won")
    assert events(con, "x") == ([("stage_changed", "dashboard", event)] if event else [])
    if expect == old and old != to:
        assert "msg=" in r.headers["location"]  # refused moves say why
