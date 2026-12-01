"""Dashboard area for the pipeline (Show & close): the board (Replied, Meeting, Proposal, Won, Lost), a Due today list,
and each lead's Tasks, Notes and Timeline panel.

Registered by one import line in web/app.py. Cards move by drag (Alpine.js) or by a plain button; both post the same form.
The lead page shows the panel through one include line ({% include "_crm_lead.html" %}); the partial gets its data from
the crm_panel() template function below, so app.py's lead route doesn't change.
"""

from datetime import datetime
from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import db
from leadscout.crm import pipeline, tasks
from leadscout.web.app import STATUS_LABELS, app, ctx, tpl

# app.py's labels predate meeting and proposal (C6). Same dict the templates read, so every page's status chip gets them.
STATUS_LABELS.setdefault("meeting", "Meeting")
STATUS_LABELS.setdefault("proposal", "Proposal")


def when(due: str) -> str:
    """'2026-12-08T11:00' -> 'Tue 8 Dec, 11:00'; '2026-12-08' -> 'Tue 8 Dec'."""
    if not due:
        return ""
    d = datetime.fromisoformat(due)
    text = f"{d:%a} {d.day} {d:%b}"
    return f"{text}, {due[11:16]}" if len(due) > 10 else text


tpl.env.filters["when"] = when
tpl.env.globals["crm_panel"] = lambda business_id: tasks.panel(db.connect(), business_id)
tpl.env.globals["tasks_due_today"] = lambda: tasks.count_due_today(db.connect())


@app.get("/pipeline", response_class=HTMLResponse)
def pipeline_page(request: Request, error: str = ""):
    con = db.connect()
    cols = pipeline.board(con)
    nxt = tasks.next_tasks(con)
    for cards in cols.values():
        for c in cards:
            c["next_task"] = nxt.get(c["id"])
    return tpl.TemplateResponse(
        request, "pipeline.html",
        ctx(request, nav="pipeline", cols=cols, columns=pipeline.COLUMNS, labels=pipeline.LABELS, targets=pipeline.TARGETS,
            due=tasks.due_today(con), error=error),
    )


@app.post("/pipeline/{lead_id}/move")
def pipeline_move(lead_id: str, to: str = Form("")):
    try:
        pipeline.move(db.connect(), lead_id, to, actor="dashboard")
    except pipeline.MoveRefused as e:
        return RedirectResponse(f"/pipeline?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/pipeline#card-{quote(lead_id)}", status_code=303)


# ---- Tasks and notes ------------------------------------------------------------------------------------------------

def _back_to_lead(lead_id: str, anchor: str, msg: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else ""
    return RedirectResponse(f"/leads/{quote(lead_id)}{q}#{anchor}", status_code=303)


@app.post("/leads/{lead_id}/tasks")
def add_task(lead_id: str, text: str = Form(""), day: str = Form(""), at: str = Form("")):
    try:
        tasks.add_task(db.connect(), lead_id, text, day, at)
    except tasks.Invalid as e:
        return _back_to_lead(lead_id, "tasks", str(e))
    return _back_to_lead(lead_id, "tasks")


@app.post("/tasks/{task_id}/done")
def task_done(task_id: int, back: str = Form("lead")):
    """back is "board" or "lead"; it picks one of two fixed places, never a URL from the form."""
    bid = tasks.done_task(db.connect(), task_id)
    if back == "board" or bid is None:
        return RedirectResponse("/pipeline#due", status_code=303)
    return _back_to_lead(bid, "tasks")


@app.post("/leads/{lead_id}/notes")
def add_note(lead_id: str, body: str = Form("")):
    try:
        tasks.add_note(db.connect(), lead_id, body)
    except tasks.Invalid as e:
        return _back_to_lead(lead_id, "notes", str(e))
    return _back_to_lead(lead_id, "notes")
