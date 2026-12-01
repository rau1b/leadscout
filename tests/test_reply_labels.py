"""Reply sorting with your final say (Phase 3 Step 4). Offline: nothing sends email, nothing touches the network."""

import json
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from leadscout import config, db, scoring
from leadscout.compliance import is_opted_out, is_suppressed
from leadscout.mailer import reply_labels, sender
from leadscout.mailer.gmail import Gmail
from leadscout.web import whatsapp
from leadscout.web.app import app

ME = "asha@kitestudio.in"
OWNER = "Owner <owner@clinic.in>"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    return db.connect()


@pytest.fixture
def cfg():
    with open(Path(__file__).resolve().parents[1] / "config.example.toml", "rb") as f:
        raw = tomllib.load(f)
    raw["sender"].update(name="Asha Rao", business="Kite Studio", email=ME, city="Panaji")
    raw["enrich"] = {"places_enabled": False}
    return config.Config(raw)


@pytest.fixture
def client():
    return TestClient(app, base_url="http://127.0.0.1:8000")


class FakeResp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _gmail(*messages):
    """A Gmail whose one thread holds these (headers, body) messages. No login, no network."""
    g = Gmail.__new__(Gmail)
    thread = {"messages": [{"id": f"m{i}", "internalDate": "1795000000000", "snippet": body,
                            "payload": {"headers": [{"name": k, "value": v} for k, v in {"From": OWNER, **headers}.items()]}}
                           for i, (headers, body) in enumerate(messages)]}
    g.s = type("S", (), {"get": lambda self, *a, **k: FakeResp(thread)})()
    g.unsubscribe_requests = lambda me, since=None: set()
    return g


def _kind(headers, body="Thanks for your email."):
    return _gmail((headers, body)).incoming("t1", ME)[0]["kind"]


def _lead(con, bid="b1", status="contacted", phone="+919822012345", email="owner@clinic.in", sent_at="2026-11-01T11:00:00+05:30"):
    con.execute("insert into businesses (id, source, name, phone, phone_type, fetched_at) values (?, 'overture', ?, ?, 'mobile', 'x')",
                (bid, f"Biz {bid}", phone))
    con.execute("insert into audits (business_id, site_class, audited_at) values (?, 'none', 'x')", (bid,))
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 70, ?, ?, 'x')", (bid, status, email))
    con.execute("insert into pitches (business_id, subject, body, source, approved, created_at, updated_at) "
                "values (?, 'Your website', 'Body', 'template', 1, 'x', 'x')", (bid,))
    con.execute("insert into outreach (business_id, channel, kind, to_addr, gmail_id, thread_id, sent_at) "
                "values (?, 'email', 'first', ?, 'g0', 't1', ?)", (bid, email, sent_at))
    con.commit()


def _reply(con, gid="r1", bid="b1", kind="replied", body="Hello"):
    con.execute("insert into replies (gmail_id, business_id, thread_id, body, received_at, kind) values (?, ?, 't1', ?, ?, ?)",
                (gid, bid, body, db.now(), kind))
    con.commit()


def _label(con, gid="r1"):
    r = con.execute("select label, by from reply_labels where gmail_id = ?", (gid,)).fetchone()
    return tuple(r) if r else None


def _status(con, bid="b1"):
    return con.execute("select status from leads where business_id = ?", (bid,)).fetchone()[0]


# ---- auto-replies -----------------------------------------------------------------------------------------

RE = {"Subject": "Re: Your website"}


@pytest.mark.parametrize("headers", [
    {**RE, "Auto-Submitted": "auto-replied"},
    {**RE, "Auto-Submitted": "auto-generated"},
    {**RE, "X-Autoreply": "yes"},
    {**RE, "X-Autorespond": "Out of office"},
    {**RE, "Precedence": "auto_reply"},
    {**RE, "Precedence": "bulk"},
    {**RE, "Precedence": "junk"},
    {"Subject": "Automatic reply: Your website"},
    {"Subject": "Auto reply: Your website"},
    {"Subject": "Autoreply: Your website"},
    {"Subject": "Out of Office: Your website"},
    {"Subject": "Auto: Your website"},
])
def test_auto_replies_are_found_from_headers_and_subjects(headers):
    assert _kind(headers) == "auto_reply"
    assert _kind(headers, "Not interested. Don't email us.") == "auto_reply"  # never an opt-out


@pytest.mark.parametrize("headers", [{**RE, "Auto-Submitted": "no"}, {**RE, "Precedence": "list"}, RE])
def test_people_are_not_auto_replies(headers):
    assert _kind(headers) == "replied"


