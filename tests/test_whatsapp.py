"""WhatsApp queue (Phase 3 Step 6), by hand only. Offline: nothing is ever sent, nothing touches the network."""

import json
from datetime import datetime, timedelta
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from leadscout import audit, config, db
from leadscout.compliance import is_opted_out, opt_out
from leadscout.config import IST
from leadscout.pitch.jobs import unmeasured_numbers
from leadscout.web import whatsapp
from leadscout.web.app import app, whatsapp_today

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
    return db.connect()


@pytest.fixture
def client():
    return TestClient(app, base_url="http://127.0.0.1:8000")


def _lead(con, bid, status="new", phone_type="mobile", pitch=None, score=70, **site):
    phone = f"+9198220{abs(hash(bid)) % 100000:05d}"
    con.execute("insert into businesses (id, source, name, phone, phone_type, fetched_at) values (?, 'overture', ?, ?, ?, 'x')",
                (bid, f"Biz {bid}", phone, phone_type))
    audit.save(con, bid, {"site_class": "none", **site})
    con.execute("insert into leads (business_id, score, status, updated_at) values (?, ?, ?, 'x')", (bid, score, status))
    if pitch is not None:
        con.execute("insert into pitches (business_id, subject, body, whatsapp, source, approved, created_at, updated_at) "
                    "values (?, 's', 'b', ?, 'template', 0, 'x', 'x')", (bid, pitch))
    con.commit()
    return phone


def _replied(con, bid, kind="replied"):
    con.execute("insert into replies (gmail_id, business_id, kind) values (?, ?, ?)", (f"g-{bid}-{kind}", bid, kind))
    con.commit()


def _visit(con, bid, outcome, visited_at=None):
    con.execute("insert into visits (business_id, planned_for, outcome, visited_at) values (?, '2026-12-05', ?, ?)",
                (bid, outcome, visited_at))
    con.commit()


def _chatted(con, bid, kind="first", when=None):
    con.execute("insert into outreach (business_id, channel, kind, sent_at) values (?, 'whatsapp', ?, ?)", (bid, kind, when or db.now()))
    con.commit()


def _ids(con):
    return {s: [r["id"] for r in rows] for s, rows in whatsapp.queue(con).items()}


# ---- who is on which list -----------------------------------------------------------------------------

def test_section_membership(con):
    _lead(con, "y_reply")
    _replied(con, "y_reply")
    _lead(con, "y_visit")
    _visit(con, "y_visit", "interested")
    _lead(con, "y_chatted")
    _replied(con, "y_chatted")
    _chatted(con, "y_chatted", "chat")  # a normal channel now: they stay on the list
    _lead(con, "m_met")
    _visit(con, "m_met", "visited")
    _lead(con, "m_chatted")
    _visit(con, "m_chatted", "visited")
    _chatted(con, "m_chatted", when="2026-11-01T10:00:00+05:30")
    _lead(con, "c_cold", status="drafted", pitch="Hi, quick note about your website.")
    _lead(con, "c_nowa", status="drafted", pitch="")
    _lead(con, "c_chatted", status="drafted", pitch="Hi there.")
    _chatted(con, "c_chatted", when="2026-11-01T10:00:00+05:30")
    _lead(con, "c_excluded", status="excluded", pitch="Hi there.")
    _lead(con, "bounced_reply")
    _replied(con, "bounced_reply", "bounced")  # a bounce isn't a yes
    assert _ids(con) == {"said_yes": ["y_chatted", "y_reply", "y_visit"], "met": ["m_met"], "cold": ["c_cold"]}


def test_no_in_person_keeps_them_off_every_list(con):
    for bid, outcome in (("n_not", "not_interested"), ("n_dnc", "do_not_contact")):
        _lead(con, bid, status="drafted", pitch="Hi there.")
        _replied(con, bid)
        _visit(con, bid, "visited")
        _visit(con, bid, outcome)
    assert _ids(con) == {"said_yes": [], "met": [], "cold": []}


def test_suppressed_opted_out_landline_and_rau1b_stages_are_left_out(con):
    phone = _lead(con, "suppressed")
    opt_out(con, phone, "manual")
    con.execute("update leads set status = 'new' where business_id = 'suppressed'")  # still on the opt-out list
    _lead(con, "optedout", status="opted_out")
    _lead(con, "landline", phone_type="landline")
    for bid in ("suppressed", "optedout", "landline"):
        _replied(con, bid)
    for stage in ("meeting", "proposal", "won", "lost"):
        _lead(con, stage, status=stage)
        _replied(con, stage)
    con.commit()
    assert _ids(con) == {"said_yes": [], "met": [], "cold": []}


# ---- the daily cap -------------------------------------------------------------------------------------

