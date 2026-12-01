"""One-click unsubscribe (contract C4). Offline: nothing sends email, nothing touches the network."""

import base64
import json
import email
import tomllib
from email import policy
from pathlib import Path

import httpx
import pytest

from leadscout import compliance, config, db
from leadscout.mailer import sender
from leadscout.mailer.gmail import Gmail
from leadscout.outreach import unsubscribe
from leadscout.pitch.templates import OPT_OUT

BASE = "https://demo.kitestudio.in"
SECRET = "s" * 24
BODY = f"Hi Smile Dental team,\n\nYour site takes 9 s to load on a phone.\n\nAsha\n\n{OPT_OUT}"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    monkeypatch.delenv("PREVIEW_SYNC_SECRET", raising=False)
    return db.connect(tmp_path / "t.db")


def _cfg(base_url=""):
    with open(Path(__file__).resolve().parents[1] / "config.example.toml", "rb") as f:
        raw = tomllib.load(f)
    raw["sender"].update(name="Asha Rao", business="Kite Studio", email="asha@kitestudio.in")
    raw["preview"]["base_url"] = base_url
    return config.Config(raw)


def _approved(con, bid="b1", mail="owner@clinic.in", phone="+919822012345"):
    con.execute("insert into businesses (id, source, name, phone, fetched_at) values (?, 'overture', 'Smile Dental', ?, 'x')", (bid, phone))
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 80, 'approved', ?, 'x')", (bid, mail))
    con.execute("insert into pitches (business_id, subject, body, source, approved, created_at, updated_at) "
                "values (?, 'Your website', ?, 'template', 1, 'x', 'x')", (bid, BODY))
    con.commit()


class FakeSession:
    """Stands in for Gmail's AuthorizedSession: keeps what would have been posted."""

    def __init__(self):
        self.posted = []

    def post(self, url, json):
        self.posted.append(json)
        return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"id": "g1", "threadId": "t1"}})()

    def get(self, url, params=None):
        return type("R", (), {"json": lambda self: {"payload": {"headers": [{"name": "Message-ID", "value": "<m1@mail>"}]}}})()


def _gmail():
    g = object.__new__(Gmail)  # no login: the session is fake
    g.s = FakeSession()
    return g


def _sent(g, i=-1):
    raw = base64.urlsafe_b64decode(g.s.posted[i]["raw"])
    return email.message_from_bytes(raw, policy=policy.default)


def _send_first(con, cfg):
    g = _gmail()
    assert sender.send_one(con, cfg, g, sender.next_item(con, cfg)).startswith("sent first")
    return g


def _send_followup(con, cfg, g):
    o = con.execute("select gmail_id, thread_id from outreach where business_id = 'b1'").fetchone()
    item = {"business_id": "b1", "email": "owner@clinic.in", "name": "Smile Dental", "phone": None, "subject": "Your website",
            "gmail_id": o["gmail_id"], "thread_id": o["thread_id"], "kind": "followup"}
    assert sender.send_one(con, cfg, g, item).startswith("sent followup")


# ---- headers ---------------------------------------------------------------------------------------------

MAILTO = "<mailto:asha@kitestudio.in?subject=unsubscribe>"


@pytest.mark.parametrize("base_url, secret", [("", SECRET), (BASE, None)])
def test_mailto_only_unless_this_laptop_syncs(con, monkeypatch, base_url, secret):
    if secret:
        monkeypatch.setenv("PREVIEW_SYNC_SECRET", secret)
    _approved(con)
    m = _sent(_send_first(con, _cfg(base_url)))
    assert m["List-Unsubscribe"] == MAILTO and m["List-Unsubscribe-Post"] is None
    assert m.get_content().rstrip("\n") == BODY  # exactly as before: no link in the body
    assert con.execute("select count(*) from unsubscribe_tokens").fetchone()[0] == 0


