"""Basic mode: [app] show_extras = false hides Show & close's extras (hidden, never deleted). Offline."""

import tomllib

import pytest
from fastapi.testclient import TestClient

from leadscout import audit, config, db
from leadscout.web.app import app

SENDER = """[sender]
name = "Asha Rao"
business = "Kite Studio"
city = "Panaji"
phone = ""
email = "asha@kitestudio.in"
portfolio = ""
"""
HIDDEN_NAV = ('href="/pipeline"', 'href="/deals"', 'href="/demos"')
MINE = ["/", "/find", "/leads", "/pitches", "/replies", "/sent", "/health", "/whatsapp", "/visits", "/settings",
        "/leads/b1", "/leads/b1/report"]
EXTRA_GETS = ["/pipeline", "/deals", "/packages", "/demos"]
EXTRA_POSTS = ["/leads/b1/deal", "/leads/b1/proposal", "/leads/b1/tasks", "/leads/b1/notes", "/tasks/1/done",
               "/pipeline/b1/move", "/demos/publish", "/demos/sync", "/packages"]


def _home(tmp_path, monkeypatch, show_extras):
    """config.toml from the example, with [app] show_extras set to True, False, or left out (None)."""
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    text = SENDER + "\n[pitch]" + config.EXAMPLE.read_text(encoding="utf-8").split("[pitch]", 1)[1]
    if show_extras is not None:
        text = text.replace("# show_extras = false", f"show_extras = {str(show_extras).lower()}")
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")
    con = db.connect()
    con.execute("insert into businesses (id, source, name, phone, fetched_at) values ('b1', 'overture', 'Smile Dental', '+919822012345', 'x')")
    audit.save(con, "b1", {"site_class": "none"})
    con.execute("insert into leads (business_id, score, status, email, updated_at) values ('b1', 80, 'meeting', 'owner@clinic.in', 'x')")
    con.commit()
    return TestClient(app, base_url="http://127.0.0.1:8000")


@pytest.fixture
def basic(tmp_path, monkeypatch):
    return _home(tmp_path, monkeypatch, False)


def test_example_leaves_the_extras_on():
    assert config.Config(tomllib.loads(config.EXAMPLE.read_text(encoding="utf-8"))).app["show_extras"] is True


def test_nav_hides_the_three(basic):
    page = basic.get("/leads").text
    assert not any(link in page for link in HIDDEN_NAV)
    assert 'href="/visits"' in page and 'href="/health"' in page and 'href="/whatsapp"' in page


def test_extras_routes_404(basic):
    for path in EXTRA_GETS:
        r = basic.get(path)
        assert r.status_code == 404 and "extras (Pipeline, Deals, Demos) are off" in r.text, path
    for path in EXTRA_POSTS:
        assert basic.post(path, data={"text": "x", "body": "x", "day": "2026-12-05"}).status_code == 404, path


def test_lead_page_hides_his_panels_and_keeps_the_status(basic):
    page = basic.get("/leads/b1").text
    assert 'id="deal"' not in page and 'id="tasks"' not in page and 'id="notes"' not in page and 'id="timeline"' not in page
    assert "Move on the Pipeline board" not in page
    assert 'class="st st-meeting">Meeting</span>' in page  # a lead already in his stages still shows it as text


def test_my_pages_still_work(basic):
    for path in MINE:
        assert basic.get(path).status_code == 200, path
    assert "Show extras (Pipeline, Deals, Demos)" in basic.get("/settings").text


def test_nothing_is_deleted(basic):
    con = db.connect()
    assert con.execute("select status from leads where business_id = 'b1'").fetchone()[0] == "meeting"
    assert con.execute("select count(*) from sqlite_master where name in ('tasks', 'notes', 'deals')").fetchone()[0] >= 1


@pytest.mark.parametrize("show_extras", [True, None])
def test_everything_shows_when_on_or_missing(tmp_path, monkeypatch, show_extras):
    client = _home(tmp_path, monkeypatch, show_extras)
    page = client.get("/leads").text
    assert all(link in page for link in HIDDEN_NAV)
    for path in EXTRA_GETS:
        assert client.get(path).status_code == 200, path
    lead = client.get("/leads/b1").text
    assert 'id="deal"' in lead and 'id="tasks"' in lead


def test_settings_checkbox_turns_them_off_and_on(tmp_path, monkeypatch):
    from leadscout import settings

    client = _home(tmp_path, monkeypatch, None)
    form = settings.form_values(config.load().raw)
    assert form["app.show_extras"] == "1"
    client.post("/settings", data={**form, "app.show_extras": ""})
    assert config.load().app["show_extras"] is False and client.get("/pipeline").status_code == 404
    client.post("/settings", data={**settings.form_values(config.load().raw), "app.show_extras": "1"})
    assert config.load().raw["app"]["show_extras"] is True and client.get("/pipeline").status_code == 200


def test_saving_other_settings_doesnt_write_the_default(tmp_path, monkeypatch):
    from leadscout import settings

    client = _home(tmp_path, monkeypatch, None)
    client.post("/settings", data={**settings.form_values(config.load().raw), "sending.whatsapp_daily_cap": "15"})
    assert "show_extras" not in config.load().raw.get("app", {})
