"""WhatsApp queue (Phase 3 Step 6), by hand only: who to message, in three lists, each with an honest prefilled text.
"Open chat" goes through POST /leads/{id}/whatsapp in web/app.py, which counts it against the daily cap (not for
leads who said yes) and hands over a wa.me link. Nothing is ever sent automatically: no WhatsApp Web, no API.
Registered by one import line in web/app.py."""

from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import compliance, config, db
from leadscout.audit import findings
from leadscout.mailer.sender import today_ist
from leadscout.web import report  # module, not names: report.py imports app.py, which imports this file
from leadscout.web.app import app, ctx, tpl, whatsapp_cap, whatsapp_today

SECTIONS = ("said_yes", "met", "cold")
QUEUE = """
select b.id, b.name, b.phone, l.status, l.score, p.whatsapp as pitch_whatsapp,
       exists(select 1 from replies x where x.business_id = b.id and x.kind = 'replied')
         or exists(select 1 from visits v where v.business_id = b.id and v.outcome = 'interested') as said_yes,
       exists(select 1 from visits v where v.business_id = b.id and v.outcome = 'visited') as met,
       (select max(v.visited_at) from visits v where v.business_id = b.id and v.outcome = 'visited') as visited_at,
       exists(select 1 from visits v where v.business_id = b.id and v.outcome in ('not_interested', 'do_not_contact')) as said_no,
       exists(select 1 from outreach o where o.business_id = b.id and o.channel = 'whatsapp') as chatted
from leads l join businesses b on b.id = l.business_id left join pitches p on p.business_id = b.id
where b.phone_type = 'mobile' and b.phone is not null
  and l.status not in ('opted_out', 'bounced', 'meeting', 'proposal', 'won', 'lost')
"""


def _section(r) -> str | None:
    if r["said_no"]:
        return None  # "not interested" or "don't contact me" in person keeps them off every list
    if r["said_yes"]:
        return "said_yes"
    if r["chatted"]:
        return None
    if r["met"]:
        return "met"
    if r["pitch_whatsapp"] and r["status"] not in ("excluded", "hidden"):
        return "cold"
    return None


def queue(con) -> dict[str, list[dict]]:
    """{section: leads}, best score first. Suppressed numbers never appear."""
    out = {s: [] for s in SECTIONS}
    for r in con.execute(QUEUE + " order by l.score desc, b.name"):
        if (s := _section(r)) and not compliance.lead_is_suppressed(con, r["id"]):
            out[s].append(dict(r))
    return out


def lead_entry(con, business_id: str) -> tuple[dict | None, str | None]:
    """(this lead's queue row, its section), or (None, None) when it's on no list."""
    r = con.execute(QUEUE + " and b.id = ?", (business_id,)).fetchone()
    s = _section(r) if r and not compliance.lead_is_suppressed(con, business_id) else None
    return (dict(r), s) if s else (None, None)


def message(con, cfg, r, section: str) -> str:
    """The prefilled text: short, honest, and only measured facts. You can still edit it in WhatsApp."""
    s = cfg.sender
    hi = f"Hi {r['name']}, this is {s.get('name')} from {s.get('business')}."
    if section == "said_yes":
        return hi + " Following up on our chat. Can I send you the details here?"
    if section == "met":
        top = report.items(findings.latest(con, r["id"]).get(r["id"], []))[:1]
        found = f" As promised, here's the main point from your report: {top[0]['label']}" + (
            f": {top[0]['value']}." if top[0]["value"] else ".") if top else ""
        met_today = (r["visited_at"] or "")[:10] == today_ist().isoformat()  # visited_at is IST, from db.now()
        return hi + (" Good to meet you today." if met_today else " Thanks for your time when I visited.") + found
    return r["pitch_whatsapp"]  # cold: the drafted pitch's WhatsApp text, unchanged


@app.get("/whatsapp", response_class=HTMLResponse)
def whatsapp_page(request: Request, msg: str = ""):
    con, cfg = db.connect(), config.load()
    q = queue(con)
    rows = {s: [{**r, "text": message(con, cfg, r, s)} for r in q[s]] for s in SECTIONS}
    done, cap = whatsapp_today(con), whatsapp_cap(cfg)
    return tpl.TemplateResponse(request, "whatsapp.html", ctx(request, nav="whatsapp", rows=rows, wa_done=done, wa_cap=cap,
                                                              capped=done >= cap, msg=msg))


@app.post("/whatsapp/{lead_id}/no")
def said_no(lead_id: str):
    con = db.connect()
    if not compliance.opt_out_business(con, lead_id, "whatsapp no", actor="dashboard"):
        return RedirectResponse(f"/whatsapp?msg={quote('No such lead.')}", status_code=303)
    return RedirectResponse(f"/whatsapp?msg={quote('Opted out for good: they will never be contacted again.')}", status_code=303)
