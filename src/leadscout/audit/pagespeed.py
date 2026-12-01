"""Google PageSpeed Insights (free). Mobile strategy = mid-range phone on slow 4G."""

import asyncio

import httpx

PSI = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
CATEGORIES = ("PERFORMANCE", "SEO", "ACCESSIBILITY", "BEST_PRACTICES")
MAX_LCP_MS, MAX_CLS = 60_000, 5  # beyond these Lighthouse measured its own trouble (One Bite: 173.7 s)


async def run(client: httpx.AsyncClient, url: str, api_key: str = "") -> dict:
    params = [("url", url), ("strategy", "mobile"), *(("category", c) for c in CATEGORIES)]
    if api_key:
        params.append(("key", api_key))
    for attempt in range(3):
        try:
            resp = await client.get(PSI, params=params, timeout=120)
        except httpx.HTTPError as e:
            err = type(e).__name__
        else:
            if resp.status_code == 200:
                return parse(resp.json())
            err = f"HTTP {resp.status_code}"
            if resp.status_code not in (429, 500, 502, 503):
                break
        await asyncio.sleep(5 * (attempt + 1))
    return {"psi_error": err}


def parse(data: dict) -> dict:
    """Scores 0-100, LCP/CLS/INP (real-user field data when Google has it, else the lab run) and the
    final screenshot as a data URL under "screenshot" (the caller saves it to a file)."""
    lh = data.get("lighthouseResult", {})
    audits = lh.get("audits", {})
    cats = lh.get("categories", {})

    def score(key):
        s = cats.get(key, {}).get("score")
        return round(s * 100) if s is not None else None

    def num(key):
        return audits.get(key, {}).get("numericValue")

    lcp, tbt, cls, inp = num("largest-contentful-paint"), num("total-blocking-time"), num("cumulative-layout-shift"), None
    field = data.get("loadingExperience", {}).get("metrics", {})
    if field:
        def p75(key):
            return field.get(key, {}).get("percentile")

        lcp, inp = p75("LARGEST_CONTENTFUL_PAINT_MS") or lcp, p75("INTERACTION_TO_NEXT_PAINT")
        if p75("CUMULATIVE_LAYOUT_SHIFT_SCORE") is not None:
            cls = p75("CUMULATIVE_LAYOUT_SHIFT_SCORE") / 100  # field CLS comes as a whole number: 10 = 0.10
    # Impossible timings are a broken run, not a slow site: not measured. The scores are kept.
    if (lh.get("runtimeError") or {}).get("code") not in (None, "", "NO_ERROR"):  # some runs report {"code": "NO_ERROR"}
        lcp = tbt = cls = inp = None
    if lcp is not None and lcp > MAX_LCP_MS:
        lcp = None
    if cls is not None and cls > MAX_CLS:
        cls = None
    return {
        "perf_score": score("performance"),
        "seo_score": score("seo"),
        "a11y_score": score("accessibility"),
        "best_practices_score": score("best-practices"),
        "lcp_s": round(lcp / 1000, 1) if lcp is not None else None,
        "tbt_ms": round(tbt) if tbt is not None else None,
        "cls": round(cls, 3) if cls is not None else None,
        "inp_ms": round(inp) if inp is not None else None,
        "field_data": int(bool(field)),
        "screenshot": audits.get("final-screenshot", {}).get("details", {}).get("data"),
        "psi_error": None,
    }
