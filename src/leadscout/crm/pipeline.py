"""The pipeline board: leads that replied, moving through meeting and proposal to won or lost (contract C6).

Show & close sets meeting, proposal, won and lost, and only from replied, meeting or proposal. Won and lost are the end:
a card there doesn't move again. A lead that opted out, bounced or is on the suppression list never moves.
"""

from leadscout import db
from leadscout.compliance import is_suppressed

COLUMNS = ["replied", "meeting", "proposal", "won", "lost"]
MOVABLE = ("replied", "meeting", "proposal")  # the stages a card may leave (C6)
TARGETS = ("meeting", "proposal", "won", "lost")  # the stages a card may go to (C6)
OUT = ("opted_out", "bounced")  # left the pipeline; shown read-only

LABELS = {"replied": "Replied", "meeting": "Meeting", "proposal": "Proposal", "won": "Won", "lost": "Lost"}


class MoveRefused(ValueError):
    """The move isn't allowed; the message says why in plain words."""


def blocked(con, business_id: str) -> bool:
    """Opted out, bounced, or the email or phone is suppressed (a bounce counts here too)."""
    r = con.execute(
        "select l.status, l.email, b.phone from leads l join businesses b on b.id = l.business_id where l.business_id = ?", (business_id,)
    ).fetchone()
    return r is not None and (r["status"] in OUT or is_suppressed(con, r["email"], r["phone"]))


def move(con, business_id: str, to: str, actor: str = "dashboard") -> str:
    """Move a lead to another stage. Returns the stage it came from. Raises MoveRefused if the move isn't allowed.

    The update re-checks the current stage, so two clicks at once can't both move it. Moving to won sets won_at.
    Logs stage_changed with the two stages only (C7).
    """
    if to not in TARGETS:
        raise MoveRefused("A lead can only move to Meeting, Proposal, Won or Lost.")
    row = con.execute("select status from leads where business_id = ?", (business_id,)).fetchone()
    if row is None:
        raise MoveRefused("No such lead.")
    old = row["status"]
    if blocked(con, business_id):
        raise MoveRefused("This lead opted out or bounced, so it stays where it is.")
    if old not in MOVABLE:
        raise MoveRefused(f"Only leads in Replied, Meeting or Proposal can move; this one is {old.replace('_', ' ')}.")
    if old == to:
        raise MoveRefused(f"Already in {LABELS[to]}.")
    stamp = db.now()
    cur = con.execute(
        """update leads set status = ?, updated_at = ?, won_at = case when ? = 'won' then ? else won_at end
           where business_id = ? and status = ?""",
        (to, stamp, to, stamp, business_id, old),
    )
    if cur.rowcount != 1:
        con.rollback()
        raise MoveRefused("This lead changed while you were moving it. Reload and try again.")
    if to == "won":  # the deal keeps the day it was won too, for the revenue report (billing/deals.py)
        con.execute("update deals set won_at = coalesce(won_at, ?) where business_id = ?", (stamp, business_id))
    db.log_event(con, "stage_changed", business_id, actor=actor, **{"from": old, "to": to})
    con.commit()
    return old


BOARD_SQL = f"""
select b.id, b.name, coalesce(b.locality, b.city, b.area) as area, l.status, l.email, b.phone, l.updated_at,
       d.url as demo_url, d.built_at as demo_built, d.expires_at as demo_expires, d.view_count as demo_views
from leads l join businesses b on b.id = l.business_id
left join demos d on d.business_id = b.id
where l.status in ({", ".join(f"'{s}'" for s in COLUMNS)})
   or (l.status in ({", ".join(f"'{s}'" for s in OUT)}) and exists (select 1 from replies r where r.business_id = b.id and r.kind = 'replied'))
order by l.updated_at desc
"""


def demo_status(r, now: str) -> str:
    """Contract C1, in words for a card."""
    if not r["demo_built"]:
        return "No demo"
    if r["demo_expires"] <= now:
        return "Demo expired"
    if not r["demo_url"]:
        return "Demo built, not online"
    if r["demo_views"]:
        return f"Demo viewed {r['demo_views']}×"
    return "Demo online, not opened yet"


def board(con) -> dict[str, list[dict]]:
    """Cards per column, newest change first, plus "out": leads that replied and then opted out or bounced (read-only)."""
    now = db.now()
    cols: dict[str, list[dict]] = {c: [] for c in COLUMNS + ["out"]}
    for r in con.execute(BOARD_SQL):
        locked = r["status"] in OUT or is_suppressed(con, r["email"], r["phone"])
        card = {
            "id": r["id"], "name": r["name"], "area": r["area"], "status": r["status"], "demo": demo_status(r, now),
            "locked": locked, "movable": not locked and r["status"] in MOVABLE,
        }
        cols["out" if r["status"] in OUT else r["status"]].append(card)
    return cols
