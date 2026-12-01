"""Impossible PageSpeed timings are "not measured"; the score is kept. Offline."""

from leadscout.audit import findings, pagespeed


def _psi(lcp_ms=7800, cls=0.25, runtime_error=None):
    lh = {
        "categories": {"performance": {"score": 0.26}, "seo": {"score": 0.8}, "accessibility": {"score": 0.7},
                       "best-practices": {"score": 0.75}},
        "audits": {"largest-contentful-paint": {"numericValue": lcp_ms}, "total-blocking-time": {"numericValue": 900},
                   "cumulative-layout-shift": {"numericValue": cls}},
    }
    if runtime_error:
        lh["runtimeError"] = runtime_error
    return {"lighthouseResult": lh}


def _codes(psi):
    return {f["code"]: f["value"] for f in findings.speed({}, psi, "https://onebite.co.in/")}


def test_a_normal_run_is_unchanged():
    p = pagespeed.parse(_psi())
    assert (p["perf_score"], p["lcp_s"], p["cls"], p["tbt_ms"]) == (26, 7.8, 0.25, 900)
    assert _codes(p) == {"slow_mobile_score": "26", "slow_mobile_load": "7.8"}


def test_lcp_over_a_minute_is_not_measured():
    p = pagespeed.parse(_psi(lcp_ms=173700))  # One Bite's 173.7 s
    assert p["lcp_s"] is None and p["perf_score"] == 26 and p["cls"] == 0.25
    assert _codes(p) == {"slow_mobile_score": "26"}  # no slow_mobile_load from a bad timing


def test_cls_over_five_is_not_measured():
    p = pagespeed.parse(_psi(cls=7.2))
    assert p["cls"] is None and p["lcp_s"] == 7.8 and p["perf_score"] == 26


def test_a_runtime_error_means_no_timings_but_the_score_stays():
    p = pagespeed.parse(_psi(runtime_error={"code": "NO_FCP", "message": "The page did not paint any content."}))
    assert (p["lcp_s"], p["cls"], p["tbt_ms"], p["inp_ms"]) == (None, None, None, None)
    assert p["perf_score"] == 26 and _codes(p) == {"slow_mobile_score": "26"}


def test_a_no_error_runtime_error_keeps_its_timings():
    p = pagespeed.parse(_psi(runtime_error={"code": "NO_ERROR"}))
    assert (p["perf_score"], p["lcp_s"], p["cls"], p["tbt_ms"]) == (26, 7.8, 0.25, 900)
    assert _codes(p) == {"slow_mobile_score": "26", "slow_mobile_load": "7.8"}
