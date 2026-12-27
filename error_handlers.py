"""
error_handlers.py - Global Flask error handlers for Mistral NeX Stocks.

Provides a unified error response format:
    {"ok": False, "error": "...", "code": "...", "error_code": int}

Usage:
    from error_handlers import AppError, register_error_handlers
    raise AppError("Invalid input", status_code=400, error_code="INVALID_INPUT")
"""

import re
from typing import Any

from flask import Flask, current_app
from flask_wtf.csrf import CSRFError
from werkzeug.exceptions import HTTPException


class AppError(Exception):
    """Application-level error with structured JSON response.

    All API endpoints should raise AppError rather than calling
    error_response() directly to ensure consistent error format.
    """

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_code: Any | None = None,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details or {}


def _build_error_response(
    message: str,
    status_code: int,
    error_code: Any | None = None,
    details: dict | None = None,
) -> tuple:
    """Build a unified error response.

    Delegates to ``utils.stock_payload.error_response`` (H-3), the single owner
    of the error envelope, so the AppError/exception path and the route path
    produce identical JSON shapes from one implementation.
    """
    from utils.stock_payload import error_response

    return error_response(error_code, status_code, details=details, message=message)


def register_error_handlers(app: Flask) -> None:
    """Register all global error handlers on the Flask app."""
    from error_codes import ErrorCode

    @app.errorhandler(AppError)
    def handle_app_error(error: AppError):
        return _build_error_response(
            message=error.message,
            status_code=error.status_code,
            error_code=error.error_code,
            details=error.details,
        )

    @app.errorhandler(CSRFError)
    def csrf_error(error: CSRFError):
        # Preserve the CSRF failure phrase so frontend auto-refresh
        # (isCsrfRejection in static/js/utils.js) can distinguish CSRF
        # rejections from generic 400 BadRequest validation errors.
        desc = str(getattr(error, "description", "") or "").strip()
        if desc and re.search(r"csrf token", desc, re.IGNORECASE):
            reason = desc
        elif desc:
            reason = f"CSRF token validation failed: {desc}"
        else:
            reason = "The CSRF token is missing or invalid."
        return _build_error_response(
            message="Bad Request",
            status_code=400,
            error_code=ErrorCode.BAD_REQUEST,
            details={"reason": reason},
        )

    @app.errorhandler(400)
    def bad_request_error(error):
        # Do not forward Werkzeug's HTTPException.description to clients:
        # it can reveal framework internals (e.g. "The browser (or proxy)
        # sent a request that this server could not understand"). The server
        # log still records the full error for diagnosis.
        current_app.logger.debug("400 error description: %s", getattr(error, "description", None))
        return _build_error_response(
            message="Bad Request",
            status_code=400,
            error_code=ErrorCode.BAD_REQUEST,
            details={"reason": None},
        )

    @app.errorhandler(403)
    def forbidden_error(error):
        return _build_error_response(
            message="Forbidden",
            status_code=403,
            error_code=ErrorCode.FORBIDDEN,
            details={"reason": None},
        )

    @app.errorhandler(404)
    def not_found_error(error):
        return _build_error_response(
            message="Not Found",
            status_code=404,
            error_code=ErrorCode.NOT_FOUND,
            details={"reason": None},
        )

    @app.errorhandler(405)
    def method_not_allowed_error(error):
        resp, status_code = _build_error_response(
            message="Method Not Allowed",
            status_code=405,
            error_code=ErrorCode.METHOD_NOT_ALLOWED,
            details={"reason": None},
        )
        valid_methods = getattr(error, "valid_methods", None)
        if valid_methods:
            resp.headers["Allow"] = ", ".join(sorted(valid_methods))
        return resp, status_code

    @app.errorhandler(413)
    def payload_too_large_error(error):
        return _build_error_response(
            message="Payload Too Large",
            status_code=413,
            error_code=ErrorCode.PAYLOAD_TOO_LARGE,
            details={"reason": None},
        )

    @app.errorhandler(429)
    def rate_limit_error(error):
        return _build_error_response(
            message="Too Many Requests",
            status_code=429,
            error_code=ErrorCode.TOO_MANY_REQUESTS,
            details={"reason": None},
        )

    @app.errorhandler(500)
    def internal_server_error(error):
        current_app.logger.error("Internal server error: %s", error)
        return _build_error_response(
            message="Internal Server Error",
            status_code=500,
            error_code=ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": None},
        )

    @app.errorhandler(TimeoutError)
    def handle_timeout_error(error):
        current_app.logger.warning("Timeout error: %s", error)
        return _build_error_response(
            message="Service Unavailable (Timeout)",
            status_code=503,
            error_code=ErrorCode.TIMEOUT_ERROR,
            details={"reason": None},
        )

    @app.errorhandler(Exception)
    def handle_exception(error):
        """Catch-all exception handler to prevent stack trace leakage in production."""
        if isinstance(error, HTTPException):
            code_mapping = {
                400: ErrorCode.BAD_REQUEST,
                403: ErrorCode.FORBIDDEN,
                404: ErrorCode.NOT_FOUND,
                405: ErrorCode.METHOD_NOT_ALLOWED,
                413: ErrorCode.PAYLOAD_TOO_LARGE,
                429: ErrorCode.TOO_MANY_REQUESTS,
            }
            # Do not forward Werkzeug's HTTPException.description to clients:
            # it can reveal framework internals. The server log still records
            # the full error for diagnosis.
            current_app.logger.debug(
                "HTTPException caught: code=%s description=%s",
                error.code,
                error.description,
            )
            # API-4: statuses outside the table (415/422/502/503/...) must not
            # degrade to error_code 9999 / code null — derive a typed code from
            # the status class so the envelope stays specific.
            mapped_code = code_mapping.get(error.code) if error.code is not None else None
            if mapped_code is None and error.code is not None:
                if 400 <= error.code < 500:
                    mapped_code = ErrorCode.BAD_REQUEST
                elif error.code >= 500:
                    mapped_code = ErrorCode.SYSTEM_ERROR
            return _build_error_response(
                message=error.name or "HTTP Error",
                status_code=error.code or 500,
                error_code=mapped_code,
                details={"reason": None},
            )

        # The response body is always generic; the stack trace must still reach
        # the server-side log in every environment so production failures can
        # be diagnosed from the log files.
        current_app.logger.error("Unhandled exception: %s", error, exc_info=True)
        return _build_error_response(
            message="Internal Server Error",
            status_code=500,
            error_code=ErrorCode.INTERNAL_SERVER_ERROR,
            details={"reason": None},
        )
