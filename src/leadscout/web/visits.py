"""Visit planner (Phase 3 Step 5): pick an area and a day, walk the best leads in nearest-neighbour order, print the
route sheet with each lead's audit report, then mark how each visit went. Registered by one import line in web/app.py."""

from datetime import datetime
from urllib.parse import urlencode

import httpx
from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import compliance, db
from leadscout.config import IST
from leadscout.scoring import km_between
from leadscout.sources.geo import geocode
from leadscout.web.app import app, ctx, tpl
from leadscout.web import report  # module, not names: report.py imports app.py, which imports this file

MAX_STOPS = 12
OUTCOMES = {"visited": "Visited", "not_there": "Not there", "interested": "Interested", "not_interested": "Not interested",
            "do_not_contact": "Asked not to be contacted"}
DONE = ("visited", "interested", "not_interested", "do_not_contact")  # "not there" can be planned again
FIXED = ("meeting", "proposal", "won", "lost")  # contract C6: Find & qualify never moves a lead out of these

IN_AREA = "(lower(b.area) = lower(:area) or lower(b.locality) = lower(:area) or lower(b.area) like lower(:area) || ',%')"
CANDIDATES = f"""
select b.id, b.name, b.address, b.locality, b.area, b.phone, b.lat, b.lon, l.score, l.email, l.status
from leads l join businesses b on b.id = l.business_id join scores s on s.business_id = b.id
where l.status in ('new', 'drafted') and s.need > 0 and {IN_AREA}
  and b.id not in (select business_id from visits where outcome in {DONE} or planned_for = :day)
order by (l.email is null) desc, l.score desc, b.name
"""
STOPS = """
select v.id as visit_id, v.outcome, v.visited_at, b.id, b.name, b.address, b.locality, b.area, b.phone, b.lat, b.lon,
       l.score, l.email, l.status
from visits v join businesses b on b.id = v.business_id join leads l on l.business_id = b.id
where v.planned_for = ? order by l.score desc, b.name
"""


def candidates(con, area: str, day: str) -> list[dict]:
    """The best not-yet-visited leads in an area: new or drafted, Need above 0, not suppressed; no email first."""
    rows = [dict(r) for r in con.execute(CANDIDATES, {"area": area.strip(), "day": day})]
    return [r for r in rows if not compliance.lead_is_suppressed(con, r["id"])][:MAX_STOPS]


def walking_order(stops: list[dict], start: tuple[float, float] | None = None) -> list[tuple[dict, float | None]]:
    """Nearest neighbour from `start` (or from the first stop): [(stop, km from the previous point)]. Stops without
    coordinates go last, with no distance."""
    left = [s for s in stops if s["lat"] is not None and s["lon"] is not None]
    out = [(s, None) for s in stops if s not in left]
    route, here = [], start
    if here is None and left:
        first = left.pop(0)
        route.append((first, None))
        here = (first["lat"], first["lon"])
    while left:
        nxt = min(left, key=lambda s: km_between(here, (s["lat"], s["lon"])))
        left.remove(nxt)
        route.append((nxt, round(km_between(here, (nxt["lat"], nxt["lon"])), 1)))
        here = (nxt["lat"], nxt["lon"])
    return route + out


def route(con, day: str, start: str = "", start_at: str = "") -> tuple[list[tuple[dict, float | None]], str]:
    """The day's planned stops in walking order, from a lead you picked or an address. Returns (route, problem)."""
    stops = [dict(r) for r in con.execute(STOPS, (day,))]
    origin, problem = None, ""
    if start and any(s["id"] == start for s in stops):
        stops.sort(key=lambda s: s["id"] != start)  # the chosen lead first; nearest neighbour from there
    elif start_at.strip():
        try:
            origin = geocode(con, start_at.strip())
        except httpx.HTTPError:
            problem = "Couldn't reach the map service to find that address. Try again, or start from a lead."
        else:
            if origin is None:
                problem = "Couldn't find that address on the map. Try a nearby landmark, or start from a lead."
    return walking_order(stops, origin), problem


