"""Phase 4 Step 3: packages, deals and hosted proposals (LeadScout side). Offline: wrangler and the host are faked;
the Worker's own tests are in preview/test/."""

import json
from datetime import datetime, timedelta

import httpx
import pytest
from test_demos_preview import CONFIG, SECRET, FakeWrangler

from leadscout import compliance, config, db, demos
from leadscout.billing import deals, packages, proposals
from leadscout.crm import pipeline
from leadscout.demos import preview

STAMP = "2026-11-20T10:00:00+05:30"
REAL_PUBLISH = preview.publish  # before any test patches it


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token")
    monkeypatch.setenv("PREVIEW_SYNC_SECRET", SECRET)
    (tmp_path / "config.toml").write_text(CONFIG, encoding="utf-8")
    fake = tmp_path / "wrangler.cmd"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setattr(preview, "wrangler", lambda: fake)  # never the real one
    con = db.connect()
    yield con
    con.close()


@pytest.fixture
def wrangler(monkeypatch):
    """Every publish (from send() or a demo publish) goes through this fake."""
    w = FakeWrangler()
    real = preview.publish
    monkeypatch.setattr(preview, "publish", lambda con, cfg, run=None, actor="cli", include_proposal=None:
                        real(con, cfg, run=w, actor=actor, include_proposal=include_proposal))
    return w


@pytest.fixture
def client(home, monkeypatch):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    monkeypatch.setattr(preview, "start_hourly_sync", lambda: None)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def lead(con, bid, status="replied", name=None, email=None, phone=None):
    con.execute(
        "insert into businesses (id, source, name, category, locality, phone, phone_type, fetched_at) "
        "values (?, 'overture', ?, 'dentist', 'Panaji', ?, 'mobile', ?)",
        (bid, name or f"Shop {bid}", phone, STAMP),
    )
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 50, ?, ?, ?)", (bid, status, email, STAMP))
    con.execute("insert into audits (business_id, site_class, audited_at) values (?, 'none', ?)", (bid, STAMP))
    con.commit()


def starter(con) -> int:
    return packages.add(con, "Starter", "₹15,000", "5-page mobile website\nDomain and hosting for a year\n\n")


def events(con, bid):
    return [(r["type"], r["actor"], json.loads(r["data_json"]) if r["data_json"] else None)
            for r in con.execute("select type, actor, data_json from events where business_id = ? order by id", (bid,))]


def send(con, bid, pid, timeline="2 weeks", price=""):
    return proposals.send(con, config.load(), bid, pid, timeline, price)


# ---- Migration --------------------------------------------------------------------------------------------------------

def test_migration_copies_old_deal_columns_once(home):
    """The one-time copy from leads.quote_inr/paid_inr/deal_note/won_at into deals, on a database from before 0016."""
    lead(home, "a", "won")
    lead(home, "b", "contacted")
    lead(home, "c", "new")
    home.execute("delete from deals")
    home.execute("update leads set quote_inr = 20000, paid_inr = 10000, deal_note = '50% advance', won_at = ? where business_id = 'a'", (STAMP,))
    home.execute("update leads set deal_note = 'call back' where business_id = 'b'")
    home.execute("insert into preview_items (key, kind, value, at, received_at) values ('view:1:x', 'view', 'x', ?, ?)", (STAMP, STAMP))
    # Undo 0016 so the next connect applies it again, as on an old database.
    home.executescript("""drop table deals; drop table packages;
        create table preview_items_old as select * from preview_items; drop table preview_items;
        create table preview_items (key text primary key, kind text not null check (kind in ('view', 'unsub')), value text not null,
            at text not null, received_at text not null, done_at text, note text);
        insert into preview_items select * from preview_items_old; drop table preview_items_old;
        delete from schema_migrations where name = 'packages_and_deals';""")
    home.commit()
    path = db.file_of(home)
    db._ready.discard(str(path))
    con = db.connect(path)
    rows = {r["business_id"]: dict(r) for r in con.execute("select * from deals")}
    assert set(rows) == {"a", "b"}
    assert (rows["a"]["quote_inr"], rows["a"]["paid_inr"], rows["a"]["note"], rows["a"]["won_at"], rows["a"]["status"]) == (
        20000, 10000, "50% advance", STAMP, "open")
    assert rows["b"]["note"] == "call back"
    assert con.execute("select count(*) from preview_items").fetchone()[0] == 1  # kept through the rebuild
    con.execute("insert into preview_items (key, kind, value, at, received_at) values ('accept:y', 'accept', 'y', ?, ?)", (STAMP, STAMP))
    assert con.execute("select quote_inr from leads where business_id = 'a'").fetchone()[0] == 20000  # old columns left in place


