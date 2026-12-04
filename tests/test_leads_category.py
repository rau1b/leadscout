"""Leads page category filter. Offline: nothing touches the network."""

import pytest
from fastapi.testclient import TestClient

from leadscout import db


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    return db.connect()


def _lead(con, bid, name, category, site_class="none", website=None):
    con.execute("insert into businesses (id, source, name, category, city, website, fetched_at) "
                "values (?, 'overture', ?, ?, 'Panaji', ?, '2026-11-20')", (bid, name, category, website or f"https://{bid}.in"))
    con.execute("insert into audits (business_id, site_class, audited_at) values (?, ?, '2026-11-20')", (bid, site_class))
    con.execute("insert into leads (business_id, status, score, updated_at) values (?, 'new', 50, '2026-11-20')", (bid,))
    con.commit()


def test_category_filter_narrows_leads_and_lists_options(con):
    from leadscout.web.app import app

    _lead(con, "a", "Sweet Bakery", "bakery")
    _lead(con, "b", "Smile Dental", "dentist")
    _lead(con, "c", "Cosy Cafe", "cafe")
    client = TestClient(app, base_url="http://127.0.0.1:8000")
    page = client.get("/leads?status=all&category=bakery").text
    assert "Sweet Bakery" in page and "Smile Dental" not in page
    assert 'value="dentist"' in page  # the dropdown still offers the other category
    two = client.get("/leads?status=all&category=bakery&category=cafe").text
    assert "Sweet Bakery" in two and "Cosy Cafe" in two and "Smile Dental" not in two
    assert two.count('name="category"') == 3 and two.count("checked>") == 2  # both ticks stay ticked
    every = client.get("/leads?status=all").text
    assert all(n in every for n in ("Sweet Bakery", "Smile Dental", "Cosy Cafe"))


def test_whats_wrong_filter(con):
    from leadscout.web.app import app

    _lead(con, "a", "Sweet Bakery", "bakery", site_class="social_only", website="https://facebook.com/sweet")
    _lead(con, "b", "Smile Dental", "dentist")
    client = TestClient(app, base_url="http://127.0.0.1:8000")
    page = client.get("/leads?status=all&wrong=Facebook only").text
    assert "Sweet Bakery" in page and "Smile Dental" not in page
    assert 'name="wrong"' in page
