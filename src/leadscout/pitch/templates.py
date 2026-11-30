"""Free, offline pitch templates. Every pitch names a real, measured problem for that business."""

from leadscout import places
from leadscout.audit import findings

OPT_OUT = "P.S. No worries if this isn't a good fit right now. Just reply \"no\" and I won't email you again."


CATEGORY_PLURALS = {
    "dentist": "dentists", "general_dentistry": "dentists", "dental_clinic": "dental clinics",
    "real_estate_service": "real estate agents", "real_estate_agent": "real estate agents",
    "home_developer": "builders", "interior_design": "interior designers", "interior_designer": "interior designers",
    "computer_coaching": "coaching centres", "educational_service": "coaching centres", "tutoring_service": "tutors",
    "beauty_salon": "beauty salons", "gym": "gyms", "restaurant": "restaurants", "school": "schools",
    "hospital": "hospitals", "clinic": "clinics", "architect": "architects", "lawyer": "lawyers",
}


GOOGLE_SITES_CLOSED = 2024  # Google Business Profile websites (business.site) stopped working in March 2024

# A category ending in one of these nouns pluralises it: "indian_restaurant" -> "Indian restaurants".
# Indian English: "center" and "centre" are both "centres".
PLURAL_NOUNS = {
    "restaurant": "restaurants", "cafe": "cafes", "salon": "salons", "hotel": "hotels", "gym": "gyms", "school": "schools",
    "academy": "academies", "studio": "studios", "clinic": "clinics", "store": "stores", "shop": "shops", "agency": "agencies",
    "centre": "centres", "center": "centres", "service": "services", "dentist": "dentists", "doctor": "doctors",
    "lawyer": "lawyers", "architect": "architects", "photographer": "photographers", "bakery": "bakeries",
    "pharmacy": "pharmacies",
}
PROPER_WORDS = {"indian", "south", "north", "goan", "chinese", "italian", "continental", "punjabi", "mughlai", "konkani", "thai",
                "japanese", "mexican", "lebanese"}


def category_of(f) -> str | None:
    """The category a lead is named by everywhere (pitch, printed report): Overture's plain basic_category (contract C3),
    else the detailed category."""
    return f.get("basic_category") or f.get("category")


def nice_category(cat: str | None) -> str:
    """A category in plain plural words: "south_indian_restaurant" -> "South Indian restaurants"."""
    if not cat:
        return "local businesses"
    if cat in CATEGORY_PLURALS:
        return CATEGORY_PLURALS[cat]
    words = [w.capitalize() if w in PROPER_WORDS else w for w in cat.replace("_", " ").split()]
    if words and words[-1] in PLURAL_NOUNS:
        return " ".join(words[:-1] + [PLURAL_NOUNS[words[-1]]])
    return " ".join(words) + " businesses"


def possessive(name: str) -> str:
    return name + ("'" if name.endswith("s") else "'s")


# What a pitch says about a working site's findings, in the order they're worth leading with. {} is the finding's value.
ISSUES = (
    # Not "browsers show a warning": Chrome often works around a missing intermediate certificate, which our check fails.
    ("bad_certificate", "its security certificate has a problem, so some browsers and phones may warn visitors"),
    ("slow_mobile_load", "it takes {} seconds to show its main content on a phone"),
    ("slow_mobile_score", "it scores {}/100 on Google's mobile speed test"),
    ("no_mobile_viewport", "it isn't built for mobile screens, so phone visitors have to pinch and zoom"),
    ("no_https", "it has no HTTPS, so browsers mark it \"Not secure\""),
    ("old_copyright", "the footer still says © {}, which makes it look unmaintained"),
)