# ---- Packages ---------------------------------------------------------------------------------------------------------

def test_packages_add_edit_switch_off(home):
    pid = starter(home)
    p = packages.all_(home)[0]
    assert (p["name"], p["price_inr"], p["inclusions"], p["active"]) == ("Starter", 15000, ["5-page mobile website", "Domain and hosting for a year"], 1)
    packages.update(home, pid, "Starter plus", "18000", "")
    packages.set_active(home, pid, False)
    assert packages.all_(home, active_only=True) == []
    assert packages.all_(home)[0]["name"] == "Starter plus"


@pytest.mark.parametrize("name,price,inc,why", [
    ("", "1000", "", "name"),
    ("x" * 61, "1000", "", "under 60"),
    ("Starter", "", "", "price"),
    ("Starter", "0", "", "price"),
    ("Starter", "1000", "x" * 121, "under 120"),
    ("Starter", "1000", "\n".join(["a"] * 21), "Up to 20"),
])
def test_package_validation(home, name, price, inc, why):
    with pytest.raises(packages.Invalid, match=why):
        packages.add(home, name, price, inc)


# ---- Deals ------------------------------------------------------------------------------------------------------------

def test_deal_amounts_only_for_contacted_or_later(home):
    lead(home, "a", "meeting")
    deals.save_amounts(home, "a", "15,000", "₹7500", " advance paid ")
    d = deals.get(home, "a")
    assert (d["quote_inr"], d["paid_inr"], d["note"], d["status"]) == (15000, 7500, "advance paid", "open")
    lead(home, "n", "new")  # the retention purge could delete a 'new' lead, and its deal with it
    with pytest.raises(deals.Invalid, match="contacted"):
        deals.save_amounts(home, "n", "1000", "", "")
    assert deals.get(home, "n") is None


def test_deal_form_round_trip_on_the_lead_page(home, client):
    lead(home, "a", "replied", name="Smile Dental")
    r = client.post("/leads/a/deal", data={"quote_inr": "15000", "paid_inr": "5000", "deal_note": "half now"}, follow_redirects=False)
    assert r.headers["location"] == "/leads/a?saved=deal#deal"
    page = client.get("/leads/a").text
    assert 'value="15000"' in page and 'value="5000"' in page and 'value="half now"' in page
    assert "Add a package first" in page  # no packages yet, so no proposal form


def test_moving_to_won_keeps_the_day_on_the_deal(home):
    lead(home, "a", "proposal")
    deals.save_amounts(home, "a", "15000", "", "")
    pipeline.move(home, "a", "won")
    assert deals.get(home, "a")["won_at"] is not None


# ---- Sending a proposal -----------------------------------------------------------------------------------------------

def test_send_publishes_the_page_and_moves_the_lead(home, wrangler):
    lead(home, "a", "meeting", name="Smile Dental", email="owner@smile.in", phone="+919812345678")
    pid = starter(home)
    url = send(home, "a", pid, "2 weeks", price="")
    d = deals.get(home, "a")
    assert url == f"https://demo.kite.example/p/{d['proposal_slug']}/"
    assert (d["status"], d["quote_inr"], d["timeline"], d["package_id"]) == ("sent", 15000, "2 weeks", pid)
    assert d["sent_at"] and datetime.fromisoformat(d["expires_at"]) - datetime.fromisoformat(d["sent_at"]) > timedelta(days=29)
    assert len(d["proposal_slug"]) >= 22  # unguessable

    page = wrangler.site[f"p/{d['proposal_slug']}/index.html"]
    thanks = wrangler.site[f"p/{d['proposal_slug']}/thanks/index.html"]
    assert "Smile Dental" in page and "Starter" in page and "₹15,000" in page and "2 weeks" in page
    assert "5-page mobile website" in page and f'action="/p/{d["proposal_slug"]}/accept"' in page
    assert '<meta name="robots" content="noindex, nofollow">' in page and "<script" not in page
    assert "owner@smile.in" not in page and "98123" not in page  # only our contact, never the lead's
    assert "asha.kite@gmail.com" in page and "asha.kite@gmail.com" in thanks and "Kite Studio" in thanks

    assert home.execute("select status from leads where business_id = 'a'").fetchone()[0] == "proposal"
    assert events(home, "a") == [("proposal_sent", "dashboard", {"package_id": pid}),  # C7: no price or text
                                 ("stage_changed", "dashboard", {"from": "meeting", "to": "proposal"})]


