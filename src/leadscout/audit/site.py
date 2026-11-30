"""Fetch a business website and run the cheap checks PageSpeed doesn't do."""

import asyncio
import codecs
import json
import re
from datetime import date
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from leadscout.audit.classify import classify_static

UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36"
)
PARKED = (
    "domain is for sale", "buy this domain", "this domain may be for sale", "domain parking",
    "parked free", "sedoparking", "hugedomains", "is parked", "under construction",
    "account suspended", "website coming soon", "index of /",
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_EMAIL = ("example.", "sentry", "wixpress", "domain.com", "email.com", "yourname", "@2x", "user@", "name@")
YEAR_RE = re.compile(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})", re.I)
JQUERY_RE = re.compile(r"jquery[.-]?(\d+\.\d+)", re.I)
WP_VERSION_RE = re.compile(r"wordpress\s+(\d+(?:\.\d+){1,2})", re.I)
BOOKING = ("calendly", "practo.com", "setmore", "simplybook", "acuityscheduling", "zcal.co", "book now", "book appointment",
           "book an appointment")
# Our own small rule set, matched against the page and its headers: (name, any of these in the lowercased HTML or headers).
TECH_RULES = (
    ("WordPress", ("wp-content", "wp-includes")),
    ("Wix", ("wixstatic.com", "x-wix-request-id")),
    ("Blogger", ("blogger.com", "blogspot.com")),
    ("Google Sites", ("sites.google.com",)),
    ("Shopify", ("cdn.shopify.com", "x-shopify-stage", "shopify.theme")),
    ("Linktree", ("linktr.ee",)),
    ("Elementor", ("elementor-",)),
    ("Divi", ("et_pb_", "/themes/divi/")),
)


def extract_emails(html: str, soup: BeautifulSoup) -> set[str]:
    found = {a["href"][7:].split("?")[0] for a in soup.select('a[href^="mailto:"]')}
    found |= set(EMAIL_RE.findall(soup.get_text(" ")))
    clean = set()
    for e in found:
        e = e.strip().strip(".").lower()
        if EMAIL_RE.fullmatch(e) and not any(j in e for j in JUNK_EMAIL) and not e.endswith((".png", ".jpg", ".webp", ".gif", ".svg")):
            clean.add(e)
    return clean


# shortcut: LocalBusiness and the schema.org subtypes local businesses here use most; add a type when a real site misses.
LOCAL_TYPES = {
    "localbusiness", "dentist", "physician", "medicalclinic", "medicalbusiness", "hospital", "pharmacy", "optician",
    "restaurant", "foodestablishment", "cafeorcoffeeshop", "bakery", "barorpub", "store", "clothingstore", "electronicsstore",
    "furniturestore", "homegoodsstore", "jewelrystore", "beautysalon", "hairsalon", "dayspa", "healthandbeautybusiness",
    "exercisegym", "sportsactivitylocation", "autorepair", "automotivebusiness", "professionalservice", "legalservice",
    "attorney", "accountingservice", "realestateagent", "homeandconstructionbusiness", "generalcontractor", "lodgingbusiness",
    "hotel", "travelagency", "childcare", "educationalorganization", "school",
}


def _types(node) -> set[str]:
    """Every schema.org @type in a JSON-LD block, lowercased, through @graph and nested lists."""
    if isinstance(node, list):
        return set().union(*map(_types, node)) if node else set()
    if not isinstance(node, dict):
        return set()
    t = node.get("@type")
    own = {x.lower() for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)}
    return own | _types(node.get("@graph", []))


def has_local_schema(soup: BeautifulSoup) -> bool:
    for s in soup.find_all("script", type=re.compile(r"ld\+json", re.I)):
        try:
            if _types(json.loads(s.string or "")) & LOCAL_TYPES:
                return True
        except ValueError:
            continue  # broken JSON-LD tells Google nothing either
    return False


