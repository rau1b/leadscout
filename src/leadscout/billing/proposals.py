"""Hosted proposals (Phase 4 Step 3): a static page on the preview host at /p/<slug>/ with the package, the price, the
timeline, the demo link (contract C1) and an Accept button; a thank-you page at /p/<slug>/thanks/.

- send() renders both pages into data/proposals/<slug>/, deploys through the preview host's publish(), and only when that
  worked records the deal as sent, logs proposal_sent and moves the lead to Proposal. A failed deploy changes nothing.
- The Worker records an accept as slug + time only; `leadscout demos sync` hands it to apply_accept(), which sets
  deals.accepted_at, logs proposal_accepted and moves the lead to Won (contract C6, actor preview-host).
- Every publish re-adds each live proposal (not expired, lead not lost, opted out or suppressed), so a demo publish
  never takes proposals down, and an expired or forgotten one comes down with the next deploy (contract C8).
"""

import json
import secrets
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from leadscout import db, demos
from leadscout.billing import deals, inr, packages, rupees
from leadscout.crm import pipeline

EXPIRES_AFTER_DAYS = 30
TIMELINE_MAX = 60
SENDABLE = ("replied", "meeting", "proposal")  # C6: the stages a lead may move to Proposal from (or stay in)
OFFLINE = ("lost", "opted_out", "bounced")  # a proposal for these comes off the host

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(default=True, default_for_string=True),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
_env.filters["inr"] = inr

# Slugs a send() in progress still needs on disk: the proposal that's online now must survive the deploy's orphan sweep,
# or a failed re-send would delete its page while the deal row still points at it.
_in_flight: set[str] = set()


class Refused(ValueError):
    """The proposal can't be sent; the message says why in plain words."""


def folder(con) -> Path | None:
    """data/proposals/ beside this database file. None for an in-memory database."""
    f = db.file_of(con)
    return f.parent / "proposals" if str(f) else None


def _live_demo(con, business_id: str, now: str) -> str | None:
    """The demo link, only when it's online and not expired (contract C1)."""
    r = con.execute("select url, expires_at from demos where business_id = ?", (business_id,)).fetchone()
    return r["url"] if r and r["url"] and r["expires_at"] > now else None


def render(*, business: str, package: dict, price: int, timeline: str, expires_at: str, demo_url: str | None,
           slug: str, sender: dict) -> tuple[str, str]:
    """(proposal page, thank-you page). Only what the studio offers and the business's name: no other lead data."""
    us = demos.studio_of(sender)
    valid = datetime.fromisoformat(expires_at)
    args = {"business": business, "package": package, "price": price, "timeline": timeline, "demo_url": demo_url,
            "slug": slug, "us": us, "valid_until": f"{valid.day} {valid:%B %Y}"}
    return _env.get_template("proposal.html.j2").render(**args), _env.get_template("thanks.html.j2").render(**args)


def live(con, include: str | None = None) -> list[str]:
    """Slugs of the proposals that belong on the host now. `include` adds the one being sent, before it counts as sent."""
    root = folder(con)
    if root is None:
        return []
    now = db.now()
    out = []
    rows = con.execute(
        """select d.proposal_slug as slug, d.business_id, d.status, d.expires_at, l.status as lead_status
           from deals d left join leads l on l.business_id = d.business_id
           where d.proposal_slug is not null and d.expires_at > ?""",
        (now,),
    ).fetchall()
    for r in rows:
        if r["status"] == "open" and r["slug"] != include:
            continue  # its deploy failed or never ran
        if r["lead_status"] in OFFLINE or pipeline.blocked(con, r["business_id"]):
            continue
        if (root / r["slug"] / "index.html").exists():
            out.append(r["slug"])
    return out


def remove_orphans(con) -> int:
    """Delete proposal folders whose deal is gone (forgotten or purged business) or that a newer proposal replaced."""
    root = folder(con)
    if root is None or not root.exists():
        return 0
    keep = {r[0] for r in con.execute("select proposal_slug from deals where proposal_slug is not null")} | _in_flight
    gone = [d for d in root.iterdir() if d.is_dir() and d.name not in keep]
    for d in gone:
        shutil.rmtree(d, ignore_errors=True)
    return len(gone)


