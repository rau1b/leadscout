"""Your verdict on whether a lead's website is really theirs: overrides the website_not_theirs check.
Registered by one import line in web/app.py."""

from urllib.parse import quote

from fastapi import Form, HTTPException
from fastapi.responses import RedirectResponse

from leadscout import config, db
from leadscout.audit import findings
from leadscout.scoring import score_all
from leadscout.web.app import app, tpl

SAVED = {"theirs": "Marked as their website.", "not_theirs": "Marked as not their website.", "clear": "Your mark is cleared."}


def site_verdict(business_id: str) -> str | None:
    r = db.connect().execute("select verdict from site_verdicts where business_id = ?", (business_id,)).fetchone()
    return r["verdict"] if r else None


tpl.env.globals["site_verdict"] = site_verdict


@app.post("/leads/{lead_id}/site-verdict")
def set_site_verdict(lead_id: str, verdict: str = Form(...)):
    if verdict not in SAVED:
        raise HTTPException(400, "Unknown verdict")
    con = db.connect()
    if not con.execute("select 1 from audits where business_id = ? and site_class = 'real'", (lead_id,)).fetchone():
        raise HTTPException(404, "No working website for this lead")
    if verdict == "clear":
        con.execute("delete from site_verdicts where business_id = ?", (lead_id,))
    else:
        con.execute("insert into site_verdicts (business_id, verdict, decided_at) values (?, ?, ?) "
                    "on conflict(business_id) do update set verdict = excluded.verdict, decided_at = excluded.decided_at",
                    (lead_id, verdict, db.now()))
    findings.refresh(con, lead_id)
    con.commit()
    score_all(con, config.load(), only=lead_id)  # the lead is excluded, or back in, straight away
    return RedirectResponse(f"/leads/{lead_id}?msg={quote(SAVED[verdict])}", status_code=303)
