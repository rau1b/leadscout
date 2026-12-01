"""Replies page (Find & qualify): each reply's label, who set it, and your final say. Moved here from extras.py.
Registered by one import line in web/app.py."""

from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import config, db
from leadscout.db import now
from leadscout.mailer import reply_labels
from leadscout.web import extras  # module, not names: tests swap extras._gmail
from leadscout.web.app import app, ctx, tpl

REPLY_SQL = """
select b.id, b.name, b.category, b.area, l.status, l.email, l.score,
       r.gmail_id, r.body as last_body, r.received_at as last_at, r.kind as last_kind, x.label, x.by as label_by,
       (select count(*) from replies where business_id = b.id) as n_replies,
       (select max(sent_at) from outreach where business_id = b.id and kind = 'reply') as answered_at
from leads l join businesses b on b.id = l.business_id
join replies r on r.gmail_id = (select gmail_id from replies where business_id = b.id order by received_at desc limit 1)
left join reply_labels x on x.gmail_id = r.gmail_id
"""
BY = {"rule": "the rules", "claude": "Claude (a suggestion)", "person": "you"}


@app.get("/replies", response_class=HTMLResponse)
def replies_page(request: Request, msg: str = ""):
    con = db.connect()
    # Auto-replies are listed too, so you can correct one that a person actually wrote.
    rows = con.execute(REPLY_SQL + " where r.kind in ('replied', 'auto_reply') or l.status in ('replied', 'meeting', 'proposal', 'won')"
                       " order by r.received_at desc").fetchall()
    return tpl.TemplateResponse(request, "replies.html", ctx(
        request, nav="replies", rows=rows, msg=msg, last_check=db.get_meta(con, "last_inbox_check"),
        labels=reply_labels.LABELS, label_names=reply_labels.NAMES, by_names=BY,
    ))


@app.post("/replies/label")
def label_reply(gmail_id: str = Form(...), label: str = Form(...)):
    """Confirm or change a reply's label. Your choice always wins."""
    con = db.connect()
    problem = reply_labels.set_by_person(con, gmail_id, label)
    msg = problem or f"Saved: {reply_labels.NAMES[label]}."
    return RedirectResponse(f"/replies?msg={quote(msg)}", status_code=303)


@app.post("/replies/check")
def check_inbox():
    from leadscout.mailer.sender import check_replies

    con = db.connect()
    try:
        counts = check_replies(con, config.load(), extras._gmail())
    except ValueError as e:
        return RedirectResponse(f"/replies?msg={quote(str(e))}", status_code=303)
    db.set_meta(con, "last_inbox_check", now())
    found = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items() if n) or "no new replies"
    return RedirectResponse(f"/replies?msg={quote('Inbox checked: ' + found + '.')}", status_code=303)


@app.post("/leads/{lead_id}/reply")
def send_reply_route(lead_id: str, body: str = Form(...)):
    from leadscout.mailer.sender import send_reply
    from leadscout.pitch.quick_replies import unfilled

    con = db.connect()
    cfg = config.load()
    missing = unfilled(body)
    problem = config.sender_problem(cfg)
    if problem:
        return RedirectResponse(f"/leads/{lead_id}?msg={quote(problem)}#reply", status_code=303)
    if missing:
        msg = "Fill in " + ", ".join(missing) + " before sending."
        return RedirectResponse(f"/leads/{lead_id}?msg={quote(msg)}#reply", status_code=303)
    try:
        send_reply(con, cfg, extras._gmail(), lead_id, body.strip())
    except ValueError as e:
        return RedirectResponse(f"/leads/{lead_id}?msg={quote(str(e))}#reply", status_code=303)
    return RedirectResponse(f"/leads/{lead_id}?saved=replied#reply", status_code=303)