def contact_seen(soup: BeautifulSoup, business: dict | None) -> dict:
    """Whether the business's own phone (last 10 digits) and locality or pincode appear on the page.
    None where the business has no such detail. Only yes/no is kept: never the phone itself."""
    business = business or {}
    phone = re.sub(r"\D", "", business.get("phone") or "")[-10:]
    text = soup.get_text(" ").lower()
    digits = re.sub(r"\D", "", text + " ".join(a.get("href", "") for a in soup.select('a[href^="tel:"]')))
    places = [p.strip().lower() for p in (business.get("locality"), business.get("postcode")) if p and p.strip()]
    return {
        "phone_on_page": int(phone in digits) if len(phone) == 10 else None,
        "address_on_page": int(any(p in text for p in places)) if places else None,
    }


# Words too common in business names to prove a page is theirs.
GENERIC_NAME_WORDS = {
    "restaurant", "hotel", "cafe", "bakery", "resort", "spa", "the", "and", "goa", "bar", "restro", "family",
    "pure", "veg", "guest", "house", "homestay", "stay", "inn", "lodge", "kitchen", "food", "foods", "pvt", "ltd", "shop",
    "store", "centre", "center", "clinic", "salon", "studio", "india", "indian", "new", "sweets", "dhaba", "beach",
    "pizza", "grill", "chicken", "biryani", "momo", "burger", "takeaway", "fish", "seafood", "snacks", "fast",
}
# "Grill Chicken Near Dominos": what follows is a landmark, not part of the name.
LANDMARK = re.compile(r"\b(?:near|opp\.?|opposite|behind)(?:\s|$)")
MIN_WORDS = 20  # fewer visible words than this: a JavaScript-built or empty page, too little to judge


def _words(text: str) -> list[str]:
    """Lowercased words, apostrophes dropped ("Andrade's" -> "andrades"), other punctuation a space."""
    return re.findall(r"[a-z0-9]+", re.sub(r"['\u2019`]", "", (text or "").lower()))


