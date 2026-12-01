"""Deals: one per business (quote, payments so far, note, and its proposal). Replaces the old deal columns on leads,
which stay in place, unused (migration 0016 copied them here)."""

from leadscout import db
from leadscout.billing import rupees

# Leads that may have a deal. compliance.purge_stale() keeps every lead in these statuses, so a deal is never purged
# out from under you (it still checks the old leads.quote_inr column, not this table).
DEAL_STATUSES = ("contacted", "replied", "meeting", "proposal", "won", "lost")
NOTE_MAX = 300


class Invalid(ValueError):
    """Bad input; the message says what to fix."""


def get(con, business_id: str):
    return con.execute("select * from deals where business_id = ?", (business_id,)).fetchone()


def ensure(con, business_id: str) -> None:
    """Make the deal row if there isn't one yet. Doesn't commit."""
    con.execute("insert or ignore into deals (business_id, created_at) values (?, ?)", (business_id, db.now()))


def save_amounts(con, business_id: str, quote: str, paid: str, note: str) -> None:
    status = con.execute("select status from leads where business_id = ?", (business_id,)).fetchone()
    if status is None or status["status"] not in DEAL_STATUSES:
        raise Invalid("A deal can only be saved once you've contacted the business.")
    note = note.strip()
    if len(note) > NOTE_MAX:
        raise Invalid(f"Keep the deal note under {NOTE_MAX} characters.")
    ensure(con, business_id)
    con.execute("update deals set quote_inr = ?, paid_inr = ?, note = ? where business_id = ?",
                (rupees(quote), rupees(paid), note or None, business_id))
    con.commit()


DEALS_SQL = """
select b.id, b.name, coalesce(b.locality, b.area) as area, l.status, l.updated_at,
       d.quote_inr, d.paid_inr, d.note, d.won_at, d.status as deal_status, d.sent_at, d.expires_at, d.accepted_at,
       p.name as package
from leads l join businesses b on b.id = l.business_id
left join deals d on d.business_id = b.id left join packages p on p.id = d.package_id
where d.id is not null or l.status in ('won', 'replied', 'meeting', 'proposal')
order by case l.status when 'won' then 0 when 'proposal' then 1 when 'meeting' then 2 when 'replied' then 3 else 4 end,
         l.updated_at desc
"""


def proposal_state(r, now: str) -> str:
    if r["accepted_at"]:
        return "Accepted"
    if r["sent_at"]:
        return "Expired" if r["expires_at"] and r["expires_at"] <= now else "Sent"
    return ""


def page(con) -> tuple[list[dict], dict]:
    """Rows and totals for the Deals page."""
    now = db.now()
    rows = [dict(r) | {"proposal": proposal_state(r, now)} for r in con.execute(DEALS_SQL)]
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
    return rows, totals
