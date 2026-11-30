"""PageSpeed's final mobile screenshot of a lead's site, saved as data/screenshots/<file>.jpg (contract C2).
The database holds only the path, relative to the data folder; never the image."""

import base64
import binascii
import hashlib

from leadscout.db import file_of


def folder(con):
    """The screenshots folder next to this database (data/screenshots for the live one)."""
    return file_of(con).parent / "screenshots"


def file_name(business_id: str) -> str:
    """A filesystem-safe name: ids like "csv:1a2b" have characters Windows refuses in file names."""
    return hashlib.sha1(business_id.encode()).hexdigest()[:16] + ".jpg"


def save(con, business_id: str, data_url: str | None) -> str | None:
    """Decode a base64 data URL and write it, replacing any older one. Returns the relative path, or None."""
    try:
        data = base64.b64decode((data_url or "").split(",", 1)[-1], validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data:
        return None
    d = folder(con)
    d.mkdir(exist_ok=True)
    (d / file_name(business_id)).write_bytes(data)
    return f"screenshots/{file_name(business_id)}"


def sweep(con) -> int:
    """Delete screenshots whose business no longer exists (after forget, purge or restore). Returns files removed."""
    d = folder(con)
    if not d.exists():
        return 0
    keep = {file_name(bid) for (bid,) in con.execute("select id from businesses")}
    gone = [p for p in d.glob("*.jpg") if p.name not in keep]
    for p in gone:
        p.unlink(missing_ok=True)
    return len(gone)
