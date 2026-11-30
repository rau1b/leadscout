"""Dashboard area for the pipeline board (Show & close): Replied, Meeting, Proposal, Won, Lost.
Registered by one import line in web/app.py. Cards move by drag (Alpine.js) or by a plain button; both post the same form."""

from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import db
from leadscout.crm import pipeline
from leadscout.web.app import STATUS_LABELS, app, ctx, tpl

# app.py's labels predate meeting and proposal (C6). Same dict the templates read, so every page's status chip gets them.
STATUS_LABELS.setdefault("meeting", "Meeting")
STATUS_LABELS.setdefault("proposal", "Proposal")


@app.get("/pipeline", response_class=HTMLResponse)
def pipeline_page(request: Request, error: str = ""):
    con = db.connect()
    cols = pipeline.board(con)
    return tpl.TemplateResponse(
        request, "pipeline.html",
        ctx(request, nav="pipeline", cols=cols, columns=pipeline.COLUMNS, labels=pipeline.LABELS, targets=pipeline.TARGETS, error=error),
    )


@app.post("/pipeline/{lead_id}/move")
def pipeline_move(lead_id: str, to: str = Form("")):
    try:
        pipeline.move(db.connect(), lead_id, to, actor="dashboard")
    except pipeline.MoveRefused as e:
        return RedirectResponse(f"/pipeline?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/pipeline#card-{quote(lead_id)}", status_code=303)