def test_one_click_link_when_base_url_and_sync_secret_are_set(con, monkeypatch):
    monkeypatch.setenv("PREVIEW_SYNC_SECRET", SECRET)
    _approved(con)
    cfg = _cfg(BASE + "/")
    g = _send_first(con, cfg)
    token = con.execute("select token from unsubscribe_tokens where business_id = 'b1'").fetchone()[0]
    url = f"{BASE}/u/{token}"
    m = _sent(g)
    assert m["List-Unsubscribe"] == f"{MAILTO}, <{url}>"
    assert m["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert len(token) == 22 and set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
    body = m.get_content()
    assert f"Just reply \"no\" and I won't email you again, or unsubscribe here: {url}" in body
    assert body.count("https://") == 1
    assert con.execute("select body from pitches where business_id = 'b1'").fetchone()[0] == BODY  # stored pitch unchanged

    _send_followup(con, cfg, g)  # same token on the follow-up
    f = _sent(g)
    assert f["List-Unsubscribe"] == f"{MAILTO}, <{url}>" and f["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert f"or unsubscribe here: {url}" in f.get_content()
    assert con.execute("select count(*) from unsubscribe_tokens").fetchone()[0] == 1


def test_an_edited_pitch_without_the_usual_line_still_gets_the_link():
    assert unsubscribe.with_link("Hi.\n\nAsha\n", f"{BASE}/u/x") == f"Hi.\n\nAsha\n\nOr unsubscribe here: {BASE}/u/x"


def test_short_sync_secret_or_http_base_url_means_mailto_only(monkeypatch):
    monkeypatch.setenv("PREVIEW_SYNC_SECRET", "short")
    assert unsubscribe.web_base(_cfg(BASE)) is None  # `demos sync` refuses a secret under 16 characters
    monkeypatch.setenv("PREVIEW_SYNC_SECRET", SECRET)
    assert unsubscribe.web_base(_cfg("http://demo.kitestudio.in")) is None
    assert unsubscribe.web_base(_cfg(BASE)) == BASE


# ---- resolve() -------------------------------------------------------------------------------------------

def test_resolve_known_unknown_and_forgotten(con):
    _approved(con)
    token = unsubscribe.token_for(con, "b1")
    assert unsubscribe.token_for(con, "b1") == token  # one per lead
    assert unsubscribe.resolve(con, token) == "b1"
    assert unsubscribe.resolve(con, "A" * 22) is None
    assert compliance.forget(con, "owner@clinic.in")[0] == 1
    assert unsubscribe.resolve(con, token) is None  # cascaded with the business
    assert con.execute("select count(*) from unsubscribe_tokens").fetchone()[0] == 0


# ---- end to end with rau1b's sync (host faked) ---------------------------------------------------------------

def test_demos_sync_applies_a_clicked_link(con, monkeypatch):
    from leadscout.demos import preview

    monkeypatch.setenv("PREVIEW_SYNC_SECRET", SECRET)
    assert preview._unsubscribe_api() == (unsubscribe.resolve, compliance.opt_out_business)
    _approved(con)
    token = unsubscribe.token_for(con, "b1")
    acked = []

    def host(req):
        assert req.headers["authorization"] == f"Bearer {SECRET}"
        if req.url.path == "/api/sync":
            return httpx.Response(200, json={"views": [], "unsubscribes": [
                {"key": "u1", "token": token, "at": "2026-12-01T05:00:00.000Z"},
                {"key": "u2", "token": "B" * 22, "at": "2026-12-01T05:01:00.000Z"}]})
        acked.extend(json.loads(req.content)["keys"])
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(host)) as client:
        counts = preview.sync(con, _cfg(BASE), client=client)
    assert counts["opted_out"] == 1 and counts["unknown"] == 1 and counts["queued"] == 0
    assert acked == ["u1", "u2"]
    assert con.execute("select status from leads where business_id = 'b1'").fetchone()[0] == "opted_out"
    assert compliance.is_opted_out(con, "owner@clinic.in")
    reason = con.execute("select data_json from events where type = 'opted_out'").fetchone()[0]
    assert "unsubscribe link" in reason
