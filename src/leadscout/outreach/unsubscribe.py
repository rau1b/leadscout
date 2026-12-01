"""One-click unsubscribe links (contract C4).

Emails carry <[preview] base_url>/u/<token> only when this laptop can receive the clicks: base_url is https and
PREVIEW_SYNC_SECRET is set, so it runs `leadscout demos sync`, which calls resolve() then opt_out_business().
Tokens live in this laptop's database only. The mailto List-Unsubscribe is always there either way."""

import os
import secrets

from leadscout.db import now


def token_for(con, business_id: str) -> str:
    """This lead's token: made on its first email, reused for the follow-up."""
    if r := con.execute("select token from unsubscribe_tokens where business_id = ?", (business_id,)).fetchone():
        return r[0]
    token = secrets.token_urlsafe(16)  # 22 characters from [A-Za-z0-9_-], what the preview host's /u/ route accepts
    con.execute("insert into unsubscribe_tokens (token, business_id, created_at) values (?, ?, ?)", (token, business_id, now()))
    con.commit()
    return token


def resolve(con, token: str) -> str | None:
    """The business behind a clicked link, or None when the token is unknown or the business was forgotten."""
    r = con.execute("select business_id from unsubscribe_tokens where token = ?", (token,)).fetchone()
    return r[0] if r else None


def web_base(cfg) -> str | None:
    """[preview] base_url when this laptop syncs with the preview host (the same checks `demos sync` makes), else None."""
    base = (cfg.raw.get("preview", {}).get("base_url") or "").strip().rstrip("/")  # rau1b's section: read only
    return base if base.startswith("https://") and len(os.environ.get("PREVIEW_SYNC_SECRET", "")) >= 16 else None


def link(con, cfg, business_id: str) -> str | None:
    base = web_base(cfg)
    return f"{base}/u/{token_for(con, business_id)}" if base else None


def with_link(body: str, url: str) -> str:
    """Add the link to the email's opt-out line at send time; the stored pitch never changes."""
    from leadscout.pitch.templates import OPT_OUT

    if OPT_OUT in body:
        return body.replace(OPT_OUT, f"{OPT_OUT[:-1]}, or unsubscribe here: {url}", 1)
    return f"{body.rstrip()}\n\nOr unsubscribe here: {url}"  # an edited pitch without the usual line still gets it
