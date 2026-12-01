"""Reply sorting with your final say (Phase 3 Step 4).

Every reply gets one label: interested, question, not_now, opt_out, bounce or auto_reply.
- Rules label new replies as they arrive (label_by_rule). Opt-outs and bounces are still applied automatically by
  check_replies(), as before; an auto-reply changes nothing about the lead.
- Claude Code suggests labels for the rest through a file hand-off (export / import_sorted, /sort-replies). No API.
  A Claude label never changes a lead: an opt_out suggestion only shows a button for you to confirm.
- A person's label always wins (set_by_person) and applies its effect. Events carry the label and who set it, no text."""

import json
import re

from leadscout import compliance
from leadscout.config import data_dir
from leadscout.db import log_event, now

LABELS = ("interested", "question", "not_now", "opt_out", "bounce", "auto_reply")
NAMES = {"interested": "Interested", "question": "Question", "not_now": "Not now", "opt_out": "Opt-out", "bounce": "Bounce",
         "auto_reply": "Auto-reply"}
BY_KIND = {"opted_out": "opt_out", "bounced": "bounce", "auto_reply": "auto_reply"}
REAL = ("interested", "question", "not_now")  # labels for a reply a person wrote and didn't say no in
NOT = r"(?<!n't )(?<!not )(?<!dont )(?<!no need to )"  # "don't send", "do not call" aren't a yes
INTERESTED = re.compile(
    r"\b(price|prices|pricing|rates?|cost|costs|charges?|quote|quotation|how much|kitna|kitne|kitni|rate kya)\b"
    rf"|{NOT}\b(call|send|share)\b|\b(your|contact|phone|mobile|whatsapp) (number|no\b)"
    rf"|\b(yes|yeah|yep|sure|haan|haa)\b|(?<!not )(?<!no )\binterested\b",
    re.I,
)
NOT_NOW = re.compile(r"\bnot now\b|\blater\b|\bnext (week|month|year)\b|\bbusy\b|\babhi (nahi|nahin|nai)\b|\bbaad (me|mein)\b", re.I)
QUESTION = re.compile(r"\b(who|what|how|where)\b", re.I)


def rule_label(kind: str, body: str) -> str | None:
    """The rules' label for a reply, or None when nothing matches (Claude or you decide)."""
    if kind in BY_KIND:
        return BY_KIND[kind]
    text = (body or "")[:1500].replace("’", "'")
    if INTERESTED.search(text):
        return "interested"
    if NOT_NOW.search(text):
        return "not_now"
    if text.rstrip().endswith("?") or QUESTION.search(text):
        return "question"
    return None


def _save(con, gmail_id: str, label: str, by: str, business_id, actor: str) -> None:
    con.execute(
        "insert into reply_labels (gmail_id, label, by, labelled_at) values (?, ?, ?, ?) "
        "on conflict(gmail_id) do update set label = excluded.label, by = excluded.by, labelled_at = excluded.labelled_at",
        (gmail_id, label, by, now()),
    )
    log_event(con, "reply_labelled", business_id, actor=actor, label=label, by=by)  # C7: no message text


def label_by_rule(con, gmail_id: str, business_id, kind: str, body: str) -> str | None:
    """Label a newly saved reply. Doesn't commit: it lands with the reply."""
    if label := rule_label(kind, body):
        _save(con, gmail_id, label, "rule", business_id, "system")
    return label


# ---- Claude Code hand-off ------------------------------------------------------------------------------

def export_path():
    return data_dir() / "replies_to_sort.json"


def sorted_path():
    return data_dir() / "replies_sorted.json"


def export(con) -> int:
    """Write the unlabelled replies for /sort-replies. Returns how many."""
    rows = con.execute(
        "select r.gmail_id, r.subject, r.body from replies r left join reply_labels x on x.gmail_id = r.gmail_id "
        "where x.gmail_id is null order by r.received_at"
    ).fetchall()
    items = [{"gmail_id": r["gmail_id"], "subject": r["subject"] or "", "body": (r["body"] or "")[:1500]} for r in rows]
    export_path().write_text(json.dumps({"labels": list(LABELS), "replies": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(items)


def import_sorted(con) -> dict:
    """Store Claude's suggestions as by = 'claude' (never over a rule's or a person's label), then delete both files.
    A suggestion changes no lead, opt_out included."""
    path = sorted_path()
    if not path.exists():
        raise FileNotFoundError(f"No {path.name} yet. Run /sort-replies in Claude Code first.")
    counts = {"stored": 0, "skipped": 0}
    for it in json.loads(path.read_text(encoding="utf-8")):
        r = con.execute(
            "select r.business_id from replies r left join reply_labels x on x.gmail_id = r.gmail_id "
            "where r.gmail_id = ? and x.gmail_id is null", (str(it.get("gmail_id")),)
        ).fetchone() if isinstance(it, dict) else None
        if r is None or it.get("label") not in LABELS:
            counts["skipped"] += 1  # unknown reply, already labelled, or a label we don't have
            continue
        _save(con, it["gmail_id"], it["label"], "claude", r["business_id"], "cli")
        counts["stored"] += 1
    con.commit()
    path.unlink()
    export_path().unlink(missing_ok=True)
    return counts


# ---- your final say -------------------------------------------------------------------------------------

def set_by_person(con, gmail_id: str, label: str) -> str | None:
    """Store your label and apply what it means. Returns a reason when it can't be done, else None."""
    if label not in LABELS:
        return "Unknown label."
    r = con.execute("select r.business_id, r.kind, l.email, l.status from replies r left join leads l on l.business_id = r.business_id "
                    "where r.gmail_id = ?", (gmail_id,)).fetchone()
    if r is None:
        return "No such reply."
    bid = r["business_id"]
    if label != "opt_out" and (r["status"] == "opted_out" or r["kind"] == "opted_out"):
        return "This lead is opted out for good. An opt-out can't be undone from this page."
    _save(con, gmail_id, label, "person", bid, "dashboard")
    if label == "opt_out":
        con.execute("update replies set kind = 'opted_out' where gmail_id = ?", (gmail_id,))
        compliance.opt_out_business(con, bid, "reply", actor="dashboard")  # commits
    elif label == "bounce":  # as bounce detection does: the address is suppressed and the lead marked bounced
        con.execute("update replies set kind = 'bounced' where gmail_id = ?", (gmail_id,))
        compliance.suppress(con, r["email"], "bounced")
        con.execute("update leads set status = 'bounced', updated_at = ? where business_id = ? and status != 'won'", (now(), bid))
    elif label == "auto_reply":
        con.execute("update replies set kind = 'auto_reply' where gmail_id = ?", (gmail_id,))
        if not con.execute("select 1 from replies where business_id = ? and kind = 'replied'", (bid,)).fetchone():
            # no real reply left: back to contacted, so its one follow-up still goes out
            con.execute("update leads set status = 'contacted', updated_at = ? where business_id = ? and status = 'replied'", (now(), bid))
    elif r["kind"] == "auto_reply":  # a person wrote it after all: count it as the reply it is
        con.execute("update replies set kind = 'replied' where gmail_id = ?", (gmail_id,))
        con.execute("update leads set status = 'replied', updated_at = ? where business_id = ? and status in ('contacted', 'send_failed')",
                    (now(), bid))
    con.commit()
    return None