def _host(url: str | None) -> str:
    host = (urlparse(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def name_seen(soup: BeautifulSoup, business: dict | None, url: str | None = None) -> int | None:
    """Whether the page or its domain names the business: a distinctive word of its name (not a generic word or its
    locality) in the text or title, the name with spaces removed ("alakbar"), or either inside the domain
    (andradesdental.com, alakbar.in; words of 4+ letters). A domain that matches only a landmark in the name
    ("Grill Chicken Near Dominos" on dominos.co.in) is someone else's. None when there's nothing distinctive to look for."""
    business = business or {}
    place = set(_words(business.get("locality") or ""))
    name = business.get("name") or ""
    m = LANDMARK.search(name.lower())
    raw, landmark = (name[:m.start()], name[m.end():]) if m else (name, "")
    tokens = [w for w in _words(raw) if w not in GENERIC_NAME_WORDS and w not in place]
    words = {w for w in tokens if len(w) >= 3}
    words |= {w[:-1] for w in words if w.endswith("s") and re.search(rf"\b{w[:-1]}['\u2019]s\b", raw.lower())}  # "andrade"
    squashed = "".join(tokens)
    host = _host(url)
    landmarks = {w for w in _words(landmark) if len(w) >= 4 and w not in GENERIC_NAME_WORDS and w not in place}
    if not words and len(squashed) < 4:
        return 0 if any(w in host for w in landmarks) else None
    text_words = _words(soup.get_text(" "))
    found = (words & set(text_words)
             or (len(squashed) >= 4 and squashed in "".join(text_words))
             or any(len(w) >= 4 and w in host for w in words)
             or (len(squashed) >= 4 and squashed in host.replace("-", "")))
    return int(bool(found))


# Never part of a longer, spaced-out number: "+44 161 496 0000" holds no pincode or mobile.
INDIAN_MOBILE = re.compile(r"(?<![\d+])(?<!\d[\s-])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?![\s-]?\d)")
PINCODE = re.compile(r"(?<!\d)(?<!\d[\s-])[1-9]\d{2}\s?\d{3}(?![\s-]?\d)")


def india_seen(soup: BeautifulSoup, business: dict | None, url: str | None = None) -> int:
    """Whether the page or its domain shows an Indian business: "India" or "Goa" on the page or in the domain, the
    business's city, area or locality, +91 or an Indian mobile number, its own pincode (or one sharing its first 3
    digits), or a .in domain."""
    business = business or {}
    host = _host(url)
    if host.endswith(".in") or "goa" in host or "india" in host:
        return 1
    text = soup.get_text(" ") + " " + " ".join(a.get("href", "") for a in soup.select('a[href^="tel:"]'))
    words = set(_words(text))
    places = {"india", "goa"}
    for key in ("city", "area", "locality"):
        for part in (business.get(key) or "").split(","):
            if part.strip():
                places.add(" ".join(_words(part)))
    joined = " " + " ".join(_words(text)) + " "
    if any((p in words) if " " not in p else (f" {p} " in joined) for p in places if p):
        return 1
    post = re.sub(r"\D", "", business.get("postcode") or "")
    pins = {re.sub(r"\D", "", m.group(0)) for m in PINCODE.finditer(text)}
    own_pin = len(post) == 6 and any(p == post or p[:3] == post[:3] for p in pins)  # a bare 6-digit number may be a price
    return int("+91" in text or bool(INDIAN_MOBILE.search(text)) or own_pin)


def check_html(html: str, business: dict | None = None, url: str | None = None) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    low = html.lower()
    links = [a.get("href", "") for a in soup.find_all("a")]
    years = [int(y) for y in YEAR_RE.findall(html)]
    gen = soup.find("meta", attrs={"name": re.compile("^generator$", re.I)})
    desc = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
    generator = (gen.get("content") or "").strip() if gen else ""
    if not generator:
        if "wp-content" in low:
            generator = "WordPress"
        elif "wix.com" in low or "wixstatic" in low:
            generator = "Wix"
        elif "blogger.com" in low:
            generator = "Blogger"
    jq = JQUERY_RE.search(html)
    if jq and jq.group(1).startswith("1."):
        generator = (generator + f" + jQuery {jq.group(1)}").strip(" +")
    if "shockwave-flash" in low or ".swf" in low:
        generator = (generator + " + Flash").strip(" +")
    title = soup.title.get_text(" ", strip=True).lower() if soup.title else ""
    # Little text AND no scripts = an empty page. Little text WITH scripts is usually a JavaScript site.
    parked = (any(p in low for p in PARKED) or "for sale" in title
              or (len(soup.get_text(strip=True)) < 80 and not soup.find("script")))
    judge = not parked and len(_words(soup.get_text(" "))) >= MIN_WORDS  # too little text to say whose site it is
    return {
        "viewport": int(soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)}) is not None),
        "copyright_year": max(years) if years else None,
        "generator": generator[:80] or None,
        "has_whatsapp": int(any("wa.me" in h or "whatsapp.com" in h for h in links)),
        "has_tel": int(any(h.startswith("tel:") for h in links)),
        "has_maps": int("google.com/maps" in low or "maps.google" in low or "goo.gl/maps" in low or "maps.app.goo.gl" in low),
        "has_form": int(soup.find("form") is not None or any(b in low for b in BOOKING)),
        "has_title": int(bool(soup.title and soup.title.get_text(strip=True))),
        "has_description": int(bool(desc and (desc.get("content") or "").strip())),
        "has_schema": int(has_local_schema(soup)),
        **contact_seen(soup, business),
        "name_on_page": name_seen(soup, business, url) if judge else None,
        "india_on_page": india_seen(soup, business, url) if judge else None,
        "emails": extract_emails(html, soup),
        "parked": parked,
    }


