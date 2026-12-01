"""Gmail API (free): send from your Gmail account and read replies.

One-time setup (no card needed):
1. console.cloud.google.com > new project > enable "Gmail API".
2. OAuth consent screen: External, add your Gmail as a test user.
3. Credentials > Create OAuth client ID > Desktop app > download JSON to data/gmail_credentials.json.
4. Run `leadscout gmail-login`.
"""

import base64
import re
from datetime import datetime
from email.message import EmailMessage
from email.utils import parseaddr

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from leadscout.config import data_dir

SCOPES = ["https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/gmail.readonly"]
API = "https://gmail.googleapis.com/gmail/v1/users/me"
# An opt-out blocks a business forever, so only clear "no"s count (docs/INDIA_RULES.md), in two shapes:
# 1. an explicit request to stop, anywhere in the reply;
STOP_REQUEST = re.compile(
    r"unsubscribe|\bremove (me|us)\b|\bremove (my|our) (e-?mail|email address|number|phone|name|details|contact)"
    r"|\bstop (e-?mailing|sending|messaging|contacting|mailing)\b"
    r"|\b(don'?t|do not|never) (e-?mail|contact|message|mail|write to) (me|us)\b",
    re.I,
)
# 2. a short reply that is only a "no": once its no-phrases, politeness and greeting are removed, nothing is left.
# "No, all good. Thanks!" and "Not interested in SEO. But a new site, yes." leave words behind, so they stay replies.
NO_PHRASE = re.compile(
    r"\bnot (interested|required|needed|(right )?now)\b|\b((we are|we're|i am|i'm) )?not looking\b|\bno need\b"
    r"|\b((we|i) )?(don'?t|do not) need (a |any |the |your )?(website|site|it|this|that|anything|services?)\b"
    r"|\babhi (nahi|nahin|nai)\b|\b(nahi|nahin|nai) (chahiye|chahie|chaiye|chahte)\b|\b(zaroorat|zarurat|jarurat|jaroorat) nahi( hai)?\b"
    r"|\b(no|nope|nah|nahi|nahin|nai)\b",
    re.I,
)
POLITE = re.compile(
    r"\b(thank you|thanks?|thanku|thx|sorry|sir|madam|ma'?am|ji|bhai|please|pls|regards|hi|hello|hey|dear|namaste|namaskar"
    r"|(we )?already have (a |our own )?(website|site|one))\b",
    re.I,
)


DELAY = re.compile(r"\bdelay(ed)?\b|will (retry|keep trying)|not yet (been )?delivered", re.I)


def delivery_notice(sender: str, subject: str) -> str | None:
    """'bounced' for a real delivery failure, 'delay' for a still-retrying notice, else None (a person wrote it)."""
    daemon = "mailer-daemon" in sender or "postmaster" in sender
    if not (daemon or "delivery status" in subject.lower() or "undeliver" in subject.lower()):
        return None
    return "delay" if DELAY.search(subject) else "bounced"


AUTO_SUBJECT = re.compile(r"automatic reply|auto[- ]?reply|out of (the )?office|^\s*auto:", re.I)


def is_auto_reply(headers: dict, subject: str) -> bool:
    """An out-of-office or other machine answer, from its headers (RFC 3834 and common ones) or its subject.
    The body never decides: "I'm out of office but yes, send the price" is a person."""
    if headers.get("auto-submitted", "no").strip().lower() != "no":
        return True
    if "x-autoreply" in headers or "x-autorespond" in headers:
        return True
    return headers.get("precedence", "").strip().lower() in ("auto_reply", "bulk", "junk") or bool(AUTO_SUBJECT.search(subject))


def is_opt_out(text: str) -> bool:
    """True for a clear "no": a request to stop anywhere, or a reply that is only a "no" (see STOP_REQUEST, NO_PHRASE)."""
    text = (text or "")[:300].replace("’", "'")  # phones type a curly apostrophe in "don't"
    if STOP_REQUEST.search(text):
        return True
    first = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]  # the signature usually follows a blank line
    if not NO_PHRASE.search(first):
        return False
    return not re.sub(r"[\W_]+", "", POLITE.sub(" ", NO_PHRASE.sub(" ", first)))


def _token_path():
    return data_dir() / "gmail_token.json"


def login_stamp_path():
    """Touched by each `leadscout gmail-login` only. The token file can't tell: every hourly refresh rewrites it."""
    return data_dir() / "gmail_login.stamp"


def login() -> str:
    creds_file = data_dir() / "gmail_credentials.json"
    if not creds_file.exists():
        raise FileNotFoundError(f"Put your OAuth client file at {creds_file} first (see `leadscout gmail-login --help`).")
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), SCOPES)
    creds = flow.run_local_server(port=0)
    _token_path().write_text(creds.to_json(), encoding="utf-8")
    login_stamp_path().write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    return Gmail().profile_email()