def test_out_of_office_in_the_body_is_still_a_real_reply():
    m = _gmail((RE, "I'm out of office but yes, send the price")).incoming("t1", ME)[0]
    assert m["kind"] == "replied" and reply_labels.rule_label(m["kind"], m["body"]) == "interested"


def test_a_bounce_notice_with_an_auto_header_stays_a_bounce():
    g = _gmail(({"From": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Subject": "Delivery Status Notification (Failure)",
                 "Auto-Submitted": "auto-replied"}, "Address not found"))
    assert g.incoming("t1", ME)[0]["kind"] == "bounced"


def test_an_auto_reply_keeps_the_lead_contacted_and_its_follow_up(con, cfg):
    _lead(con)
    counts = sender.check_replies(con, cfg, _gmail(({"Subject": "Automatic reply: Your website"}, "I'm away till Monday.")))
    assert counts["auto_reply"] == 1 and counts["replied"] == 0
    assert _status(con) == "contacted" and not is_opted_out(con, "owner@clinic.in")
    assert con.execute("select kind from replies").fetchone()[0] == "auto_reply" and _label(con, "m0") == ("auto_reply", "rule")
    item = sender.next_item(con, cfg)
    assert item["kind"] == "followup" and item["business_id"] == "b1"


def test_an_auto_reply_adds_no_intent_and_stays_off_said_yes(con, cfg):
    _lead(con, "auto")
    _reply(con, "r1", "auto", kind="auto_reply")
    _lead(con, "real", phone="+919822012346", email="real@clinic.in")
    _reply(con, "r2", "real")
    scoring.score_all(con, cfg)
    intent = dict(con.execute("select business_id, intent from scores").fetchall())
    assert intent["auto"] == 0 and intent["real"] == 50
    assert [r["id"] for r in whatsapp.queue(con)["said_yes"]] == ["real"]


# ---- rules -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body, label", [
    ("What is the price for this?", "interested"),
    ("Please share your rates.", "interested"),
    ("How much will it cost?", "interested"),
    ("Kitna lagega?", "interested"),
    ("Website ka rate kya hai", "interested"),
    ("Call me tomorrow after 11.", "interested"),
    ("Can I get your number please", "interested"),
    ("Send the details on mail", "interested"),
    ("Yes, go ahead.", "interested"),
    ("Haan ji, bhejiye", "interested"),
    ("We are interested.", "interested"),
    ("Not now, maybe next month.", "not_now"),
    ("We are busy with the season, write later.", "not_now"),
    ("Abhi nahi, Diwali ke baad dekhenge.", "not_now"),
    ("Who gave you my email?", "question"),
    ("Is this a one-time fee?", "question"),
    ("What does the website include", "question"),
    ("Where is your office", "question"),
    ("Ok noted.", None),
    ("Please don't call this number.", None),  # "don't call" isn't a yes
])
def test_rules(body, label):
    assert reply_labels.rule_label("replied", body) == label


@pytest.mark.parametrize("kind, label", [("opted_out", "opt_out"), ("bounced", "bounce"), ("auto_reply", "auto_reply")])
def test_existing_rules_give_their_labels(kind, label):
    assert reply_labels.rule_label(kind, "Yes, send the price") == label


def test_new_replies_are_labelled_and_opt_outs_still_applied(con, cfg):
    _lead(con)
    sender.check_replies(con, cfg, _gmail((RE, "Not interested.")))
    assert _label(con, "m0") == ("opt_out", "rule") and _status(con) == "opted_out" and is_opted_out(con, "owner@clinic.in")


# ---- Claude Code hand-off ----------------------------------------------------------------------------------

def test_export_and_import_round_trip(con):
    _lead(con)
    _reply(con, "r1", body="Ok noted. " + "x" * 2000)
    _reply(con, "r2", body="Hmm.")
    _reply(con, "r3", body="Yes")
    reply_labels._save(con, "r3", "interested", "rule", "b1", "system")
    assert reply_labels.export(con) == 2
    out = json.loads(reply_labels.export_path().read_text(encoding="utf-8"))
    assert [r["gmail_id"] for r in out["replies"]] == ["r1", "r2"] and len(out["replies"][0]["body"]) == 1500
    assert set(out["replies"][0]) == {"gmail_id", "subject", "body"}
    reply_labels.sorted_path().write_text(json.dumps([
        {"gmail_id": "r1", "label": "question", "reason": "asks nothing yet"},
        {"gmail_id": "r2", "label": "maybe", "reason": "not a label"},
        {"gmail_id": "r3", "label": "opt_out", "reason": "already labelled"},
        {"gmail_id": "nope", "label": "question", "reason": "unknown reply"},
    ]), encoding="utf-8")
    assert reply_labels.import_sorted(con) == {"stored": 1, "skipped": 3}
    assert _label(con, "r1") == ("question", "claude") and _label(con, "r2") is None and _label(con, "r3") == ("interested", "rule")
    assert not reply_labels.export_path().exists() and not reply_labels.sorted_path().exists()