def detect_tech(html: str, headers: dict | None = None) -> dict:
    """The technology a site is built with, from its HTML and headers: tech ("WordPress, Elementor, jQuery 1.12",
    or "Hand-made" when nothing matches) and cms_version (WordPress's, when the page states it)."""
    low = html.lower() + " " + " ".join(f"{k}: {v}" for k, v in (headers or {}).items()).lower()
    found = [name for name, marks in TECH_RULES if any(m in low for m in marks)]
    gen = BeautifulSoup(html, "html.parser").find("meta", attrs={"name": re.compile("^generator$", re.I)})
    wp = WP_VERSION_RE.search((gen.get("content") or "") if gen else "")
    if wp and "WordPress" not in found:
        found.insert(0, "WordPress")
    jq = JQUERY_RE.search(html)
    if jq and jq.group(1).startswith("1."):
        found.append(f"jQuery {jq.group(1)}")
    builders = [t for t in found if not t.startswith("jQuery")]
    return {"tech": ", ".join(found if builders else ["Hand-made", *found]), "cms_version": wp.group(1) if wp else None}


MAX_PAGES = 5  # the home page plus up to four of its contact, about and services pages
CRAWL_SECONDS = 40  # all the extra pages together; the home page keeps its own limits
PAGE_WORDS = ("contact", "about", "service")


def pages_to_visit(base: str, soup: BeautifulSoup, guess_contact: bool) -> list[str]:
    """Contact, about and services pages linked from the home page, on the same host. Without a contact link and
    without an email yet, try /contact and /contact-us from the site root."""
    host, urls = urlparse(base).hostname, []
    for a in soup.find_all("a", href=True):
        u = urljoin(base, a["href"]).split("#")[0]
        p = urlparse(u)
        text = f"{p.path} {a.get_text(' ')}".lower()
        same_site = p.scheme in ("http", "https") and p.hostname == host and u.rstrip("/") != base.rstrip("/")
        if same_site and u not in urls and any(w in text for w in PAGE_WORDS):
            urls.append(u)
    if guess_contact and not any("contact" in u.lower() for u in urls):
        urls += [urljoin(base, "/contact"), urljoin(base, "/contact-us")]  # from the site root, not the current folder
    return urls[:MAX_PAGES - 1]


async def _robots(client: httpx.AsyncClient, base: str) -> RobotFileParser:
    rp = RobotFileParser()
    try:
        r, text = await fetch(client, urljoin(base, "/robots.txt"))
    except (httpx.HTTPError, httpx.InvalidURL):
        rp.allow_all = True
        return rp
    if r.status_code in (401, 403):
        rp.disallow_all = True
    elif r.status_code >= 400:
        rp.allow_all = True
    else:
        rp.parse(text.splitlines())
    return rp


# Seen on any crawled page counts. Title and description are the home page's own.
SITE_WIDE = ("has_whatsapp", "has_tel", "has_maps", "has_form", "has_schema", "phone_on_page", "address_on_page", "name_on_page",
             "india_on_page")


async def crawl(client: httpx.AsyncClient, base: str, soup: BeautifulSoup, guess_contact: bool, business: dict | None = None) -> dict:
    """Read the site's other pages (robots.txt obeyed) for emails, WhatsApp, booking, map, tel: links, schema and
    the business's own phone and locality."""
    found = {"emails": set(), "has_whatsapp": 0, "has_tel": 0, "has_maps": 0, "has_form": 0}
    urls = pages_to_visit(base, soup, guess_contact)
    if not urls:
        return found
    robots = await _robots(client, base)
    for u in urls:
        if not robots.can_fetch("*", u):
            continue
        try:
            r, text = await fetch(client, u)
        except (httpx.HTTPError, httpx.InvalidURL):
            continue
        if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
            continue
        page = check_html(text, business, u)
        found["emails"] |= page["emails"]
        for k in SITE_WIDE:
            if page[k]:
                found[k] = 1  # a miss here never overrides the home page's own answer
            elif page[k] == 0 and k in ("name_on_page", "india_on_page"):
                found.setdefault(k, 0)  # a readable page that doesn't show it, when the home page was too empty to say
    return found


MAX_BYTES = 2_000_000  # enough for any real home page; stops one huge file from stalling a search


async def fetch(client: httpx.AsyncClient, url: str, **kw) -> tuple[httpx.Response, str]:
    """GET at most MAX_BYTES of the body and decode it. Returns (response, text)."""
    async with client.stream("GET", url, **kw) as resp:
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) >= MAX_BYTES:
                break
    return resp, bytes(body[:MAX_BYTES]).decode(_codec(resp.charset_encoding), errors="replace")


