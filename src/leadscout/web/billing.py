"""Dashboard area for billing (Show & close): Packages, the Deals page, each lead's Deal panel and its proposal.

Registered by one import line in web/app.py. The lead page shows the Deal panel through one include line
({% include "_deal.html" %}); the partial gets its data from the deal_panel() template function below, so app.py's lead
route doesn't change. The Deals page and the deal form moved here from web/extras.py (docs/TRACKS.md: shared files move
into a track's own files when that track next changes them).
"""

from urllib.parse import quote

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import config, db
from leadscout.billing import deals, packages, proposals
from leadscout.crm import pipeline
from leadscout.demos import preview
from leadscout.compliance import lead_is_suppressed
from leadscout.web.app import app, ctx, lead_row, tpl


def deal_panel(business_id: str, status: str) -> dict:
    con = db.connect()
    d = deals.get(con, business_id)
    now = db.now()
    base = preview.settings(config.load())["base_url"]
    sendable = status in proposals.SENDABLE and not pipeline.blocked(con, business_id) and not (d and d["status"] == "accepted")
    return {
        "deal": d,
        "show": status in deals.DEAL_STATUSES or d is not None,
        "editable": status in deals.DEAL_STATUSES,
        "packages": packages.all_(con, active_only=True) if sendable else [],
        "sendable": sendable,
        "proposal": d["status"] if d and d["sent_at"] else None,
        "proposal_url": f"{base}/p/{d['proposal_slug']}/" if d and d["sent_at"] and base else None,
        "expired": bool(d and d["sent_at"] and d["expires_at"] and d["expires_at"] <= now),
    }


tpl.env.globals["deal_panel"] = deal_panel


def _back_to_lead(lead_id: str, msg: str = "", saved: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else (f"?saved={saved}" if saved else "")
    return RedirectResponse(f"/leads/{quote(lead_id)}{q}#deal", status_code=303)


# ---- Deal form and proposal (lead page) ---------------------------------------------------------------------------------

@app.post("/leads/{lead_id}/deal")
def save_deal(lead_id: str, quote_inr: str = Form(""), paid_inr: str = Form(""), deal_note: str = Form(""), status: str = Form("")):
    """Saves the amounts and note. The only stage change here is "They replied" for a contacted lead; meeting, proposal,
    won and lost go through the pipeline board (crm/pipeline.py), which checks the move and logs stage_changed (C6, C7)."""
    con = db.connect()
    lead_row(lead_id)
    if status == "replied" and not lead_is_suppressed(con, lead_id):
        con.execute("update leads set status = 'replied', updated_at = ? where business_id = ? and status = 'contacted'",
                    (db.now(), lead_id))
        con.commit()
    try:
        deals.save_amounts(con, lead_id, quote_inr, paid_inr, deal_note)
    except deals.Invalid as e:
        return _back_to_lead(lead_id, str(e))
    return _back_to_lead(lead_id, saved="deal")


@app.post("/leads/{lead_id}/proposal")
def send_proposal(lead_id: str, package_id: str = Form(""), timeline: str = Form(""), price: str = Form("")):
    con = db.connect()
    lead_row(lead_id)
    try:
        url = proposals.send(con, config.load(), lead_id, int(package_id) if package_id.isdigit() else 0, timeline, price)
    except proposals.Refused as e:
        return _back_to_lead(lead_id, str(e))
    return _back_to_lead(lead_id, f"Proposal online at {url}. The lead is in Proposal; send them the link yourself.")


# ---- Deals page -----------------------------------------------------------------------------------------------------

@app.get("/deals", response_class=HTMLResponse)
def deals_page(request: Request):
    rows, totals = deals.page(db.connect())
    return tpl.TemplateResponse(request, "deals.html", ctx(request, nav="deals", rows=rows, t=totals))


# ---- Packages page --------------------------------------------------------------------------------------------------

@app.get("/packages", response_class=HTMLResponse)
def packages_page(request: Request, edit: int = 0, error: str = "", saved: str = ""):
    con = db.connect()
    rows = packages.all_(con)
    editing = next((p for p in rows if p["id"] == edit), None)
    return tpl.TemplateResponse(request, "packages.html",
                                ctx(request, nav="deals", rows=rows, editing=editing, error=error, saved=saved))


def _packages_back(error: str = "", saved: str = "", edit: int = 0) -> RedirectResponse:
    q = f"?error={quote(error)}" + (f"&edit={edit}" if edit else "") if error else (f"?saved={saved}" if saved else "")
    return RedirectResponse(f"/packages{q}", status_code=303)


@app.post("/packages")
def save_package(package_id: str = Form(""), name: str = Form(""), price: str = Form(""), inclusions: str = Form("")):
    con = db.connect()
    pid = int(package_id) if package_id.isdigit() else 0
    if pid and packages.get(con, pid) is None:
        raise HTTPException(404, "No such package")
    try:
        if pid:
            packages.update(con, pid, name, price, inclusions)
        else:
            packages.add(con, name, price, inclusions)
    except packages.Invalid as e:
        return _packages_back(error=str(e), edit=pid)
    return _packages_back(saved="1")


@app.post("/packages/{package_id}/active")
def package_active(package_id: int, active: str = Form("")):
    con = db.connect()
    if packages.get(con, package_id) is None:
        raise HTTPException(404, "No such package")
    packages.set_active(con, package_id, active == "1")
    return _packages_back()
