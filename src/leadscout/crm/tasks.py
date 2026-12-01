"""Tasks, notes and one timeline per lead (Phase 4 Step 2).

Tasks and notes live in their own tables and cascade with the business, so forget() removes them. Completing a task logs
task_done with no task text (contract C7). The timeline reads events from both tracks; an event type it doesn't know is
skipped, so new types from either side never break it.
"""

import json
from datetime import date, time

from leadscout import db
from leadscout.compliance import is_suppressed

TASK_MAX = 200
NOTE_MAX = 2000


class Invalid(ValueError):
    """Bad input; the message says what to fix in plain words."""


def today() -> str:
    return db.now()[:10]  # India time, YYYY-MM-DD


def due_value(day: str, at: str = "") -> str:
    """'2026-12-08' and '11:00' -> '2026-12-08T11:00'. The time is optional."""
    try:
        d = date.fromisoformat(day.strip())
    except ValueError:
        raise Invalid("Pick a day for the task.") from None
    if not at.strip():
        return d.isoformat()
    try:
        t = time.fromisoformat(at.strip())
    except ValueError:
        raise Invalid("The time should look like 11:00.") from None
    return f"{d.isoformat()}T{t.strftime('%H:%M')}"


def _business(con, business_id: str) -> None:
    if con.execute("select 1 from businesses where id = ?", (business_id,)).fetchone() is None:
        raise Invalid("No such lead.")


def add_task(con, business_id: str, text: str, day: str, at: str = "") -> int:
    text = " ".join(text.split())
    if not text:
        raise Invalid("Write what to do, e.g. Call about the proposal.")
    if len(text) > TASK_MAX:
        raise Invalid(f"Keep a task under {TASK_MAX} characters; put the details in a note.")
    due = due_value(day, at)
    _business(con, business_id)
    cur = con.execute(
        "insert into tasks (business_id, due_at, text, created_at) values (?, ?, ?, ?)", (business_id, due, text, db.now())
    )
    con.commit()
    return cur.lastrowid


def done_task(con, task_id: int, actor: str = "dashboard") -> str | None:
    """Mark a task done. Returns its business id, or None if there's no such open task (a second click does nothing)."""
    row = con.execute("select business_id from tasks where id = ? and done_at is null", (task_id,)).fetchone()
    if row is None:
        return None
    con.execute("update tasks set done_at = ? where id = ? and done_at is null", (db.now(), task_id))
    db.log_event(con, "task_done", row["business_id"], actor=actor)  # C7: no task text
    con.commit()
    return row["business_id"]


def add_note(con, business_id: str, body: str) -> int:
    body = body.strip()
    if not body:
        raise Invalid("The note is empty.")
    if len(body) > NOTE_MAX:
        raise Invalid(f"Keep a note under {NOTE_MAX} characters.")
    _business(con, business_id)
    cur = con.execute("insert into notes (business_id, body, created_at) values (?, ?, ?)", (business_id, body, db.now()))
    con.commit()
    return cur.lastrowid


def open_tasks(con, business_id: str) -> list:
    return con.execute(
        "select id, due_at, text from tasks where business_id = ? and done_at is null order by due_at, id", (business_id,)
    ).fetchall()


def next_tasks(con) -> dict[str, dict]:
    """The earliest open task for each lead, for the board's cards."""
    out: dict[str, dict] = {}
    for r in con.execute("select business_id, due_at, text from tasks where done_at is null order by due_at, id"):
        out.setdefault(r["business_id"], {"due_at": r["due_at"], "text": r["text"]})
    return out


def _do_not_contact(con, r) -> bool:
    return r["status"] in ("opted_out", "bounced") or is_suppressed(con, r["email"], r["phone"])