def test_import_without_a_sorted_file_says_what_to_do(con):
    with pytest.raises(FileNotFoundError, match="/sort-replies"):
        reply_labels.import_sorted(con)


def test_a_claude_opt_out_is_only_a_suggestion(con, client):
    _lead(con, status="replied")
    _reply(con, body="Hmm, let me think.")
    reply_labels.export(con)
    reply_labels.sorted_path().write_text(json.dumps([{"gmail_id": "r1", "label": "opt_out", "reason": "sounds like a no"}]), encoding="utf-8")
    reply_labels.import_sorted(con)
    assert _label(con, "r1") == ("opt_out", "claude")
    assert _status(con) == "replied" and not is_opted_out(con, "owner@clinic.in")
    page = client.get("/replies").text
    assert "Confirm opt-out" in page and "by Claude (a suggestion)" in page
    client.post("/replies/label", data={"gmail_id": "r1", "label": "opt_out"})  # your Confirm applies it
    assert _label(con, "r1") == ("opt_out", "person") and _status(con) == "opted_out" and is_opted_out(con, "+919822012345")


# ---- your final say -------------------------------------------------------------------------------------------

def test_person_opt_out(con, client):
    _lead(con, status="replied")
    _reply(con, body="Yes, send it")
    reply_labels._save(con, "r1", "interested", "rule", "b1", "system")
    con.commit()
    r = client.post("/replies/label", data={"gmail_id": "r1", "label": "opt_out"}, follow_redirects=False)
    assert r.status_code == 303
    assert _label(con, "r1") == ("opt_out", "person") and _status(con) == "opted_out"
    assert is_opted_out(con, "owner@clinic.in") and is_opted_out(con, "+919822012345")
    assert json.loads(con.execute("select data_json from events where type = 'opted_out'").fetchone()[0]) == {"reason": "reply"}
    # an applied opt-out can't be undone here
    assert reply_labels.set_by_person(con, "r1", "interested").startswith("This lead is opted out for good")
    assert _label(con, "r1") == ("opt_out", "person")


def test_person_bounce(con):
    _lead(con, status="replied")
    _reply(con, body="Hello")
    assert reply_labels.set_by_person(con, "r1", "bounce") is None
    assert _status(con) == "bounced" and is_suppressed(con, "owner@clinic.in") and not is_suppressed(con, "+919822012345")
    assert con.execute("select kind from replies").fetchone()[0] == "bounced"


def test_person_auto_reply_puts_the_lead_back_to_contacted(con, cfg):
    _lead(con, status="replied")
    _reply(con, body="Thanks, we got your message.")
    assert reply_labels.set_by_person(con, "r1", "auto_reply") is None
    assert _status(con) == "contacted" and con.execute("select kind from replies").fetchone()[0] == "auto_reply"
    assert sender.next_item(con, cfg)["kind"] == "followup"
    # and back: a person wrote it after all
    assert reply_labels.set_by_person(con, "r1", "interested") is None
    assert _status(con) == "replied" and con.execute("select kind from replies").fetchone()[0] == "replied"


def test_auto_reply_keeps_replied_when_another_real_reply_exists(con):
    _lead(con, status="replied")
    _reply(con, "r1", body="Yes please")
    _reply(con, "r2", body="Auto: thanks")
    reply_labels.set_by_person(con, "r2", "auto_reply")
    assert _status(con) == "replied"


def test_a_person_always_wins_over_rules_and_claude(con):
    _lead(con, status="replied")
    _reply(con, body="Hmm.")
    reply_labels._save(con, "r1", "question", "claude", "b1", "cli")
    reply_labels.set_by_person(con, "r1", "not_now")
    assert _label(con, "r1") == ("not_now", "person")
    reply_labels.sorted_path().write_text(json.dumps([{"gmail_id": "r1", "label": "interested"}]), encoding="utf-8")
    reply_labels.import_sorted(con)
    assert _label(con, "r1") == ("not_now", "person")


def test_reply_labelled_events_hold_no_text(con):
    _lead(con, status="replied")
    _reply(con, body="Yes, call me on 98220 12345")
    reply_labels.set_by_person(con, "r1", "interested")
    ev = con.execute("select actor, data_json from events where type = 'reply_labelled'").fetchone()
    assert ev["actor"] == "dashboard" and json.loads(ev["data_json"]) == {"label": "interested", "by": "person"}
    assert "98220" not in ev["data_json"] and "call" not in ev["data_json"]