def problem(f: dict) -> tuple[str, str]:
    """(subject, problem paragraph) from this business's top findings."""
    n = f["name"]
    by_code = {x["code"]: x for x in findings.build(f, f)}
    if "website_not_theirs" in by_code:
        raise ValueError("The listing's website doesn't look like theirs. Check it by hand before pitching.")
    if "no_website" in by_code:
        return (
            f"{n} has no website yet",
            f"When people in {place_of(f, 'your area')} search for {nice_category(category_of(f))}, {n} shows up "
            "with no website to click. Most of them pick a competitor who has one.",
        )
    if "dead_google_site" in by_code:
        return (
            f"The website link on {possessive(n)} listing is dead",
            f"Your listing still links to a business.site page. Google shut those sites down in {GOOGLE_SITES_CLOSED}, "
            "so anyone who taps \"Website\" lands on an error page.",
        )
    if "social_only" in by_code:
        return (
            f"{n} is only on social media",
            "Right now customers can only find you through a social media page. That works for people who "
            "already follow you, but new customers searching Google expect a proper website.",
        )
    if "listing_only" in by_code:
        return (
            f"{possessive(n)} customers land on a directory, not your site",
            "Your listing sends people to a directory page, where your competitors are listed right next to you.",
        )
    if "domain_dead" in by_code:
        return (
            f"{possessive(n)} website address has stopped working",
            f"The website on your listing ({f['website']}) no longer opens. The domain looks like it has "
            "expired, so every customer who taps it gets an error page.",
        )
    if "site_broken" in by_code or "site_parked" in by_code:
        return (
            f"{possessive(n)} website isn't loading",
            f"I tried to open {f['website']} and it didn't load properly. Every customer who tries it "
            "right now hits the same wall.",
        )
    if "free_subdomain" in by_code:
        return (
            f"A proper website for {n}",
            f"Your website runs on a free subdomain ({f['website']}). It works, but it looks less "
            "trustworthy to new customers and is harder to find on Google.",
        )
    # A real site: lead with the worst measured problems. One speed fact is enough, and a score only below 50.
    if "slow_mobile_load" in by_code or int((by_code.get("slow_mobile_score") or {}).get("value") or 100) >= 50:
        by_code.pop("slow_mobile_score", None)
    issues = [text.format(by_code[code]["value"]) for code, text in ISSUES if code in by_code]
    if not issues and "no_whatsapp" in by_code:
        issues.append("there's no WhatsApp button, which is how most customers here prefer to reach a business")
    if not issues:
        # Blocked, or no PageSpeed score: we measured nothing, and pitches cite only measured facts.
        raise ValueError("Nothing was measured on this website, so there's no honest problem to pitch.")
    load = by_code.get("slow_mobile_load")
    subject = f"{possessive(n)} website takes {load['value']}s to load on mobile" if load else f"A few quick wins for {possessive(n)} website"
    # Only what we measured for this site: no borrowed industry statistics.
    ran_psi = f.get("perf_score") is not None or f.get("lcp_s")
    intro = "I ran Google's free speed and mobile test on your website, and " if ran_psi else "I had a look at your website, and "
    body = intro + "; ".join(issues[:2]) + "."
    return subject, body


def has_measured_problem(f: dict) -> bool:
    try:
        problem(f)
        return True
    except ValueError:
        return False


def place_of(f: dict, home: str) -> str:
    """Where the lead is: the searched neighbourhood, else its locality or city."""
    area = f.get("area") or ""
    if "," in area:
        return area.split(",")[0].strip()
    return f.get("locality") or f.get("city") or home


def is_local(f: dict, home: str) -> bool:
    city = (f.get("city") or f.get("locality") or "").strip().lower()
    home = home.strip().lower()
    # Hyderabad and Secunderabad are one metro; treat twin names as local.
    twins = {"secunderabad": "hyderabad", "bangalore": "bengaluru", "bombay": "mumbai", "gurgaon": "gurugram", "new delhi": "delhi",
             "panjim": "panaji", "madgaon": "margao"}
    if not city or twins.get(city, city) == twins.get(home, home):
        return True
    # Home can be a state (e.g. "Goa"): any town in that state is local.
    if home in city.split():
        return True
    place = places.best_match(city)
    return bool(place) and place["state"].strip().lower() == home


def signature(s: dict) -> str:
    """Sign-off from whichever sender details are filled in; blank ones are left out."""
    studio = ", ".join(x for x in (s.get("business"), s.get("city")) if x)
    lines = [s.get("name"), studio, s.get("phone"), s.get("portfolio")]
    return "Regards,\n" + "\n".join(x for x in lines if x)


def intro(s: dict) -> str:
    """'Hi, I'm Asha from Shinnen Creative in Goa.' or, with no name, 'Hi, this is Shinnen Creative in Goa.'"""
    where = f"{s['business']} in {s['city']}" if s.get("city") else s["business"]
    return f"Hi, I'm {s['name']} from {where}." if s.get("name") else f"Hi, this is {where}."


def location_line(f: dict, cfg) -> str:
    """Honest about where you are: never claims to be local to a lead in another city."""
    s, p = cfg.sender, cfg.pitch
    if is_local(f, s["city"]):
        return f"{p['pitch_line']} here in {s['city']}."
    return f"{p['pitch_line']}. I'm based in {s['city']} and work with businesses across India, all online."


def render(f: dict, cfg) -> dict:
    s = cfg.sender
    p = cfg.pitch
    subject, prob = problem(f)
    body = (
        f"Hi {f['name']} team,\n\n"
        f"I came across {f['name']} while looking at {nice_category(category_of(f))} in {place_of(f, s['city'])}.\n\n"
        f"{prob}\n\n"
        f"{location_line(f, cfg)} Would you like {p['offer']}? No cost and no obligation; "
        "if you like it, we can talk about the rest.\n\n"
        f"{signature(s)}\n\n"
        f"{OPT_OUT}"
    )
    whatsapp = (
        f"{intro(s)} {prob} "
        f"Would you like {p['offer']}? No cost. If not, just say no and I won't message again."
    )
    return {"subject": subject, "body": body, "whatsapp": whatsapp[:600]}


def followup(f: dict, cfg) -> tuple[str, str]:
    s = cfg.sender
    return (
        f"Re: {f['subject']}",
        f"Hi {f['name']} team,\n\nJust checking you saw my note below. Happy to send over "
        f"{cfg.pitch['offer']} for {f['name']} this week, free.\n\n"
        f"{signature(s)}\n\n{OPT_OUT}",
    )
