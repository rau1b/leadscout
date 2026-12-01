"""Audit runner: classify every unaudited business, fetch real sites, run PageSpeed, record the run and its findings."""

import asyncio
import json

import httpx

from leadscout.audit import domain, findings, pagespeed, screenshots
from leadscout.audit.classify import classify_static
from leadscout.audit.site import UA, audit_site
from leadscout.db import jload, log_event, now

FIELDS = (
    "site_class", "final_url", "status_code", "https", "viewport", "copyright_year", "generator",
    "has_whatsapp", "has_tel", "has_maps", "has_form", "found_emails", "perf_score", "lcp_s",
    "cls", "tbt_ms", "psi_error", "fetch_error", "domain_registered", "domain_expires", "cert_expires", "tech", "cms_version",
    "screenshot_path", "has_title", "has_description", "has_schema", "phone_on_page", "address_on_page", "name_on_page",
    "india_on_page",
)
PSI_FIELDS = ("perf_score", "lcp_s", "cls", "tbt_ms", "psi_error", "screenshot_path")


def save(con, business_id: str, result: dict, started_at: str | None = None) -> list[dict]:
    """Update the business's audits row (the latest summary), save PageSpeed's screenshot, and record this run
    with its findings. Doesn't commit. Returns the findings."""
    shot = result.pop("screenshot", None)
    if shot:
        result["screenshot_path"] = screenshots.save(con, business_id, shot)
    if not result.get("screenshot_path"):  # no new screenshot: the old one no longer shows this site
        (screenshots.folder(con) / screenshots.file_name(business_id)).unlink(missing_ok=True)
    row = {f: result.get(f) for f in FIELDS}
    row["found_emails"] = json.dumps(sorted(result.get("found_emails") or []))
    row["business_id"] = business_id
    row["audited_at"] = now()
    cols = ", ".join(row)
    marks = ", ".join(f":{k}" for k in row)
    updates = ", ".join(f"{k} = excluded.{k}" for k in row if k != "business_id")
    con.execute(f"insert into audits ({cols}) values ({marks}) on conflict(business_id) do update set {updates}", row)
    run = {**result, "started_at": started_at or row["audited_at"], "finished_at": now(), "psi_score": result.get("perf_score"),
           "error": result.get("fetch_error") or result.get("psi_error")}
    log_event(con, "audit_done", business_id, site_class=row["site_class"])
    return findings.record(con, business_id, run)


async def _audit_all(con, rows, api_key: str, run_psi: bool, progress, keep: dict | None = None) -> None:
    """Audit `rows`. `keep` maps a business id to PageSpeed fields to carry over instead of running PageSpeed again."""
    keep = keep or {}
    site_sem, psi_sem = asyncio.Semaphore(10), asyncio.Semaphore(4)
    headers = {"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=20) as client:
        rdap = await domain.servers(client) if rows else {}

        async def one(r):
            started = now()
            try:
                static = classify_static(r["website"])
                if static:
                    result = {"site_class": static}
                else:
                    async with site_sem:
                        result = await audit_site(client, r["website"], dict(r))
                        result.update(await domain.facts(client, r["website"], result, rdap))  # an expired domain shows here too
                    if r["id"] in keep:
                        for k, v in keep[r["id"]].items():
                            result.setdefault(k, v)
                    elif run_psi and result["site_class"] == "real":
                        async with psi_sem:
                            result.update(await pagespeed.run(client, result["final_url"], api_key, con=con))
                save(con, r["id"], result, started)
            except Exception as e:  # one odd record must not stop the rest, or stay pending forever
                con.rollback()
                result = {"site_class": "broken", "fetch_error": f"audit error: {type(e).__name__}"}
                save(con, r["id"], result, started)
            con.commit()
            progress(r["name"], result["site_class"])

        await asyncio.gather(*(one(r) for r in rows))


async def _psi_retry(con, rows, api_key: str, progress) -> None:
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient() as client:

        async def one(r):
            started = now()
            async with sem:
                res = await pagespeed.run(client, r["final_url"], api_key, con=con)
            result = {**dict(r), "found_emails": jload(r["found_emails"]), **res}
            save(con, r["business_id"], result, started)  # the new run, its screenshot and refreshed findings
            con.commit()
            progress(r["final_url"], f"score {res.get('perf_score')}" if not res.get("psi_error") else res["psi_error"])

        await asyncio.gather(*(one(r) for r in rows))


def retry_pagespeed(con, api_key: str = "", progress=lambda *a: None) -> int:
    """Re-run PageSpeed for working sites that have no score yet (e.g. after adding an API key)."""
    rows = con.execute(
        "select * from audits where site_class = 'real' and perf_score is null and final_url is not null"
    ).fetchall()
    asyncio.run(_psi_retry(con, rows, api_key, progress))
    return len(rows)


def recheck(con, api_key: str = "", run_psi: bool = True, progress=lambda *a: None) -> int:
    """Audit every working site again (e.g. to fill in checks added later). PageSpeed runs only where there's no score."""
    rows = con.execute("""select b.id, b.name, b.website, b.phone, b.locality, b.postcode from businesses b
                          join audits a on a.business_id = b.id where a.site_class = 'real'""").fetchall()
    keep = {r["business_id"]: {k: r[k] for k in PSI_FIELDS} for r in con.execute(
        f"select business_id, {', '.join(PSI_FIELDS)} from audits where site_class = 'real' and perf_score is not null")}
    asyncio.run(_audit_all(con, rows, api_key, run_psi, progress, keep))
    return len(rows)


def audit_pending(con, api_key: str = "", run_psi: bool = True, limit: int | None = None, progress=lambda *a: None) -> int:
    sql = "select id, name, website, phone, locality, postcode from businesses where id not in (select business_id from audits)"
    rows = con.execute(sql + (f" limit {int(limit)}" if limit else "")).fetchall()
    asyncio.run(_audit_all(con, rows, api_key, run_psi, progress))
    return len(rows)
