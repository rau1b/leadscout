"""Health page (Find & qualify): is the outreach inbox safe to keep using? Read-only, apart from the DNS "Check now".
Every number comes from the database, the config or the Gmail token file's age: no network on page load.
Registered by one import line in web/app.py; the nav's warning dot is the `health_alert()` template global."""

import json
from datetime import date, datetime, timedelta
from urllib.parse import quote

import dns.exception
import dns.resolver
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from leadscout import config, db
from leadscout.audit import pagespeed
from leadscout.compliance import in_window
from leadscout.config import IST
from leadscout.enrich import places
from leadscout.mailer import gmail
from leadscout.mailer.sender import bounce_rate, daily_cap, sent_today, stuck_claims, today_ist
from leadscout.web.app import app, ctx, tpl, whatsapp_cap, whatsapp_today

LOGIN_DAYS = 7  # Google expires logins for OAuth apps in Testing mode after 7 days
BOUNCE_WINDOW, BOUNCE_MIN = 40, 10  # as sender.bounce_rate()
GATE_EMAILS = 100
GMAIL_DOMAINS = ("gmail.com", "googlemail.com")
OPT_OUT_SOURCES = {"reply": 'Reply "no"', "unsubscribe button": "Unsubscribe button", "unsubscribe link": "Unsubscribe link",
                   "in person": "In person", "whatsapp no": "WhatsApp no"}


def login(at: datetime | None = None) -> dict:
    """Age of the Gmail login, from the stamp `leadscout gmail-login` touches (not the token file, which every hourly
    refresh rewrites). A login from before the stamp existed has no known date: amber, asking for one fresh login."""
    if not gmail._token_path().exists():
        return {"exists": False, "days": None, "left": 0, "colour": "red"}
    stamp = gmail.login_stamp_path()
    if not stamp.exists():
        return {"exists": True, "days": None, "left": None, "colour": "amber"}
    days = ((at or datetime.now(IST)) - datetime.fromtimestamp(stamp.stat().st_mtime, IST)).days
    colour = "red" if days >= LOGIN_DAYS else "amber" if days >= 5 else "green"
    return {"exists": True, "days": days, "left": max(0, LOGIN_DAYS - days), "colour": colour}


def sending(con, cfg) -> dict:
    first = db.get_meta(con, "first_send_date")
    week = (today_ist() - date.fromisoformat(first)).days // 7 + 1 if first else 1
    return {"first": first, "week": week, "weeks": len(cfg.sending["warmup"]), "sent": sent_today(con), "cap": daily_cap(con, cfg),
            "window_open": in_window(cfg.sending), "window": f"{cfg.sending['window_start']} to {cfg.sending['window_end']} IST"}


def bounces(con, cfg) -> dict:
    n = con.execute(f"select count(*) from (select 1 from outreach where channel = 'email' and kind = 'first' limit {BOUNCE_WINDOW})").fetchone()[0]
    rate, limit = bounce_rate(con, BOUNCE_WINDOW), cfg.sending["max_bounce_rate"]
    return {"n": n, "enough": n >= BOUNCE_MIN, "rate": rate, "limit": limit, "paused": rate > limit}


def _week_ago() -> str:
    return (datetime.now(IST) - timedelta(days=7)).isoformat(timespec="seconds")


def opt_outs(con) -> dict:
    """Opt-outs in the last 7 days by source, from the opted_out events (which hold a reason, never an address)."""
    out = dict.fromkeys(OPT_OUT_SOURCES.values(), 0) | {"Other": 0}
    for (data,) in con.execute("select data_json from events where type = 'opted_out' and at >= ?", (_week_ago(),)):
        reason = json.loads(data or "{}").get("reason")
        out[OPT_OUT_SOURCES.get(reason, "Other")] += 1
    return out


def replies(con) -> dict:
    unlabelled = "not exists (select 1 from reply_labels x where x.gmail_id = r.gmail_id)"
    week = (_week_ago(),)
    return {
        "week": con.execute("select count(*) from replies r where received_at >= ?", week).fetchone()[0],
        "week_unlabelled": con.execute(f"select count(*) from replies r where received_at >= ? and {unlabelled}", week).fetchone()[0],
        "unlabelled": con.execute(f"select count(*) from replies r where {unlabelled}").fetchone()[0],
    }


