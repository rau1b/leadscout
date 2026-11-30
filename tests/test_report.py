"""Printable one-page audit report (Phase 1 Step 6). Offline: nothing touches the network."""

import base64

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from leadscout import audit, config, db
from leadscout.audit import findings, screenshots
from leadscout.pitch.jobs import unmeasured_numbers
from leadscout.web import report
from leadscout.web.app import app

SHOT = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\xff\xd9").decode()
WEAK = {"site_class": "real", "final_url": "https://weak.in/", "https": 0, "viewport": 0, "perf_score": 31, "lcp_s": 7.8,
        "field_data": 1, "copyright_year": 2019, "has_whatsapp": 0, "has_tel": 0, "has_maps": 0, "has_form": 0, "has_title": 0}


REAL_SENDER = """[sender]
name = "Asha Rao"
business = "Kite Studio"
city = "Panaji"
phone = "+91 98765 43210"
email = "asha@kitestudio.in"
portfolio = "https://kitestudio.in"
"""


def _write_config(home, sender=REAL_SENDER):
    rest = config.EXAMPLE.read_text(encoding="utf-8").split("[pitch]", 1)[1]
    (home / "config.toml").write_text(sender + "\n[pitch]" + rest, encoding="utf-8")


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    _write_config(tmp_path)
    return db.connect()


@pytest.fixture
def client():
    return TestClient(app, base_url="http://127.0.0.1:8000")


def _lead(con, bid, name=None, category="dentist", locality="Panaji", phone=None, **result):
    con.execute("insert into businesses (id, source, name, basic_category, category, locality, city, phone, website, fetched_at) "
                "values (?, 'overture', ?, ?, ?, ?, 'Goa', ?, ?, '2026-11-20')",
                (bid, name or f"Biz {bid}", category, category, locality, phone, f"https://{bid}.in"))
    audit.save(con, bid, {"site_class": "none", **result})
    con.execute("insert into leads (business_id, score, status, updated_at) values (?, 70, 'new', 'x')", (bid,))
    con.commit()


