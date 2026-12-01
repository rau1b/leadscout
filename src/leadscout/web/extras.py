"""Dashboard routes for sending and hiding wrong-category leads. Replies are in replies.py; deals in billing.py."""

from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import config, db
from leadscout.db import now
from leadscout.web.app import app, sending_ctx, tpl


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


# ---- Deals ----------------------------------------------------------------------------------
# The Deals page and the deal form live in web/billing.py (Show & close). inr is shared by many templates.

from leadscout.billing import inr, rupees  # noqa: E402,F401 (rupees: tests import it from here)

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
