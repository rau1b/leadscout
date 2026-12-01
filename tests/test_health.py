"""Health page (Phase 3 Step 7). Offline: nothing sends email, nothing touches the network."""

import json
import os
from datetime import datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from leadscout import compliance, config, db
from leadscout.audit import pagespeed
from leadscout.config import IST
from leadscout.mailer import gmail, sender
from leadscout.web import health
from leadscout.web.app import app

SENDER = """[sender]
name = "Asha Rao"
business = "Kite Studio"
city = "Panaji"
phone = ""
email = "{email}"
portfolio = ""
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    _config(tmp_path, "kite.outreach@gmail.com")
    return tmp_path


def _config(home, email):
    rest = config.EXAMPLE.read_text(encoding="utf-8").split("[pitch]", 1)[1]
    (home / "config.toml").write_text(SENDER.format(email=email) + "\n[pitch]" + rest, encoding="utf-8")


@pytest.fixture
def con(home):
    return db.connect()


@pytest.fixture
def client(home):
    return TestClient(app, base_url="http://127.0.0.1:8000")


def _lead(con, bid, status="contacted", email=None, phone=None):
    con.execute("insert into businesses (id, source, name, phone, fetched_at) values (?, 'overture', ?, ?, 'x')", (bid, f"Biz {bid}", phone))
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 70, ?, ?, 'x')",
                (bid, status, email or f"{bid}@clinic.in"))


def _sent(con, n, bounced=0, when=None):
    """n first emails, the first `bounced` of them to leads that bounced."""
    for i in range(n):
        bid = f"s{i}"
        _lead(con, bid, "bounced" if i < bounced else "contacted")
        con.execute("insert into outreach (business_id, channel, kind, to_addr, sent_at) values (?, 'email', 'first', ?, ?)",
                    (bid, f"{bid}@clinic.in", when or "2026-11-02T11:00:00+05:30"))
    con.commit()


def _token(days_ago, stamp=True):
    """A Gmail token refreshed just now, from a `gmail-login` days_ago days back."""
    path = gmail._token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    if stamp:
        gmail.login_stamp_path().write_text("x", encoding="utf-8")
        t = (datetime.now(IST) - timedelta(days=days_ago, minutes=1)).timestamp()
        os.utime(gmail.login_stamp_path(), (t, t))


# ---- Gmail login ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("days, colour, left", [(0, "green", 7), (4, "green", 3), (5, "amber", 2), (6, "amber", 1), (7, "red", 0), (9, "red", 0)])
def test_login_age_colours(home, days, colour, left):
    _token(days)
    lg = health.login()
    assert (lg["days"], lg["colour"], lg["left"]) == (days, colour, left)


def test_a_refresh_doesnt_reset_the_countdown(home):
    _token(6)  # the token file was just rewritten by a refresh; the login was 6 days ago
    assert health.login()["left"] == 1


def test_a_login_from_before_the_stamp_asks_for_one_fresh_login(home, client):
    _token(0, stamp=False)
    assert health.login() == {"exists": True, "days": None, "left": None, "colour": "amber"}
    page = client.get("/health").text
    assert "Login date unknown." in page and "nav-dot" not in page


def test_missing_token_is_red(home, client):
    assert health.login() == {"exists": False, "days": None, "left": 0, "colour": "red"}
    assert "Not logged in." in client.get("/health").text


# ---- sending today ------------------------------------------------------------------------------------------

def test_cap_and_warm_up_week(con, client):
    db.set_meta(con, "first_send_date", (sender.today_ist() - timedelta(days=8)).isoformat())
    _sent(con, 3, when=db.now())
    s = health.sending(con, config.load())
    assert (s["week"], s["cap"], s["sent"]) == (2, 30, 3)
    page = client.get("/health").text
    assert "Warm-up week 2" in page and "<strong>3 of 30</strong> sent today" in page


# ---- bounces ---------------------------------------------------------------------------------------------------

def test_not_enough_sent_to_judge(con, client):
    _sent(con, 9, bounced=5)
    b = health.bounces(con, config.load())
    assert not b["enough"] and not b["paused"]
    assert "not enough sent yet to judge" in client.get("/health").text


def test_bounce_rate_pause(con, client):
    _sent(con, 40, bounced=3)  # 7.5% against the default 5%
    b = health.bounces(con, config.load())
    assert b["enough"] and b["paused"] and b["n"] == 40
    page = client.get("/health").text
    assert "Sending is paused" in page and "Sending paused by bounces" in page


# ---- opt-outs ------------------------------------------------------------------------------------------------

def test_opt_outs_by_source_without_pii(con, client):
    for i, reason in enumerate(("reply", "reply", "unsubscribe link", "in person", "whatsapp no", "dashboard")):
        _lead(con, f"o{i}", phone=f"+91982201234{i}")
        compliance.opt_out_business(con, f"o{i}", reason)
    con.execute("insert into events (at, type, actor, data_json) values (?, 'opted_out', 'system', ?)",
                ((datetime.now(IST) - timedelta(days=8)).isoformat(timespec="seconds"), json.dumps({"reason": "reply"})))
    con.commit()

    class Inbox:  # the List-Unsubscribe button: a fresh email, not a reply in a thread
        def incoming(self, thread_id, me):
            return []

        def unsubscribe_requests(self, me, since=None):
            return {"someone@clinic.in"}

    sender.check_replies(con, config.load(), Inbox())
    assert health.opt_outs(con) == {'Reply "no"': 2, "Unsubscribe button": 1, "Unsubscribe link": 1, "In person": 1,
                                    "WhatsApp no": 1, "Other": 1}
    page = client.get("/health").text
    assert "@clinic.in" not in page and "+9198220" not in page and "98220" not in page


def test_an_automatic_reply_no_logs_an_opt_out_event(con):
    _lead(con, "b1", phone="+919822012345")
    con.execute("insert into outreach (business_id, channel, kind, to_addr, thread_id, sent_at) values ('b1', 'email', 'first', 'b1@clinic.in', 't1', 'x')")
    con.commit()

    class Inbox:
        def incoming(self, thread_id, me):
            return [{"id": "m1", "from": "b1@clinic.in", "subject": "Re: hi", "body": "Not interested.", "received_ms": 0, "kind": "opted_out"}]

    sender.check_replies(con, config.load(), Inbox())
    ev = con.execute("select business_id, data_json from events where type = 'opted_out'").fetchone()
    assert ev["business_id"] == "b1" and json.loads(ev["data_json"]) == {"reason": "reply"}


# ---- replies -----------------------------------------------------------------------------------------------------

def test_replies_this_week_and_unlabelled(con, client):
    _lead(con, "r")
    for gid, when in (("g1", db.now()), ("g2", db.now()), ("g3", "2026-10-01T10:00:00+05:30")):
        con.execute("insert into replies (gmail_id, business_id, received_at, kind) values (?, 'r', ?, 'replied')", (gid, when))
    con.execute("insert into reply_labels (gmail_id, label, by, labelled_at) values ('g1', 'interested', 'rule', 'x')")
    con.commit()
    assert health.replies(con) == {"week": 2, "week_unlabelled": 1, "unlabelled": 2}
    assert "2 this week, 1 of them still unlabelled" in client.get("/health").text


# ---- domain checks ------------------------------------------------------------------------------------------------

def test_gmail_domain_needs_no_check(client):
    page = client.get("/health").text
    assert "SPF, DKIM and DMARC are handled by Gmail" in page and "Check now" not in page and "Postmaster" not in page


def test_custom_domain_dns_check_is_cached(home, client, monkeypatch):
    _config(home, "asha@kitestudio.in")

    class Rec:
        def __init__(self, text):
            self.strings = [text.encode()]

    asked = []

    def resolve(name, rtype, lifetime=None):
        asked.append((name, rtype))
        return {"kitestudio.in": [Rec("google-site-verification=abc"), Rec("v=spf1 include:_spf.google.com ~all")],
                "_dmarc.kitestudio.in": [Rec("v=DMARC1; p=none")]}[name]

    monkeypatch.setattr(health.dns.resolver, "resolve", resolve)
    assert "not checked yet" in client.get("/health").text and asked == []  # no DNS on page load
    r = client.post("/health/dns", follow_redirects=False)
    assert "found%20SPF%2C%20DMARC" in r.headers["location"]
    page = client.get("/health").text
    assert "SPF found, DMARC found; checked today" in page and "v=spf1 include:_spf.google.com ~all" in page
    assert "Postmaster Tools" in page and "under 0.1%" in page
    assert asked == [("kitestudio.in", "TXT"), ("_dmarc.kitestudio.in", "TXT")]


def test_custom_domain_without_records(home, con, monkeypatch):
    def nothing(name, rtype, lifetime=None):
        raise health.dns.resolver.NXDOMAIN()

    monkeypatch.setattr(health.dns.resolver, "resolve", nothing)
    assert health.check_dns(con, "kitestudio.in")["spf"] is None
    assert json.loads(db.get_meta(con, "dns_check_kitestudio.in"))["dmarc"] is None


# ---- usage --------------------------------------------------------------------------------------------------------

def test_pagespeed_counter_counts_each_call(con):
    import asyncio

    async def go():
        async with httpx.AsyncClient() as c:
            await pagespeed.run(c, "https://smile.in/", "k", con=con)
            await pagespeed.run(c, "https://smile.in/", "k", con=con)
            await pagespeed.run(c, "https://smile.in/", "k")  # no con: not counted (e.g. a one-off call)

    with respx.mock:
        respx.get(pagespeed.PSI).mock(return_value=httpx.Response(200, json={"lighthouseResult": {}}))
        asyncio.run(go())
    assert int(db.get_meta(con, pagespeed.month_key())) == 2
    assert health.usage(con, config.load())["pagespeed"] == 2


# ---- the Phase 3 gate ------------------------------------------------------------------------------------------------

def test_gate_ticks(con):
    cfg = config.load()

    def ticks():
        return [g["ok"] for g in health.gate(con, health.bounces(con, cfg), health.replies(con))]

    assert ticks() == [False, False, True]  # nothing sent: no bounce rate to judge yet
    _sent(con, 100)
    assert ticks() == [True, True, True]
    con.execute("insert into replies (gmail_id, business_id, received_at, kind) values ('g1', 's0', 'x', 'replied')")
    con.commit()
    assert ticks() == [True, True, False]


# ---- the nav warning dot ------------------------------------------------------------------------------------------------

def test_nav_dot_only_when_something_is_red(con, client):
    _token(1)
    assert "nav-dot" not in client.get("/leads").text
    _lead(con, "b1")
    con.execute("insert into meta (key, value) values ('sending:b1:first:0', ?)",
                ((datetime.now(IST) - timedelta(hours=2)).isoformat(timespec="seconds"),))
    con.commit()
    assert "nav-dot" in client.get("/leads").text  # a stuck send
    con.execute("delete from meta where key like 'sending:%'")
    con.commit()
    _token(7)
    assert "nav-dot" in client.get("/leads").text  # login due today


def test_no_dot_for_a_laptop_that_never_sends(con, client):
    assert not gmail._token_path().exists() and "nav-dot" not in client.get("/leads").text
    db.set_meta(con, "first_send_date", "2026-11-01")
    assert "nav-dot" in client.get("/leads").text