def _codec(name: str | None) -> str:
    """The page's declared charset if Python knows it, else utf-8. Sites declare things like "utf8mb4" or "none"."""
    try:
        return codecs.lookup(name or "utf-8").name
    except LookupError:
        return "utf-8"


async def _get(client: httpx.AsyncClient, url: str) -> tuple[httpx.Response | None, str, str | None]:
    """Fetch, telling a dead domain apart from a slow server or a certificate quirk. Returns (response, text, error)."""
    try:
        return *(await fetch(client, url)), None
    except httpx.InvalidURL:
        return None, "", "invalid_url"  # e.g. "http://site.com:80a" in the listing; not an HTTPError subclass
    except httpx.ConnectError as e:
        msg = str(e).lower()
        if "getaddrinfo" in msg or "name or service not known" in msg or "nodename nor servname" in msg:
            return None, "", "dns"  # the domain no longer resolves: expired or never set up
        if "certificate" in msg or "ssl" in msg:
            # Load it anyway so the page can still be checked, but report the broken certificate.
            async with httpx.AsyncClient(headers=client.headers, follow_redirects=True, timeout=20, verify=False) as insecure:
                try:
                    return *(await fetch(insecure, url)), "bad_certificate"
                except httpx.HTTPError:
                    return None, "", "ssl"
        return None, "", "connect"
    except httpx.TimeoutException:
        try:
            return *(await fetch(client, url, timeout=45)), None
        except httpx.HTTPError:
            return None, "", "timeout"
    except httpx.HTTPError as e:
        return None, "", type(e).__name__


async def audit_site(client: httpx.AsyncClient, url: str, business: dict | None = None) -> dict:
    """Returns audit fields; site_class is 'real' or 'broken'. `business` (phone, locality, postcode) lets the
    check say whether the site shows them."""
    if "://" not in url:
        url = "http://" + url
    result = {"site_class": "broken", "final_url": None, "status_code": None, "https": 0, "found_emails": set()}
    resp, text, err = await _get(client, url)
    if resp is None:
        result["fetch_error"] = err
        return result
    result.update(final_url=str(resp.url), status_code=resp.status_code, https=int(resp.url.scheme == "https"))
    landed = classify_static(str(resp.url))
    if landed in ("social_only", "directory_only", "dead_google_site"):
        # A short link that lands on Google search, a booking site or a social page is a listing link, not their site:
        # nothing on that page is theirs, so it isn't checked or crawled.
        return {**result, "site_class": landed}
    if err == "bad_certificate":
        result.update(https=0, fetch_error=err)  # some browsers and phones warn, so it's not working HTTPS
    if resp.status_code in (401, 403, 429, 503):
        # Bot protection (e.g. Cloudflare): the site exists, we just can't inspect it. PageSpeed still can.
        result["site_class"] = "real"
        result["fetch_error"] = result.get("fetch_error") or f"blocked ({resp.status_code})"  # keep bad_certificate
        return result
    if resp.status_code >= 400:
        result["fetch_error"] = f"HTTP {resp.status_code}"
        return result
    if "html" not in resp.headers.get("content-type", "html"):
        result["site_class"] = "real"
        return result
    checks = check_html(text, business, str(resp.url))
    emails = checks.pop("emails")
    parked = checks.pop("parked")
    result.update(checks)
    result.update(detect_tech(text, dict(resp.headers)))
    result["site_class"] = "broken" if parked else "real"
    if not parked:
        try:
            more = await asyncio.wait_for(crawl(client, str(resp.url), BeautifulSoup(text, "html.parser"), not emails, business),
                                          CRAWL_SECONDS)
        except TimeoutError:
            more = {}  # the home page's findings stand
        emails |= more.pop("emails", set())
        for k, v in more.items():
            result[k] = int(bool(result.get(k)) or bool(v))
    result["found_emails"] = emails
    return result


def is_outdated(copyright_year: int | None) -> bool:
    return bool(copyright_year and copyright_year <= date.today().year - 3)
