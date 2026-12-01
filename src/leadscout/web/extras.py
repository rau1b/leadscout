"""Dashboard routes for sending, deals and hiding wrong-category leads. Replies are in replies.py."""

from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import config, db
from leadscout.compliance import lead_is_suppressed
from leadscout.db import now
from leadscout.web.app import app, ctx, lead_row, sending_ctx, tpl

def _gmail():
    from leadscout.mailer.gmail import Gmail

    try:
        return Gmail()
    except RuntimeError as e:
        raise ValueError(str(e)) from e  # not logged in, or the login expired: the message says what to run


# ---- Sending from the dashboard ------------------------------------------------------------


@app.post("/send/start")
def send_start():
    from leadscout.web import sending

    con = db.connect()
    why = sending.block_reason(con, config.load())
    if why:  # the button is disabled then, but check here too
        return RedirectResponse(f"/?msg={quote(why)}", status_code=303)
    try:
        gm = _gmail()
    except ValueError as e:
        return RedirectResponse(f"/?msg={quote(str(e))}", status_code=303)
    msg = "Sending started. It stops by itself at the daily cap, the end of the window or a bounce spike." if sending.start(gm) else "Already sending."
    return RedirectResponse(f"/?msg={quote(msg)}", status_code=303)


@app.post("/send/stop")
def send_stop():
    from leadscout.web import sending

    sending.stop()
    return RedirectResponse(f"/?msg={quote('Stopping. Nothing more goes out after the email in hand.')}", status_code=303)


@app.get("/send/status", response_class=HTMLResponse)
def send_status(request: Request):
    """The sending block alone, polled while a run is going. When the run ends, reload the page to update the slots."""
    from leadscout.web import sending

    con = db.connect()
    resp = tpl.TemplateResponse(request, "_sending.html", {"request": request, **sending_ctx(con, config.load())})
    if not sending.running():
        resp.headers["HX-Refresh"] = "true"
    return resp


@app.post("/send/resolve")
def send_resolve():
    from leadscout.mailer.sender import resolve_stuck

    con = db.connect()
    try:
        counts = resolve_stuck(con, _gmail())
    except ValueError as e:
        return RedirectResponse(f"/?msg={quote(str(e))}", status_code=303)
    except Exception:
        return RedirectResponse(f"/?msg={quote('Could not reach Gmail. Nothing was changed; try again in a minute.')}", status_code=303)
    msg = f"Checked Gmail: {counts['recorded']} had gone out and are now recorded, {counts['released']} had not and are back in the queue."
    return RedirectResponse(f"/?msg={quote(msg)}", status_code=303)


# ---- Deals ---------------------------------------------------------------------------------

def rupees(text: str) -> int | None:
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else None


@app.post("/leads/{lead_id}/deal")
def save_deal(lead_id: str, quote_inr: str = Form(""), paid_inr: str = Form(""), deal_note: str = Form(""), status: str = Form("")):
    """Saves the amounts and note. The only stage change here is "They replied" for a contacted lead; meeting, proposal,
    won and lost go through the pipeline board (crm/pipeline.py), which checks the move and logs stage_changed (C6, C7)."""
    con = db.connect()
    lead_row(lead_id)
    con.execute(
        "update leads set quote_inr = ?, paid_inr = ?, deal_note = ?, updated_at = ? where business_id = ?",
        (rupees(quote_inr), rupees(paid_inr), deal_note.strip() or None, now(), lead_id),
    )
    if status == "replied" and not lead_is_suppressed(con, lead_id):
        con.execute("update leads set status = 'replied' where business_id = ? and status = 'contacted'", (lead_id,))
    con.commit()
    return RedirectResponse(f"/leads/{lead_id}?saved=deal#deal", status_code=303)


@app.get("/deals", response_class=HTMLResponse)
def deals(request: Request):
    con = db.connect()
    rows = con.execute(
        """select b.id, b.name, b.area, l.status, l.quote_inr, l.paid_inr, l.deal_note, l.won_at, l.updated_at
           from leads l join businesses b on b.id = l.business_id
           where l.quote_inr is not null or l.paid_inr is not null or l.status in ('won', 'replied', 'meeting', 'proposal')
           order by case l.status when 'won' then 0 when 'proposal' then 1 when 'meeting' then 2 when 'replied' then 3 else 4 end, l.updated_at desc"""
    ).fetchall()
    won = [r for r in rows if r["status"] == "won"]
    talking = [r for r in rows if r["status"] in ("replied", "meeting", "proposal")]
    totals = {
        "won": len(won),
        "won_value": sum(r["quote_inr"] or 0 for r in won),
        "paid": sum(r["paid_inr"] or 0 for r in rows),
        "due": sum(max((r["quote_inr"] or 0) - (r["paid_inr"] or 0), 0) for r in won),
        "talking": len(talking),
        "talking_value": sum(r["quote_inr"] or 0 for r in talking),
    }
    return tpl.TemplateResponse(request, "deals.html", ctx(request, nav="deals", rows=rows, t=totals))


def inr(n) -> str:
    """Indian digit grouping: 125000 -> ₹1,25,000."""
    if n is None:
        return ""
    s = str(int(n))
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return "₹" + ",".join(groups + [tail])


tpl.env.filters["inr"] = inr


# ---- Hide wrong-category leads -------------------------------------------------------------

@app.post("/leads/{lead_id}/hide")
def hide(lead_id: str, back: str = Form("")):
    con = db.connect()
    con.execute(
        "update leads set status = 'hidden', updated_at = ? where business_id = ? and status in ('new', 'drafted', 'approved', 'excluded')",
        (now(), lead_id),
    )
    con.commit()
    return RedirectResponse(local_path(back) or f"/leads/{lead_id}", status_code=303)


def local_path(url: str) -> str | None:
    """`url` if it stays on this dashboard. "//evil.in" and "/\\evil.in" are other sites to a browser."""
    if url.startswith("/") and not url.startswith(("//", "/\\")) and "\\" not in url:
        return url
    return None


@app.post("/leads/{lead_id}/unhide")
def unhide(lead_id: str):
    from leadscout.scoring import score_all

    con = db.connect()
    con.execute("update leads set status = 'new', updated_at = ? where business_id = ? and status = 'hidden'", (now(), lead_id))
    con.commit()
    score_all(con, config.load(), only=lead_id)  # back to new or excluded, on its merits
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)