def test_custom_price_and_demo_link_when_online(home, wrangler):
    lead(home, "a", "replied", name="Smile Dental")
    d = demos.build(home, "a", config.load().sender)
    home.execute("update demos set url = 'https://demo.kite.example/demo-slug/' where business_id = 'a'")
    home.commit()
    send(home, "a", starter(home), "10 days", price="12,500")
    page = wrangler.site[f"p/{deals.get(home, 'a')['proposal_slug']}/index.html"]
    assert "₹12,500" in page and 'href="https://demo.kite.example/demo-slug/"' in page
    assert d.slug  # the demo itself is on the host too
    assert f"{d.slug}/index.html" in wrangler.site


@pytest.mark.parametrize("status", ["contacted", "won", "lost", "new"])
def test_send_refused_outside_replied_meeting_proposal(home, wrangler, status):
    lead(home, "a", status)
    with pytest.raises(proposals.Refused, match="Replied, Meeting or Proposal"):
        send(home, "a", starter(home))
    assert wrangler.calls == []


def test_send_refused_for_suppressed_inactive_or_bad_input(home, wrangler):
    lead(home, "a", "replied", phone="+919800000001")
    pid = starter(home)
    compliance.suppress(home, "+919800000001", "test")
    home.commit()
    with pytest.raises(proposals.Refused, match="opted out"):
        send(home, "a", pid)
    lead(home, "b", "replied")
    packages.set_active(home, pid, False)
    with pytest.raises(proposals.Refused, match="active packages"):
        send(home, "b", pid)
    packages.set_active(home, pid, True)
    with pytest.raises(proposals.Refused, match="how long"):
        send(home, "b", pid, timeline="  ")
    assert wrangler.calls == [] and deals.get(home, "b") is None


