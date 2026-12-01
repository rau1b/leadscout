"""Show & close: packages, deals, hosted proposals (Phase 4 Step 3), later invoices and payments."""


def inr(n) -> str:
    """Indian digit grouping: 125000 -> ₹1,25,000."""
    if n is None:
        return ""
    s = str(int(n))
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return "₹" + ",".join(groups + [tail])


def rupees(text: str) -> int | None:
    """'15,000' or '₹15000' -> 15000; '' -> None."""
    digits = "".join(ch for ch in str(text) if ch.isdigit())
    return int(digits) if digits else None