def due_today(con) -> list[dict]:
    """Open tasks due today or earlier, oldest first. A lead that opted out or bounced is flagged, never hidden,
    so its task can still be ticked off."""
    day = today()
    rows = con.execute(
        """select t.id, t.business_id, t.due_at, t.text, b.name, b.phone, l.status, l.email
           from tasks t join businesses b on b.id = t.business_id left join leads l on l.business_id = t.business_id
           where t.done_at is null and substr(t.due_at, 1, 10) <= ? order by t.due_at, t.id""",
        (day,),
    ).fetchall()
    return [
        {"id": r["id"], "business_id": r["business_id"], "name": r["name"], "due_at": r["due_at"], "text": r["text"],
         "overdue": r["due_at"][:10] < day, "do_not_contact": _do_not_contact(con, r)}
        for r in rows
    ]


def count_due_today(con) -> int:
    """For the Pipeline nav link: tasks due today or overdue, leaving out leads that must not be contacted."""
    return sum(1 for t in due_today(con) if not t["do_not_contact"])


# ---- Timeline -------------------------------------------------------------------------------------------------------

STAGES = {"replied": "Replied", "meeting": "Meeting", "proposal": "Proposal", "won": "Won", "lost": "Lost"}


def _words(s) -> str:
    return str(s or "").replace("_", " ")


# One line per known event type (contract C7). The data never holds an email, phone or message text.
EVENT_TEXT = {
    "audit_done": lambda d: f"Website checked: {_words(d.get('site_class'))}" if d.get("site_class") else "Website checked",
    "findings_updated": lambda d: f"Website findings updated ({d.get('count', 0)})",
    "pitch_drafted": lambda d: "Pitch drafted",
    "pitch_sent": lambda d: "Pitch sent",
    "reply_received": lambda d: "Reply received",
    "reply_labelled": lambda d: f"Reply sorted as {_words(d.get('label'))}" + (f" (by {d['by']})" if d.get("by") else ""),
    "opted_out": lambda d: f"Opted out ({_words(d.get('reason'))})" if d.get("reason") else "Opted out",
    "visit_logged": lambda d: f"Visit: {_words(d.get('outcome'))}",
    "whatsapp_opened": lambda d: "WhatsApp chat opened",
    "demo_built": lambda d: "Demo site built",
    "demo_published": lambda d: "Demo site put online",
    "demo_viewed": lambda d: "Demo site opened by the business",
    "demo_expired": lambda d: "Demo site expired",
    "stage_changed": lambda d: f"Moved from {STAGES.get(d.get('from'), _words(d.get('from')))} to {STAGES.get(d.get('to'), _words(d.get('to')))}",
    "proposal_sent": lambda d: "Proposal sent",
    "proposal_accepted": lambda d: "Proposal accepted",
    "invoice_sent": lambda d: "Invoice sent",
    "invoice_paid": lambda d: "Invoice paid",
    # task_done is shown from the tasks table instead, with the task's text.
}


def timeline(con, business_id: str) -> list[dict]:
    """Events for this lead from both tracks, plus its notes and tasks, newest first. Unknown event types are skipped."""
    items = []
    for r in con.execute("select at, type, data_json from events where business_id = ?", (business_id,)):
        fmt = EVENT_TEXT.get(r["type"])
        if fmt is None:
            continue
        try:
            data = json.loads(r["data_json"]) if r["data_json"] else {}
            text = fmt(data if isinstance(data, dict) else {})
        except (ValueError, TypeError):
            continue  # a malformed event shouldn't hide the rest of the timeline
        items.append({"at": r["at"], "kind": "event", "text": text})
    for r in con.execute("select created_at, body from notes where business_id = ?", (business_id,)):
        items.append({"at": r["created_at"], "kind": "note", "text": r["body"]})
    for r in con.execute("select created_at, done_at, due_at, text from tasks where business_id = ?", (business_id,)):
        items.append({"at": r["created_at"], "kind": "task", "text": f"Task added: {r['text']}", "due_at": r["due_at"]})
        if r["done_at"]:
            items.append({"at": r["done_at"], "kind": "done", "text": f"Task done: {r['text']}"})
    items.sort(key=lambda i: i["at"], reverse=True)
    return items


def panel(con, business_id: str) -> dict:
    """Everything the lead page's Tasks, Notes and Timeline panel shows."""
    return {"tasks": open_tasks(con, business_id), "timeline": timeline(con, business_id), "today": today()}