def test_send_explains_missing_preview_settings(home, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN")
    lead(home, "a", "replied")
    with pytest.raises(proposals.Refused, match="CLOUDFLARE_API_TOKEN"):
        send(home, "a", starter(home))
    assert deals.get(home, "a") is None


def test_failed_deploy_changes_nothing(home, monkeypatch):
    lead(home, "a", "meeting")
    pid = starter(home)
    deals.save_amounts(home, "a", "9000", "", "kept")
    real = preview.publish
    monkeypatch.setattr(preview, "publish", lambda con, cfg, actor="cli", include_proposal=None:
                        real(con, cfg, run=FakeWrangler(fail=True), actor=actor, include_proposal=include_proposal))
    with pytest.raises(proposals.Refused, match="nothing was sent"):
        send(home, "a", pid)
    d = deals.get(home, "a")
    assert (d["status"], d["proposal_slug"], d["quote_inr"], d["note"]) == ("open", None, 9000, "kept")
    assert home.execute("select status from leads where business_id = 'a'").fetchone()[0] == "meeting"
    assert events(home, "a") == []
    assert not any(proposals.folder(home).iterdir())


def test_resend_replaces_the_old_page(home, wrangler):
    lead(home, "a", "replied")
    pid = starter(home)
    send(home, "a", pid)
    old = deals.get(home, "a")["proposal_slug"]
    send(home, "a", pid, "3 weeks")
    new = deals.get(home, "a")["proposal_slug"]
    assert new != old
    assert f"p/{new}/index.html" in wrangler.site and not any(k.startswith(f"p/{old}/") for k in wrangler.site)
    assert not (proposals.folder(home) / old).exists()
    assert [e[0] for e in events(home, "a")].count("stage_changed") == 1  # already in Proposal the second time


def test_demo_publish_keeps_proposals_and_drops_expired_lost_and_forgotten(home, wrangler):
    for bid in ("a", "b", "c", "d"):
        lead(home, bid, "replied", email=f"{bid}@shop.in")
    pid = starter(home)
    for bid in ("a", "b", "c", "d"):
        send(home, bid, pid)
    slug = {bid: deals.get(home, bid)["proposal_slug"] for bid in "abcd"}
    home.execute("update deals set expires_at = '2020-01-01T00:00:00+05:30' where business_id = 'b'")
    pipeline.move(home, "c", "lost")
    compliance.forget(home, "d@shop.in")
    assert not (proposals.folder(home) / slug["d"]).exists()  # forget removes the local page at once (C8)

    n = preview.publish(home, config.load())
    assert n["proposals"] == 1
    online = {k.split("/")[1] for k in wrangler.site if k.startswith("p/")}
    assert online == {slug["a"]}


# ---- Accepts from the preview host --------------------------------------------------------------------------------

class Host:
    def __init__(self, accepts):
        self.accepts, self.acked = accepts, []

    def __call__(self, request):
        if request.url.path == "/api/sync":
            return httpx.Response(200, json={"views": [], "unsubscribes": [], "accepts": self.accepts})
        self.acked += json.loads(request.content)["keys"]
        return httpx.Response(200, json={"deleted": 1})


def sync(con, accepts):
    host = Host(accepts)
    n = preview.sync(con, config.load(), client=httpx.Client(transport=httpx.MockTransport(host)))
    return n, host


def test_accept_after_sync_turns_the_lead_won(home, wrangler):
    lead(home, "a", "meeting")
    send(home, "a", starter(home))
    slug = deals.get(home, "a")["proposal_slug"]
    item = {"key": f"accept:{slug}", "slug": slug, "at": "2026-12-02T05:30:00.000Z"}
    n, host = sync(home, [item])
    assert n["accepted"] == 1 and host.acked == [f"accept:{slug}"]
    d = deals.get(home, "a")
    assert (d["status"], d["accepted_at"]) == ("accepted", "2026-12-02T11:00:00+05:30")
    assert d["won_at"] is not None
    assert home.execute("select status from leads where business_id = 'a'").fetchone()[0] == "won"
    assert events(home, "a")[-2:] == [("proposal_accepted", "preview-host", None),
                                      ("stage_changed", "preview-host", {"from": "proposal", "to": "won"})]

    n, _ = sync(home, [item])  # the host sends it again (ack lost): nothing changes twice
    assert n["accepted"] == 0
    assert [e[0] for e in events(home, "a")].count("proposal_accepted") == 1


def test_accept_for_a_lost_or_unknown_proposal_is_noted_not_crashed(home, wrangler):
    lead(home, "a", "replied")
    send(home, "a", starter(home))
    slug = deals.get(home, "a")["proposal_slug"]
    pipeline.move(home, "a", "lost")
    n, _ = sync(home, [{"key": f"accept:{slug}", "slug": slug, "at": "2026-12-02T05:30:00Z"},
                       {"key": "accept:nope", "slug": "nope", "at": "2026-12-02T05:30:00Z"}])
    assert home.execute("select status from leads where business_id = 'a'").fetchone()[0] == "lost"  # Lost is final (C6)
    assert deals.get(home, "a")["status"] == "accepted"
    notes = dict(home.execute("select value, note from preview_items where kind = 'accept'").fetchall())
    assert notes[slug].startswith("accepted, but the lead didn't move to Won")
    assert notes["nope"] == "no such proposal (forgotten or replaced)"


# ---- Pages ------------------------------------------------------------------------------------------------------------

def test_packages_page(home, client):
    assert "No packages yet" in client.get("/packages").text
    r = client.post("/packages", data={"name": "Business", "price": "25000", "inclusions": "10 pages\nBlog"}, follow_redirects=False)
    assert r.headers["location"] == "/packages?saved=1"
    page = client.get("/packages").text
    assert "Business" in page and "₹25,000" in page and "10 pages, Blog" in page
    pid = packages.all_(home)[0]["id"]
    assert 'value="Business"' in client.get(f"/packages?edit={pid}").text
    r = client.post("/packages", data={"package_id": str(pid), "name": "", "price": "1"}, follow_redirects=False)
    assert r.headers["location"].startswith("/packages?error=") and f"edit={pid}" in r.headers["location"]
    client.post(f"/packages/{pid}/active", data={"active": "0"})
    assert packages.all_(home)[0]["active"] == 0
    assert client.post("/packages/999/active", data={"active": "1"}).status_code == 404
    assert client.post("/packages", data={"name": "x", "price": "1"}, headers={"Origin": "https://evil.example"}).status_code == 403


def test_lead_page_proposal_form_and_deals_page(home, client, wrangler):
    lead(home, "a", "meeting", name="Smile Dental")
    pid = starter(home)
    page = client.get("/leads/a").text
    assert 'action="/leads/a/proposal"' in page and f'<option value="{pid}">Starter, ₹15,000</option>' in page
    r = client.post("/leads/a/proposal", data={"package_id": str(pid), "timeline": "2 weeks"}, follow_redirects=False)
    assert "Proposal%20online%20at%20https%3A//demo.kite.example/p/" in r.headers["location"]
    page = client.get("/leads/a").text
    assert "Proposal sent" in page and "Send a new proposal" in page
    deals_page = client.get("/deals").text
    assert "Starter" in deals_page and ">Sent<" in deals_page and 'href="/packages"' in deals_page

    r = client.post("/leads/a/proposal", data={"package_id": "x", "timeline": "2 weeks"}, follow_redirects=False)
    assert "active%20packages" in r.headers["location"]


def test_accepted_proposal_shows_and_cannot_be_resent(home, client, wrangler):
    lead(home, "a", "proposal")
    send(home, "a", starter(home))
    slug = deals.get(home, "a")["proposal_slug"]
    sync(home, [{"key": f"accept:{slug}", "slug": slug, "at": "2026-12-02T05:30:00Z"}])
    page = client.get("/leads/a").text
    assert "Proposal accepted" in page and 'action="/leads/a/proposal"' not in page
    assert ">Accepted<" in client.get("/deals").text


def test_failed_resend_keeps_the_live_proposal(home, wrangler, monkeypatch):
    """A new proposal whose deploy fails must not take the one already online down (now or at the next publish)."""
    lead(home, "a", "replied")
    pid = starter(home)
    send(home, "a", pid)
    old = deals.get(home, "a")["proposal_slug"]
    real = REAL_PUBLISH
    monkeypatch.setattr(preview, "publish", lambda con, cfg, actor="cli", include_proposal=None:
                        real(con, cfg, run=FakeWrangler(fail=True), actor=actor, include_proposal=include_proposal))
    with pytest.raises(proposals.Refused, match="nothing was sent"):
        send(home, "a", pid, "3 weeks")
    d = deals.get(home, "a")
    assert (d["proposal_slug"], d["status"], d["timeline"]) == (old, "sent", "2 weeks")
    assert (proposals.folder(home) / old / "index.html").exists()
    assert [p.name for p in proposals.folder(home).iterdir()] == [old]  # the failed new page is gone

    w = FakeWrangler()
    real(home, config.load(), run=w)
    assert f"p/{old}/index.html" in w.site


def test_accept_after_expiry_is_recorded_but_not_won(home, wrangler):
    lead(home, "a", "proposal")
    send(home, "a", starter(home))
    d = deals.get(home, "a")
    late = (datetime.fromisoformat(d["expires_at"]) + timedelta(days=2)).isoformat()
    sync(home, [{"key": f"accept:{d['proposal_slug']}", "slug": d["proposal_slug"], "at": late}])
    assert home.execute("select status from leads where business_id = 'a'").fetchone()[0] == "proposal"
    assert deals.get(home, "a")["status"] == "accepted"  # the lead page shows it, so you can follow up by hand
    note = home.execute("select note from preview_items where kind = 'accept'").fetchone()[0]
    assert note.startswith("accepted after the offer expired")
