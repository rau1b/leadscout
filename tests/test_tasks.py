"""Phase 4 Step 2: tasks, notes and one timeline per lead; Due today on the board; the nav count. Offline."""

import json

import pytest

from leadscout import compliance, db
from leadscout.crm import tasks
from leadscout.demos import preview

STAMP = "2026-11-20T10:00:00+05:30"
TODAY = "2026-12-08"  # a Tuesday


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("LEADSCOUT_HOME", str(tmp_path))
    monkeypatch.setattr(tasks, "today", lambda: TODAY)
    c = db.connect()
    yield c
    c.close()


@pytest.fixture
def client(con, monkeypatch):
    from fastapi.testclient import TestClient

    from leadscout.web.app import app

    monkeypatch.setattr(preview, "start_hourly_sync", lambda: None)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def lead(con, bid, status="replied", name=None, email=None, phone=None):
    con.execute(
        "insert into businesses (id, source, name, locality, phone, phone_type, fetched_at) values (?, 'overture', ?, 'Panaji', ?, 'mobile', ?)",
        (bid, name or f"Shop {bid}", phone, STAMP),
    )
    con.execute("insert into leads (business_id, score, status, email, updated_at) values (?, 50, ?, ?, ?)", (bid, status, email, STAMP))
    con.execute("insert into audits (business_id, site_class, audited_at) values (?, 'none', ?)", (bid, STAMP))
    con.commit()


def events(con, bid):
    return [(r["type"], r["data_json"]) for r in con.execute("select type, data_json from events where business_id = ? order by id", (bid,))]


# ---- crm/tasks.py ---------------------------------------------------------------------------------------------------

def test_add_task_with_and_without_time(con):
    lead(con, "a")
    t1 = tasks.add_task(con, "a", "  Call   about the proposal ", TODAY, "11:00")
    t2 = tasks.add_task(con, "a", "Send the price list", "2026-12-09")
    rows = {r["id"]: r for r in con.execute("select id, due_at, text, done_at from tasks")}
    assert (rows[t1]["due_at"], rows[t1]["text"], rows[t1]["done_at"]) == ("2026-12-08T11:00", "Call about the proposal", None)
    assert rows[t2]["due_at"] == "2026-12-09"


@pytest.mark.parametrize("text,day,at,why", [
    ("", TODAY, "", "Write what to do"),
    ("x" * 201, TODAY, "", "under 200"),
    ("Call", "", "", "Pick a day"),
    ("Call", "next tuesday", "", "Pick a day"),
    ("Call", TODAY, "11am", "11:00"),
])
def test_add_task_refuses_bad_input(con, text, day, at, why):
    lead(con, "a")
    with pytest.raises(tasks.Invalid, match=why):
        tasks.add_task(con, "a", text, day, at)
    assert con.execute("select count(*) from tasks").fetchone()[0] == 0


def test_task_and_note_need_a_real_lead(con):
    with pytest.raises(tasks.Invalid, match="No such lead"):
        tasks.add_task(con, "nobody", "Call", TODAY)
    with pytest.raises(tasks.Invalid, match="No such lead"):
        tasks.add_note(con, "nobody", "Hello")


def test_done_logs_task_done_without_text_once(con):
    lead(con, "a")
    tid = tasks.add_task(con, "a", "Call Mr Naik on 9822000000", TODAY)
    assert tasks.done_task(con, tid) == "a"
    assert con.execute("select done_at from tasks where id = ?", (tid,)).fetchone()[0] is not None
    assert events(con, "a") == [("task_done", None)]  # C7: no task text (it could hold a name or number)
    assert tasks.done_task(con, tid) is None  # a second click does nothing
    assert len(events(con, "a")) == 1


def test_notes(con):
    lead(con, "a")
    tasks.add_note(con, "a", "  Owner liked the demo.\nWants booking.  ")
    assert con.execute("select body from notes").fetchone()[0] == "Owner liked the demo.\nWants booking."
    with pytest.raises(tasks.Invalid, match="empty"):
        tasks.add_note(con, "a", "   ")
    with pytest.raises(tasks.Invalid, match="2000"):
        tasks.add_note(con, "a", "x" * 2001)
    assert events(con, "a") == []  # notes aren't events; they show on the timeline from their own table


def test_due_today_overdue_future_done_and_do_not_contact(con):
    lead(con, "a", name="Alpha")
    lead(con, "o", status="opted_out", name="Gone")
    lead(con, "s", name="Suppressed", phone="+919800000001")
    compliance.suppress(con, "+919800000001", "test")
    con.commit()
    tasks.add_task(con, "a", "Call", TODAY, "11:00")
    tasks.add_task(con, "a", "Late one", "2026-12-01")
    tasks.add_task(con, "a", "Next week", "2026-12-15")
    done = tasks.add_task(con, "a", "Done already", TODAY)
    tasks.done_task(con, done)
    tasks.add_task(con, "o", "Follow up", TODAY)
    tasks.add_task(con, "s", "Follow up", TODAY)

    due = tasks.due_today(con)
    assert [(t["name"], t["text"], t["overdue"], t["do_not_contact"]) for t in due] == [
        ("Alpha", "Late one", True, False),
        ("Gone", "Follow up", False, True),
        ("Suppressed", "Follow up", False, True),
        ("Alpha", "Call", False, False),
    ]
    assert tasks.count_due_today(con) == 2  # the nav count leaves out leads that must not be contacted


