"""Regression tests for the 2026-12-29 review fixes in ``routes/system/csp_report.py``.

Covers:
  * ``_sanitize_csp_report_for_log`` no longer raising ``OverflowError`` on JSON
    integers beyond float range (``math.isfinite(10**400)`` raises), which used
    to abort the whole report with a 500 from the unauthenticated endpoint.
  * ``_csp_origin_for_log`` keeping RFC 3986 brackets around IPv6 literals.
"""

from __future__ import annotations

HUGE_INT = 10**400


def test_sanitizer_drops_out_of_float_range_int_but_keeps_finite_numbers():
    from routes.system.csp_report import _sanitize_csp_report_for_log

    sanitized = _sanitize_csp_report_for_log(
        {
            "line-number": HUGE_INT,
            "column-number": 7,
            "status-code": 200,
            "violated-directive": "script-src",
        }
    )

    assert sanitized == {
        "column-number": 7,
        "status-code": 200,
        "violated-directive": "script-src",
    }


def test_sanitizer_still_rejects_non_finite_and_boolean_numbers():
    from routes.system.csp_report import _sanitize_csp_report_for_log

    sanitized = _sanitize_csp_report_for_log(
        {
            "line-number": float("inf"),
            "column-number": float("nan"),
            "status-code": True,
        }
    )

    assert sanitized == {}


def test_csp_origin_for_log_keeps_ipv6_brackets():
    from routes.system.csp_report import _csp_origin_for_log

    assert _csp_origin_for_log("http://[::1]:8080/?token=secret") == "http://[::1]:8080"
    assert _csp_origin_for_log("http://[2001:DB8::1]/x") == "http://[2001:db8::1]"
    assert _csp_origin_for_log("https://Example.COM:443/path?q=1") == "https://example.com:443"


def test_csp_route_sanitizes_huge_legacy_line_number(monkeypatch):
    from app import app
    from routes.system import csp_report as csp_report_module

    captured: list[dict] = []
    real_sanitizer = csp_report_module._sanitize_csp_report_for_log

    def _spy(report):
        result = real_sanitizer(report)
        captured.append(result)
        return result

    monkeypatch.setattr(csp_report_module, "_sanitize_csp_report_for_log", _spy)

    response = app.test_client().post(
        "/api/csp-report",
        json={
            "csp-report": {
                "document-uri": "http://localhost/main?token=secret",
                "violated-directive": "script-src",
                "line-number": HUGE_INT,
                "column-number": 7,
            }
        },
    )

    assert response.status_code == 204
    assert captured == [
        {
            "document-uri": "http://localhost",
            "violated-directive": "script-src",
            "column-number": 7,
        }
    ]


def test_csp_route_sanitizes_huge_modern_line_number(monkeypatch):
    from app import app
    from routes.system import csp_report as csp_report_module

    captured: list[dict] = []
    real_sanitizer = csp_report_module._sanitize_csp_report_for_log

    def _spy(report):
        result = real_sanitizer(report)
        captured.append(result)
        return result

    monkeypatch.setattr(csp_report_module, "_sanitize_csp_report_for_log", _spy)

    response = app.test_client().post(
        "/api/csp-report",
        json=[
            {
                "type": "csp-violation",
                "body": {
                    "documentURL": "http://[::1]:8080/page?token=secret",
                    "effectiveDirective": "script-src",
                    "lineNumber": HUGE_INT,
                },
            }
        ],
    )

    assert response.status_code == 204
    assert captured == [
        {
            "document-uri": "http://[::1]:8080",
            "effective-directive": "script-src",
        }
    ]