def test_cap_applies_to_met_and_cold_not_said_yes(con, client):
    _lead(con, "yes")
    _replied(con, "yes")
    _lead(con, "met")
    _visit(con, "met", "visited")
    _lead(con, "cold", status="drafted", pitch="Hi there.")
    _lead(con, "filler")
    for _ in range(20):
        _chatted(con, "filler")  # today's 20 new chats are used up
    assert whatsapp_today(con) == 20
    page = client.get("/whatsapp").text
    assert "20 of 20 new chats today" in page and page.count('disabled aria-describedby="cap-note"') == 2
    for bid in ("met", "cold"):
        r = client.post(f"/leads/{bid}/whatsapp", data={"queue": "1"}, follow_redirects=False)
        assert r.headers["location"].startswith("/whatsapp?msg=")
    r = client.post("/leads/yes/whatsapp", data={"queue": "1"}, follow_redirects=False)
    assert r.headers["location"].startswith("https://wa.me/")
    assert con.execute("select kind from outreach where business_id = 'yes'").fetchone()[0] == "chat"
    assert whatsapp_today(con) == 20  # a chat with someone who said yes isn't a new chat


def test_open_chat_uses_the_lists_message_and_logs_only_the_section(con, client):
    phone = _lead(con, "yes")
    _replied(con, "yes")
    r = client.post("/leads/yes/whatsapp", data={"queue": "1"}, follow_redirects=False)
    text = "Hi Biz yes, this is Asha Rao from Kite Studio. Following up on our chat. Can I send you the details here?"
    assert r.headers["location"] == f"https://wa.me/{phone.lstrip('+')}?text={quote(text)}"
    ev = con.execute("select actor, data_json from events where type = 'whatsapp_opened'").fetchone()
    assert ev["actor"] == "dashboard" and json.loads(ev["data_json"]) == {"section": "said_yes"}
    assert phone[-10:] not in ev["data_json"] and "Following" not in ev["data_json"]


# ---- "They said no" -------------------------------------------------------------------------------------

def test_they_said_no_opts_them_out(con, client):
    phone = _lead(con, "cold", status="drafted", pitch="Hi there.")
    r = client.post("/whatsapp/cold/no", follow_redirects=False)
    assert r.status_code == 303
    assert con.execute("select status from leads where business_id = 'cold'").fetchone()[0] == "opted_out"
    assert is_opted_out(con, phone) and _ids(con)["cold"] == []
    reason = con.execute("select data_json from events where type = 'opted_out'").fetchone()[0]
    assert json.loads(reason) == {"reason": "whatsapp no"}


# ---- honest messages ---------------------------------------------------------------------------------------

def test_every_prefilled_message_cites_only_measured_facts(con):
    _lead(con, "yes")
    _replied(con, "yes")
    _lead(con, "met", site_class="real", final_url="https://met.in/", https=1, viewport=1, perf_score=31)
    _visit(con, "met", "visited", visited_at=db.now())
    _lead(con, "met_nosite")
    _visit(con, "met_nosite", "visited", visited_at="2026-11-20T11:00:00+05:30")
    _lead(con, "cold", status="drafted", pitch="Hi, your site scores 31/100 on Google's mobile test.", site_class="real",
          final_url="https://cold.in/", https=1, viewport=1, perf_score=31)
    cfg = config.load()
    texts = {r["id"]: whatsapp.message(con, cfg, r, s) for s, rows in whatsapp.queue(con).items() for r in rows}
    assert texts["met"] == ("Hi Biz met, this is Asha Rao from Kite Studio. Good to meet you today. As promised, here's the "
                            "main point from your report: Google's speed score on a phone: 31/100.")
    # visited on an earlier day, and no website: still reads well
    assert texts["met_nosite"].startswith("Hi Biz met_nosite, this is Asha Rao from Kite Studio. Thanks for your time when I "
                                          "visited. As promised, here's the main point from your report: No website yet")
    assert texts["cold"] == "Hi, your site scores 31/100 on Google's mobile test."  # unchanged
    for bid, text in texts.items():
        assert unmeasured_numbers(con, cfg, bid, {"whatsapp": text}) == [], (bid, text)


# ---- WhatsApp rows don't hide a stuck email send ---------------------------------------------------------

def test_whatsapp_first_row_does_not_hide_a_stuck_email_send(con):
    from leadscout.mailer import sender

    _lead(con, "b1")
    _chatted(con, "b1")  # a WhatsApp 'first' row
    stale = (datetime.now(IST) - timedelta(minutes=30)).isoformat(timespec="seconds")
    con.execute("insert into meta (key, value) values ('sending:b1:first:0', ?), ('sending:b1:followup:0', ?)", (stale, stale))
    con.commit()
    assert sorted(c["kind"] for c in sender.stuck_claims(con)) == ["first", "followup"]