def test_next_task_is_the_earliest_open_one(con):
    lead(con, "a")
    tasks.add_task(con, "a", "Later", "2026-12-20")
    first = tasks.add_task(con, "a", "First", "2026-12-10", "09:30")
    assert tasks.next_tasks(con)["a"] == {"due_at": "2026-12-10T09:30", "text": "First"}
    tasks.done_task(con, first)
    assert tasks.next_tasks(con)["a"]["text"] == "Later"


def test_timeline_both_tracks_notes_tasks_newest_first_unknown_skipped(con):
    lead(con, "a")
    rows = [
        ("2026-11-01T09:00:00+05:30", "audit_done", {"site_class": "no_website"}),
        ("2026-11-02T09:00:00+05:30", "reply_labelled", {"label": "interested", "by": "person"}),
        ("2026-11-03T09:00:00+05:30", "stage_changed", {"from": "replied", "to": "meeting"}),
        ("2026-11-04T09:00:00+05:30", "something_new_from_jason", {"x": 1}),
        ("2026-11-05T09:00:00+05:30", "visit_logged", "not a dict"),
        ("2026-11-06T09:00:00+05:30", "task_done", None),
    ]
    for at, typ, data in rows:
        con.execute("insert into events (at, business_id, type, actor, data_json) values (?, 'a', ?, 'system', ?)",
                    (at, typ, json.dumps(data) if data is not None else None))
    con.execute("insert into events (at, business_id, type, actor, data_json) values ('2026-11-07T09:00:00+05:30', 'a', 'pitch_sent', 'system', '{bad json')")
    con.execute("insert into notes (business_id, body, created_at) values ('a', 'Met the owner', '2026-11-08T09:00:00+05:30')")
    con.execute("insert into tasks (business_id, due_at, text, created_at, done_at) values ('a', '2026-11-10', 'Call', '2026-11-09T09:00:00+05:30', '2026-11-10T12:00:00+05:30')")
    con.commit()

    line = [(i["kind"], i["text"]) for i in tasks.timeline(con, "a")]
    assert line == [
        ("done", "Task done: Call"),
        ("task", "Task added: Call"),
        ("note", "Met the owner"),
        ("event", "Visit: "),  # a non-dict payload still shows the event, with no details
        ("event", "Moved from Replied to Meeting"),
        ("event", "Reply sorted as interested (by person)"),
        ("event", "Website checked: no website"),
    ]


def test_forget_removes_tasks_and_notes(con):
    lead(con, "a", email="owner@clinic.in")
    lead(con, "b")
    for bid in ("a", "b"):
        tasks.add_task(con, bid, "Call", TODAY)
        tasks.add_note(con, bid, "Note")
    compliance.forget(con, "owner@clinic.in")
    assert [r[0] for r in con.execute("select business_id from tasks")] == ["b"]
    assert [r[0] for r in con.execute("select business_id from notes")] == ["b"]


# ---- Dashboard ------------------------------------------------------------------------------------------------------

def test_call_tuesday_1100_shows_on_the_board_on_tuesday(con, client):
    """The step's done-when: add "Call Tuesday 11:00" to a lead and see it on the board on Tuesday."""
    lead(con, "a", name="Test Dental")
    r = client.post("/leads/a/tasks", data={"text": "Call", "day": TODAY, "at": "11:00"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/leads/a#tasks"

    board = client.get("/pipeline").text
    assert 'id="due"' in board and "Test Dental</a>: Call" in board and "11:00" in board
    assert "Next: Tue 8 Dec, 11:00, Call" in board  # on the card too
    assert '<small class="due-n" title="Tasks due today or overdue">1 due</small>' in board

    lead_page = client.get("/leads/a").text
    assert 'id="tasks"' in lead_page and 'id="notes"' in lead_page and 'id="timeline"' in lead_page
    assert "Tue 8 Dec, 11:00" in lead_page and "older history isn't included" in lead_page

    tid = con.execute("select id from tasks").fetchone()[0]
    r = client.post(f"/tasks/{tid}/done", data={"back": "board"}, follow_redirects=False)
    assert r.headers["location"] == "/pipeline#due"
    assert "due-n" not in client.get("/pipeline").text
    assert "Task done: Call" in client.get("/leads/a").text


def test_bad_task_input_comes_back_as_a_message(con, client):
    lead(con, "a")
    r = client.post("/leads/a/tasks", data={"text": "Call", "day": ""}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/leads/a?msg=Pick")
    assert con.execute("select count(*) from tasks").fetchone()[0] == 0


def test_done_never_redirects_off_site(con, client):
    lead(con, "a")
    tid = tasks.add_task(con, "a", "Call", TODAY)
    r = client.post(f"/tasks/{tid}/done", data={"back": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/leads/a#tasks"
    assert client.post("/tasks/999/done", follow_redirects=False).headers["location"] == "/pipeline#due"


def test_notes_show_escaped_on_the_timeline(con, client):
    lead(con, "a")
    client.post("/leads/a/notes", data={"body": "<script>alert(1)</script> wants booking"}, follow_redirects=False)
    page = client.get("/leads/a").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; wants booking" in page and "<script>alert(1)" not in page


def test_cross_site_posts_are_refused(con, client):
    lead(con, "a")
    evil = {"Origin": "https://evil.example"}
    assert client.post("/leads/a/tasks", data={"text": "x", "day": TODAY}, headers=evil).status_code == 403
    assert client.post("/leads/a/notes", data={"body": "x"}, headers=evil).status_code == 403
    assert con.execute("select (select count(*) from tasks) + (select count(*) from notes)").fetchone()[0] == 0