def send(con, cfg, business_id: str, package_id: int, timeline: str, price: str = "", publish=None,
         actor: str = "dashboard") -> str:
    """Publish a proposal for this lead. Returns its URL. Raises Refused (nothing changed) when it can't."""
    from leadscout.demos import preview

    lead = con.execute(
        "select l.status, b.name from leads l join businesses b on b.id = l.business_id where l.business_id = ?", (business_id,)
    ).fetchone()
    if lead is None:
        raise Refused("No such lead.")
    if pipeline.blocked(con, business_id):
        raise Refused("This lead opted out or bounced, so no proposal goes to them.")
    if lead["status"] not in SENDABLE:
        raise Refused("A proposal goes to a lead in Replied, Meeting or Proposal.")
    old = deals.get(con, business_id)
    if old is not None and old["status"] == "accepted":
        raise Refused("They already accepted a proposal.")
    pkg = packages.get(con, package_id) if package_id else None
    if pkg is None or not pkg["active"]:
        raise Refused("Pick one of your active packages.")
    timeline = " ".join(timeline.split())
    if not timeline:
        raise Refused("Say how long it takes, e.g. 2 weeks.")
    if len(timeline) > TIMELINE_MAX:
        raise Refused(f"Keep the timeline under {TIMELINE_MAX} characters.")
    amount = rupees(price) or pkg["price_inr"]
    if problem := preview.publish_problem(cfg):
        raise Refused(f"The preview host isn't set up yet: {problem}")
    s = preview.settings(cfg)

    now = datetime.fromisoformat(db.now())
    slug = secrets.token_urlsafe(16)
    expires_at = (now + timedelta(days=EXPIRES_AFTER_DAYS)).isoformat(timespec="seconds")
    package = dict(pkg) | {"inclusions": json.loads(pkg["inclusions_json"] or "[]")}
    page, thanks = render(business=lead["name"], package=package, price=amount, timeline=timeline, expires_at=expires_at,
                          demo_url=_live_demo(con, business_id, now.isoformat(timespec="seconds")), slug=slug, sender=cfg.sender)
    root = folder(con)
    (root / slug / "thanks").mkdir(parents=True)
    (root / slug / "index.html").write_text(page, encoding="utf-8")
    (root / slug / "thanks" / "index.html").write_text(thanks, encoding="utf-8")

    deals.ensure(con, business_id)
    before = dict(deals.get(con, business_id))
    con.execute(
        """update deals set package_id = ?, quote_inr = ?, timeline = ?, proposal_slug = ?, expires_at = ?, status = 'open',
           sent_at = null where business_id = ?""",
        (pkg["id"], amount, timeline, slug, expires_at, business_id),
    )
    con.commit()
    keep = {before["proposal_slug"]} - {None}
    _in_flight.update(keep)
    try:
        (publish or preview.publish)(con, cfg, actor=actor, include_proposal=slug)
    except preview.PreviewError as e:
        con.execute(
            """update deals set package_id = ?, quote_inr = ?, timeline = ?, proposal_slug = ?, expires_at = ?, status = ?,
               sent_at = ? where business_id = ?""",
            (before["package_id"], before["quote_inr"], before["timeline"], before["proposal_slug"], before["expires_at"],
             before["status"], before["sent_at"], business_id),
        )
        con.commit()
        shutil.rmtree(root / slug, ignore_errors=True)
        raise Refused(f"Couldn't put the proposal online, so nothing was sent: {e}") from None
    finally:
        _in_flight.difference_update(keep)

    con.execute("update deals set status = 'sent', sent_at = ? where business_id = ?", (db.now(), business_id))
    db.log_event(con, "proposal_sent", business_id, actor=actor, package_id=pkg["id"])  # C7: no price or text
    con.commit()
    remove_orphans(con)  # the proposal this one replaced
    if lead["status"] != "proposal":
        try:
            pipeline.move(con, business_id, "proposal", actor=actor)
        except pipeline.MoveRefused:
            pass  # changed meanwhile; the proposal is online either way
    return f"{s['base_url']}/p/{slug}/"


def apply_accept(con, slug: str, at: str) -> str | None:
    """An accept from the preview host. Returns a note when it couldn't be applied in full, else None."""
    d = con.execute("select business_id, accepted_at, expires_at from deals where proposal_slug = ?", (slug,)).fetchone()
    if d is None:
        return "no such proposal (forgotten or replaced)"
    if d["accepted_at"]:
        return "already accepted"
    con.execute("update deals set accepted_at = ?, status = 'accepted' where proposal_slug = ?", (at, slug))
    db.log_event(con, "proposal_accepted", d["business_id"], actor="preview-host")
    con.commit()
    if d["expires_at"] and at > d["expires_at"]:
        # The page can stay up until the next publish; an offer past its date doesn't win the deal on its own.
        return "accepted after the offer expired: check the price still stands, then move it to Won yourself"
    try:
        pipeline.move(con, d["business_id"], "won", actor="preview-host")
    except pipeline.MoveRefused as e:
        return f"accepted, but the lead didn't move to Won: {e}"
    return None