class Gmail:
    def __init__(self):
        if not _token_path().exists():
            raise RuntimeError("Not logged in to Gmail. Run `leadscout gmail-login` first.")
        creds = Credentials.from_authorized_user_file(str(_token_path()), SCOPES)
        if not creds.valid:
            # Google expires logins for OAuth apps left in "Testing" mode after 7 days.
            relogin = (
                "Your Gmail login has expired. Run `leadscout gmail-login` again. (Google expires logins after "
                "7 days while the OAuth app is in Testing mode; set it to In production to stop this.)"
            )
            if not creds.refresh_token:
                raise RuntimeError(relogin)
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise RuntimeError(relogin) from e
            _token_path().write_text(creds.to_json(), encoding="utf-8")
        self.s = AuthorizedSession(creds)

    def profile_email(self) -> str:
        return self.s.get(f"{API}/profile").json()["emailAddress"]

    def send(self, to: str, subject: str, body: str, sender: str, thread_id: str | None = None, in_reply_to: str | None = None,
             unsubscribe: str | None = None, unsubscribe_url: str | None = None) -> dict:
        msg = EmailMessage()
        msg["To"] = to
        msg["From"] = sender
        msg["Subject"] = subject
        if unsubscribe:
            # Gmail and others show an "Unsubscribe" button; it emails us, and unsubscribe_requests() picks that up.
            msg["List-Unsubscribe"] = f"<mailto:{unsubscribe}?subject=unsubscribe>" + (f", <{unsubscribe_url}>" if unsubscribe_url else "")
            if unsubscribe_url:  # RFC 8058: the button posts to the preview host, and `demos sync` brings it back (C4)
                msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(body)
        payload = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        if thread_id:
            payload["threadId"] = thread_id
        resp = self.s.post(f"{API}/messages/send", json=payload)
        resp.raise_for_status()
        return resp.json()  # {"id", "threadId"}

    def message_id_header(self, gmail_id: str) -> str | None:
        r = self.s.get(f"{API}/messages/{gmail_id}", params={"format": "metadata", "metadataHeaders": "Message-ID"})
        for h in r.json().get("payload", {}).get("headers", []):
            if h["name"].lower() == "message-id":
                return h["value"]
        return None

    def unsubscribe_requests(self, my_address: str, since: datetime | None = None) -> set[str] | None:
        """Addresses that used the List-Unsubscribe button: those arrive as new emails, outside our threads.
        Only mail after `since` (with an hour's slack), else the last 30 days. None if Gmail couldn't be asked."""
        when = f"after:{int(since.timestamp()) - 3600}" if since else "newer_than:30d"
        r = self.s.get(f"{API}/messages", params={"q": f"subject:unsubscribe to:{my_address} {when}", "maxResults": 100})
        if r.status_code != 200:
            return None
        out = set()
        for m in r.json().get("messages", []):
            meta = self.s.get(f"{API}/messages/{m['id']}", params={"format": "metadata", "metadataHeaders": ["From", "Subject"]})
            if meta.status_code != 200:
                continue
            headers = {h["name"].lower(): h["value"] for h in meta.json().get("payload", {}).get("headers", [])}
            sender = parseaddr(headers.get("from", ""))[1].lower()
            if sender and sender != my_address.lower() and headers.get("subject", "").strip().lower() == "unsubscribe":
                out.add(sender)
        return out

    def sent_to(self, to: str, since: datetime) -> dict | None:
        """The newest email in Sent to this address since `since` (with a minute's slack), else None.

        Raises on an API error, so a failed check is never mistaken for "not sent".
        """
        r = self.s.get(f"{API}/messages", params={"q": f"in:sent to:{to} after:{int(since.timestamp()) - 60}", "maxResults": 1})
        r.raise_for_status()
        msgs = r.json().get("messages", [])
        return {"id": msgs[0]["id"], "threadId": msgs[0]["threadId"]} if msgs else None

    def incoming(self, thread_id: str, my_address: str) -> list[dict]:
        """Messages in a thread that were not sent by us, with their plain-text body (quoted history removed)."""
        r = self.s.get(f"{API}/threads/{thread_id}", params={"format": "full"})
        if r.status_code != 200:
            return []
        out = []
        for m in r.json().get("messages", []):
            payload = m.get("payload", {})
            headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
            sender = parseaddr(headers.get("from", ""))[1].lower()
            if sender == my_address.lower():
                continue
            notice = delivery_notice(sender, headers.get("subject", ""))
            if notice == "delay":
                continue  # the server is still retrying; not a bounce and not a reply
            body = strip_quoted(plain_text(payload) or m.get("snippet", ""))
            if notice == "bounced":
                kind = "bounced"
            elif is_auto_reply(headers, headers.get("subject", "")):
                kind = "auto_reply"  # never an opt-out or a bounce; the lead stays contacted
            else:
                kind = "opted_out" if is_opt_out(body) else "replied"
            out.append({
                "id": m["id"],
                "from": headers.get("from", sender),
                "subject": headers.get("subject", ""),
                "body": body,
                "received_ms": int(m.get("internalDate", 0)),
                "kind": kind,
            })
        return out


def plain_text(payload: dict) -> str:
    """The first text/plain part of a Gmail message payload, decoded."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"] + "===").decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        text = plain_text(part)
        if text:
            return text
    return ""


QUOTE_START = re.compile(r"^(On .+wrote:|-----Original Message-----|From: .+)$", re.I)


def strip_quoted(text: str) -> str:
    """Keep only what the person wrote, not the quoted email below it."""
    lines = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if QUOTE_START.match(line.strip()):
            break
        if line.lstrip().startswith(">"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()[:4000]