def maps_link(s: dict) -> str:
    query = f"{s['lat']},{s['lon']}" if s["lat"] is not None else ", ".join(x for x in (s["name"], s["address"], s["locality"]) if x)
    return "https://www.google.com/maps/search/?api=1&" + urlencode({"query": query})


tpl.env.globals["maps_link"] = maps_link


def _today() -> str:
    return datetime.now(IST).date().isoformat()


@app.get("/visits", response_class=HTMLResponse)
def visits_page(request: Request, area: str = "", day: str = "", start: str = "", start_at: str = "", msg: str = ""):
    con = db.connect()
    day = day or _today()
    stops, problem = route(con, day, start, start_at)
    areas = sorted({a for (a,) in con.execute("select distinct area from businesses where area is not null")}
                   | {x for (x,) in con.execute("select distinct locality from businesses where locality is not null")})
    return tpl.TemplateResponse(request, "visits.html", ctx(
        request, nav="visits", area=area, day=day, start=start, start_at=start_at, msg=msg or problem, areas=areas,
        candidates=candidates(con, area, day) if area.strip() else [], stops=stops, outcomes=OUTCOMES,
        print_query=urlencode({"day": day, "start": start, "start_at": start_at})))


@app.post("/visits/plan")
def plan_day(area: str = Form(...), day: str = Form(...)):
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Pick a date") from None
    con = db.connect()
    picked = candidates(con, area, day)
    con.executemany("insert into visits (business_id, planned_for) values (?, ?)", [(c["id"], day) for c in picked])
    con.commit()
    return RedirectResponse(f"/visits?{urlencode({'area': area, 'day': day, 'msg': f'Planned {len(picked)} visits.'})}", status_code=303)


@app.get("/visits/print", response_class=HTMLResponse)
def print_day(request: Request, day: str, start: str = "", start_at: str = ""):
    """The route sheet, then each lead's one-page audit report, each on its own A4 page."""
    con = db.connect()
    stops, _ = route(con, day, start, start_at)
    sheets = {}
    for s, _km in stops:
        try:
            sheets[s["id"]] = report.sheet(con, s["id"])
        except HTTPException:
            pass  # opted out or not their website since it was planned: on the route sheet, no report
    return tpl.TemplateResponse(request, "visits_print.html", {"day": day, "stops": stops, "sheets": sheets, "fonts": report.fonts(),
                                                              "day_label": datetime.strptime(day, "%Y-%m-%d").strftime("%a %d %b %Y")})


@app.post("/visits/{visit_id}/outcome")
def mark_outcome(visit_id: int, outcome: str = Form(...), area: str = Form(""), start: str = Form(""), start_at: str = Form("")):
    if outcome not in OUTCOMES:
        raise HTTPException(400, "Unknown outcome")
    con = db.connect()
    v = con.execute("select v.business_id, v.planned_for, l.status from visits v join leads l on l.business_id = v.business_id "
                    "where v.id = ?", (visit_id,)).fetchone()
    if v is None:
        raise HTTPException(404, "No such visit")
    bid, status = v["business_id"], v["status"]
    con.execute("update visits set outcome = ?, visited_at = ? where id = ?", (outcome, db.now(), visit_id))
    db.log_event(con, "visit_logged", bid, actor="dashboard", outcome=outcome)  # C7: the outcome word only, never text
    if outcome in ("visited", "not_interested") and status in ("new", "drafted", "approved"):
        con.execute("update leads set status = 'contacted', updated_at = ? where business_id = ?", (db.now(), bid))
    elif outcome == "interested" and status not in (*FIXED, "opted_out", "bounced"):
        con.execute("update leads set status = 'replied', updated_at = ? where business_id = ?", (db.now(), bid))  # rau1b's Pipeline (C6)
    con.commit()
    if outcome == "do_not_contact":
        compliance.opt_out_business(con, bid, "in person", actor="dashboard")  # their email and phone, never again
    back = {"area": area, "day": v["planned_for"], "start": start, "start_at": start_at, "msg": f"Saved: {OUTCOMES[outcome]}."}
    return RedirectResponse(f"/visits?{urlencode(back)}#v{visit_id}", status_code=303)