def _text(html: str) -> str:
    """What a reader sees: no styles, scripts, QR drawing or image data."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["style", "script", "svg"]):
        t.decompose()
    return " ".join(soup.get_text(" ").split())


def _numbers_ok(con, bid, html):
    f = report.facts(con, bid)
    also = f"{f['run']['finished_at']} " + (f"{f['locality']['working']} {f['locality']['checked']}" if f["locality"] else "")
    return unmeasured_numbers(con, config.load(), bid, {"body": _text(html)}, also=also)


# ---- renders for the three kinds of lead --------------------------------------------------------

def test_no_website_lead(con, client):
    _lead(con, "none1", name="Smile Dental")
    html = client.get("/leads/none1/report").text
    t = _text(html)
    assert "Smile Dental" in t and "No website yet" in t and "Smile Dental has no website." in t
    assert "PageSpeed" not in t and "<img" not in html
    assert "@page { size: A4" in html and 'onclick="window.print()"' in html and "display: none" in html
    assert _numbers_ok(con, "none1", html) == []


def test_weak_site_lead(con, client):
    _lead(con, "weak", **WEAK)
    html = client.get("/leads/weak/report").text
    t = _text(html)
    assert "Google's speed score on a phone: 31/100" in t and "Time before a phone shows your page: 7.8 s" in t
    assert "with Google PageSpeed Insights (real-visitor data from Google)." in t
    assert _numbers_ok(con, "weak", html) == []


def test_broken_site_lead(con, client):
    _lead(con, "broken", site_class="broken", fetch_error="HTTP 500")
    t = _text(client.get("/leads/broken/report").text)
    assert "Your website doesn't open" in t and "by visiting the website." in t and "500" not in t


# ---- only findings that exist, at most five ------------------------------------------------------

def test_only_existing_findings_at_most_five(con, client):
    _lead(con, "weak", **WEAK)
    found = findings.latest(con, "weak")["weak"]
    assert len(found) > report.MAX_FINDINGS
    html = client.get("/leads/weak/report").text
    shown = BeautifulSoup(html, "html.parser").select("ol li")
    assert len(shown) == report.MAX_FINDINGS
    assert [li["class"][0] for li in shown] == [f"sev-{f['severity']}" for f in found[:5]]  # the most severe
    t = _text(html)
    absent = set(report.REPORT_LABELS) - {f["code"] for f in found[:5]}
    assert not any(report.REPORT_LABELS[c] in t for c in absent)


def test_a_site_with_nothing_wrong(con, client):
    _lead(con, "good", site_class="real", https=1, viewport=1, perf_score=95)
    t = _text(client.get("/leads/good/report").text)
    assert "Nothing wrong found on the last check." in t and "Serious" not in t


# ---- the "before" screenshot (C2) ----------------------------------------------------------------

def test_screenshot_embedded_when_present_and_skipped_when_missing(con, client):
    _lead(con, "csv:shot", **WEAK, screenshot=SHOT)
    assert 'src="data:image/jpeg;base64,' in client.get("/leads/csv:shot/report").text
    (screenshots.folder(con) / screenshots.file_name("csv:shot")).unlink()
    assert "<img" not in client.get("/leads/csv:shot/report").text


def test_screenshot_outside_data_screenshots_is_refused(con, tmp_path):
    (tmp_path / "data" / "secret.jpg").write_bytes(b"x")
    (tmp_path / "data" / "screenshots").mkdir(exist_ok=True)
    for rel in ("secret.jpg", "screenshots/../secret.jpg", str(tmp_path / "data" / "secret.jpg"), "leadscout.db"):
        assert report.screenshot_uri(rel) is None, rel
    (tmp_path / "data" / "screenshots" / "ok.jpg").write_bytes(b"x")
    assert report.screenshot_uri("screenshots/ok.jpg") == "data:image/jpeg;base64,eA=="


# ---- locality line ---------------------------------------------------------------------------------

def test_locality_line_needs_five_and_names_no_one(con, client):
    _lead(con, "me", name="Smile Dental")
    for i in range(3):
        _lead(con, f"o{i}", name=f"Other Clinic {i}", site_class="real", https=1, viewport=0)
    _lead(con, "far", name="Far Clinic", locality="Margao", site_class="real")  # another locality doesn't count
    _lead(con, "cafe", name="Some Cafe", category="cafe", site_class="real")  # nor another category
    assert "that we checked" not in _text(client.get("/leads/me/report").text)  # 4 dentists in Panaji

    _lead(con, "o3", name="Other Clinic 3", site_class="broken", fetch_error="dns")
    html = client.get("/leads/me/report").text
    t = _text(html)
    assert "3 of 5 dentists in Panaji that we checked have a working website." in t
    assert not any(n in t for n in ("Other Clinic", "Far Clinic", "Some Cafe"))
    assert _numbers_ok(con, "me", html) == []


# ---- QR code target follows C1 ---------------------------------------------------------------------

def _demo(con, bid, expires):
    con.execute("insert into demos (slug, business_id, template, url, built_at, expires_at) values (?, ?, 't', ?, '2026-11-20', ?)",
                (f"s-{bid}", bid, f"https://preview.example/{bid}", expires))
    con.commit()


def test_qr_points_to_a_live_demo_else_the_portfolio(con, client):
    cfg = config.load()
    _lead(con, "live")
    _lead(con, "old")
    _lead(con, "none")
    _demo(con, "live", "2099-01-01T00:00:00+05:30")
    _demo(con, "old", "2020-01-01T00:00:00+05:30")
    portfolio = (cfg.sender["portfolio"], "Our work")
    assert report.qr_target(con, "live", cfg) == ("https://preview.example/live", "Your concept website")
    assert report.qr_target(con, "old", cfg) == portfolio and report.qr_target(con, "none", cfg) == portfolio
    page = client.get("/leads/live/report").text
    assert "<svg" in page and "Your concept website" in page
    assert "Our work" in client.get("/leads/old/report").text

    con.execute("drop table demos")
    assert report.qr_target(con, "live", cfg) == portfolio
    assert "Our work" in client.get("/leads/live/report").text


# ---- suppressed, forgotten and unknown leads get nothing --------------------------------------------

def test_suppressed_lead_gets_404_and_no_link(con, client):
    from leadscout.compliance import forget, opt_out

    _lead(con, "ok", phone="+919000000001")
    _lead(con, "no", phone="+919000000002")
    assert 'href="/leads/ok/report"' in client.get("/leads/ok").text
    opt_out(con, "+919000000002", "manual")
    assert client.get("/leads/no/report").status_code == 404
    assert "/report" not in client.get("/leads/no").text
    forget(con, "+919000000001")
    assert client.get("/leads/ok/report").status_code == 404
    assert client.get("/leads/nobody/report").status_code == 404


# ---- category plurals (pitch.templates.nice_category) ---------------------------------------------

@pytest.mark.parametrize("cat,plural", [
    ("indian_restaurant", "Indian restaurants"),
    ("south_indian_restaurant", "South Indian restaurants"),
    ("goan_restaurant", "Goan restaurants"),
    ("cafe", "cafes"), ("hair_salon", "hair salons"), ("hotel", "hotels"), ("yoga_studio", "yoga studios"),
    ("dance_academy", "dance academies"), ("eye_clinic", "eye clinics"), ("shoe_store", "shoe stores"),
    ("travel_agency", "travel agencies"), ("tuition_centre", "tuition centres"), ("car_service", "car services"),
    ("doctor", "doctors"), ("photographer", "photographers"), ("bakery", "bakeries"), ("pharmacy", "pharmacies"),
    ("dentist", "dentists"), ("beauty_salon", "beauty salons"),  # CATEGORY_PLURALS overrides still win
    ("thai_massage", "Thai massage businesses"), ("plumber", "plumber businesses"),  # last fallback
    (None, "local businesses"),
])
def test_category_plurals(cat, plural):
    from leadscout.pitch.templates import nice_category

    assert nice_category(cat) == plural


def test_center_is_centres_in_indian_english():
    from leadscout.pitch.templates import nice_category

    assert nice_category("community_center") == "community centres" == nice_category("community_centre")


def test_email_and_report_name_the_category_the_same_way(con, client):
    from leadscout.pitch import jobs, templates

    for i in range(5):
        bid = f"c{i}"
        con.execute("insert into businesses (id, source, name, basic_category, category, locality, city, website, fetched_at) "
                    "values (?, 'overture', ?, 'cafe', 'coffee_shop', 'Panaji', 'Goa', ?, 'x')", (bid, f"Brew {i}", f"https://{bid}.in"))
        audit.save(con, bid, {"site_class": "none"})
        con.execute("insert into leads (business_id, score, status, updated_at) values (?, 70, 'new', 'x')", (bid,))
    con.commit()
    f = next(x for x in jobs.pending_facts(con, 0, 10) if x["id"] == "c0")
    body = templates.render(f, config.load())["body"]
    page = _text(client.get("/leads/c0/report").text)
    assert "looking at cafes in Panaji" in body and "0 of 5 cafes in Panaji that we checked" in page
    assert "coffee" not in body.lower() and "coffee" not in page.lower()


# ---- placeholder [sender] values -------------------------------------------------------------------

@pytest.mark.parametrize("key,value", [
    ("phone", "+91 98XXX XXXXX"), ("phone", "+91 98765"), ("email", "yourname.outreach@gmail.com"), ("email", "asha@localhost"),
    ("name", "Your Name Here"), ("business", "Your Studio"), ("portfolio", "https://www.example.com/me"),
    ("name", "Asha xxx"),
])
def test_placeholder_sender_values_are_caught(tmp_path, monkeypatch, key, value):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    _write_config(tmp_path, REAL_SENDER.replace(next(line for line in REAL_SENDER.splitlines() if line.startswith(key + " ")),
                                                f'{key} = "{value}"'))
    problem = config.sender_problem(config.load())
    assert problem == f"config.toml still has placeholder [sender] values for: {key}. Put your own details there first."


def test_a_real_sender_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    _write_config(tmp_path)
    assert config.sender_problem(config.load()) is None
    _write_config(tmp_path, REAL_SENDER.replace('portfolio = "https://kitestudio.in"', 'portfolio = ""'))  # blank is fine
    assert config.sender_problem(config.load()) is None


def test_report_with_placeholder_sender_says_not_ready(con, client, tmp_path):
    _lead(con, "a")
    assert 'onclick="window.print()"' in client.get("/leads/a/report").text
    _write_config(tmp_path, REAL_SENDER.replace("+91 98765 43210", "+91 98XXX XXXXX"))
    html = client.get("/leads/a/report").text
    t = _text(html)
    assert "Not ready to print: config.toml still has placeholder [sender] values for: phone." in t
    assert 'onclick="window.print()"' not in html and "98XXX" not in t and "Asha Rao" not in t