def sender_domain(cfg) -> str:
    return (cfg.sender.get("email") or "").rpartition("@")[2].strip().lower()


def _dns_key(domain: str) -> str:
    return f"dns_check_{domain}"


def _txt(name: str) -> list[str]:
    try:
        return [b"".join(r.strings).decode("utf-8", "replace") for r in dns.resolver.resolve(name, "TXT", lifetime=5)]
    except dns.exception.DNSException:
        return []


def check_dns(con, domain: str) -> dict:
    """Look up SPF and DMARC for a custom domain and cache the result (and when) in meta."""
    spf = next((t for t in _txt(domain) if t.lower().startswith("v=spf1")), None)
    dmarc = next((t for t in _txt(f"_dmarc.{domain}") if t.lower().startswith("v=dmarc1")), None)
    result = {"spf": spf, "dmarc": dmarc, "at": db.now()}
    db.set_meta(con, _dns_key(domain), json.dumps(result))
    return result


def domain(con, cfg) -> dict:
    d = sender_domain(cfg)
    if d in GMAIL_DOMAINS:
        return {"domain": d, "gmail": True}
    last = json.loads(db.get_meta(con, _dns_key(d)) or "null") if d else None
    age = (datetime.now(IST) - datetime.fromisoformat(last["at"])).days if last else None
    return {"domain": d, "gmail": False, "last": last, "age_days": age}


def usage(con, cfg) -> dict:
    return {"places": places.used_this_month(con), "places_cap": cfg.enrich.get("monthly_request_cap", 1000),
            "pagespeed": int(db.get_meta(con, pagespeed.month_key(), 0)),
            "whatsapp": whatsapp_today(con), "whatsapp_cap": whatsapp_cap(cfg)}


def gate(con, b: dict, r: dict) -> list[dict]:
    """Phase 3 gate: 100 first emails, bounces under the limit, every reply labelled."""
    firsts = con.execute("select count(*) from outreach where channel = 'email' and kind = 'first'").fetchone()[0]
    return [
        {"what": f"First emails sent: {firsts} of {GATE_EMAILS}", "ok": firsts >= GATE_EMAILS},
        {"what": (f"Bounce rate {b['rate']:.0%} (limit {b['limit']:.0%})" if b["enough"] else "Bounce rate: not enough sent yet to judge"),
         "ok": b["enough"] and not b["paused"]},
        {"what": f"Unlabelled replies: {r['unlabelled']} (must be 0)", "ok": r["unlabelled"] == 0},
    ]


def alerts(con, cfg) -> list[str]:
    """What's red right now. Cheap: a file's age and two small queries."""
    out = []
    lg = login()
    if lg["colour"] == "red" and (lg["exists"] or db.get_meta(con, "first_send_date")):  # a laptop that never sends needs no login
        out.append("Gmail login expired or due today" if lg["exists"] else "Gmail not logged in")
    if bounces(con, cfg)["paused"]:
        out.append("Sending paused by bounces")
    if stuck_claims(con):
        out.append("Stuck sends")
    return out


def health_alert() -> bool:
    try:
        return bool(alerts(db.connect(), config.load()))
    except Exception:
        return False  # a warning dot must never break a page


tpl.env.globals["health_alert"] = health_alert


@app.get("/health", response_class=HTMLResponse)
def health_page(request: Request, msg: str = ""):
    con, cfg = db.connect(), config.load()
    b, r = bounces(con, cfg), replies(con)
    return tpl.TemplateResponse(request, "health.html", ctx(
        request, nav="health", msg=msg, login=login(), send=sending(con, cfg), bounces=b, stuck=len(stuck_claims(con)),
        optouts=opt_outs(con), replies=r, dom=domain(con, cfg), use=usage(con, cfg), gate=gate(con, b, r), alerts=alerts(con, cfg),
    ))


@app.post("/health/dns")
def health_dns():
    con, cfg = db.connect(), config.load()
    d = sender_domain(cfg)
    if not d or d in GMAIL_DOMAINS:
        return RedirectResponse(f"/health?msg={quote('Gmail handles SPF, DKIM and DMARC for gmail.com.')}", status_code=303)
    res = check_dns(con, d)
    found = ", ".join(k.upper() for k in ("spf", "dmarc") if res[k]) or "neither"
    return RedirectResponse(f"/health?msg={quote(f'Checked {d}: found {found}.')}", status_code=303)
