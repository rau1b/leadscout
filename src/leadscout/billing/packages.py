"""Packages: what the studio sells, with an INR price and what's included. Never deleted (deals point at them);
switch one off instead, and it stops being offered for new proposals."""

import json

from leadscout import db
from leadscout.billing import rupees

NAME_MAX = 60
ITEM_MAX = 120
ITEMS_MAX = 20


class Invalid(ValueError):
    """Bad input; the message says what to fix."""


def _clean(name: str, price: str, inclusions: str) -> tuple[str, int, str]:
    name = " ".join(name.split())
    if not name:
        raise Invalid("Give the package a name, e.g. Starter.")
    if len(name) > NAME_MAX:
        raise Invalid(f"Keep the name under {NAME_MAX} characters.")
    amount = rupees(price)
    if not amount:
        raise Invalid("Give the price in rupees, e.g. 15000.")
    items = [" ".join(line.split()) for line in inclusions.splitlines()]
    items = [i for i in items if i]
    if len(items) > ITEMS_MAX:
        raise Invalid(f"Up to {ITEMS_MAX} lines of what's included.")
    if any(len(i) > ITEM_MAX for i in items):
        raise Invalid(f"Keep each included item under {ITEM_MAX} characters.")
    return name, amount, json.dumps(items, ensure_ascii=False)


def add(con, name: str, price: str, inclusions: str = "") -> int:
    name, amount, items = _clean(name, price, inclusions)
    cur = con.execute("insert into packages (name, price_inr, inclusions_json, created_at) values (?, ?, ?, ?)",
                      (name, amount, items, db.now()))
    con.commit()
    return cur.lastrowid


def update(con, package_id: int, name: str, price: str, inclusions: str = "") -> None:
    """Changes apply to new proposals only: a proposal already online keeps what it said."""
    name, amount, items = _clean(name, price, inclusions)
    con.execute("update packages set name = ?, price_inr = ?, inclusions_json = ? where id = ?", (name, amount, items, package_id))
    con.commit()


def set_active(con, package_id: int, active: bool) -> None:
    con.execute("update packages set active = ? where id = ?", (1 if active else 0, package_id))
    con.commit()


def get(con, package_id: int):
    return con.execute("select * from packages where id = ?", (package_id,)).fetchone()


def all_(con, active_only: bool = False) -> list[dict]:
    sql = "select * from packages" + (" where active = 1" if active_only else "") + " order by active desc, price_inr, id"
    return [dict(r) | {"inclusions": json.loads(r["inclusions_json"] or "[]")} for r in con.execute(sql)]
