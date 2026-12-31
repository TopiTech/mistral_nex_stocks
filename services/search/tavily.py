import logging
import time
from contextvars import ContextVar
from typing import Any

import requests
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_any,
    wait_exponential,
)
from tenacity.stop import stop_base

import trend_sources as ts
from utils.http_utils import (
    close_response_quietly,
)
from utils.http_utils import (
    extract_external_error_metadata as _external_error_metadata,
)
from utils.normalization import normalize_search_limit

logger = logging.getLogger(__name__)

_TAVILY_REQUEST_TIMEOUT_SEC = 10.0
_TAVILY_TOTAL_DEADLINE_SEC = 18.0
_TAVILY_CIRCUIT_NAME = "tavily"
_TAVILY_SHARED_DEADLINE: ContextVar[float | None] = ContextVar(
    "tavily_shared_deadline", default=None
)
_TAVILY_SINGLE_ATTEMPT: ContextVar[bool] = ContextVar("_tavily_single_attempt", default=False)


class _StopBeforeSharedTavilyDeadline(stop_base):
    """Stop before retry sleep would cross the current Tavily collection deadline."""

    def __call__(self, retry_state: Any) -> bool:
        deadline = _TAVILY_SHARED_DEADLINE.get()
        if deadline is None:
            return False
        now = time.monotonic()
        if now >= deadline:
            return True
        upcoming_sleep = float(getattr(retry_state, "upcoming_sleep", 0.0) or 0.0)
        return now + upcoming_sleep >= deadline


_STOP_BEFORE_SHARED_TAVILY_DEADLINE = _StopBeforeSharedTavilyDeadline()


def _is_tavily_circuit_open() -> bool:
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None and hasattr(market, "is_circuit_open"):
            return bool(market.is_circuit_open(_TAVILY_CIRCUIT_NAME))
    except Exception:
        pass
    return False


def _report_tavily_circuit(success: bool) -> None:
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None and hasattr(market, "report_circuit_result"):
            market.report_circuit_result(_TAVILY_CIRCUIT_NAME, success)
    except Exception:
        pass


def _is_tavily_circuit_half_open() -> bool:
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None and hasattr(market, "get_circuit_state"):
            state = market.get_circuit_state(_TAVILY_CIRCUIT_NAME)
            # CircuitState is a class with dict-style access, not a dict
            # subclass; isinstance(state, dict) was always False and disabled
            # the single-probe guard in HALF_OPEN.
            return state is not None and state.get("status") == "HALF_OPEN"
    except Exception:
        pass
    return False


def _try_claim_tavily_probe() -> bool:
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None and hasattr(market, "try_claim_circuit_probe"):
            return bool(market.try_claim_circuit_probe(_TAVILY_CIRCUIT_NAME))
    except Exception:
        pass
    return True


_DEFAULT_IS_TAVILY_CIRCUIT_OPEN = _is_tavily_circuit_open
_DEFAULT_IS_TAVILY_CIRCUIT_HALF_OPEN = _is_tavily_circuit_half_open
_DEFAULT_TRY_CLAIM_TAVILY_PROBE = _try_claim_tavily_probe


def _release_tavily_probe() -> None:
    try:
        from app_state import app_state

        market = getattr(app_state, "market", None)
        if market is not None and hasattr(market, "release_circuit_probe"):
            market.release_circuit_probe(_TAVILY_CIRCUIT_NAME)
    except Exception:
        pass


def _extract_tavily_status_code(exc: BaseException | None) -> int | None:
    if exc is None:
        return None
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None and not isinstance(status, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None


_TAVILY_SDK_TIMEOUT_NAMES = frozenset({"TimeoutError"})
_TAVILY_SDK_FATAL_NAMES = frozenset(
    {
        "InvalidAPIKeyError",
        "MissingAPIKeyError",
        "ForbiddenError",
        "UsageLimitExceededError",
        "TavilyKeylessLimitError",
    }
)


def _is_tavily_sdk_exception(exc: BaseException, names: frozenset[str]) -> bool:
    return type(exc).__module__.startswith("tavily") and type(exc).__name__ in names


def _is_tavily_circuit_failure(exc: BaseException) -> bool:
    """True for transient/server availability failures that should advance circuit breaker."""
    status = _extract_tavily_status_code(exc)
    if status is not None:
        return status >= 500
    if _is_tavily_sdk_exception(exc, _TAVILY_SDK_TIMEOUT_NAMES):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in ("timeout", "timed out", "connectionerror", "connection reset", "connection aborted")
    )


def _is_tavily_fatal_batch_error(exc: BaseException) -> bool:
    """True when an auth/rate-limit/quota error makes remaining queries futile."""
    status = _extract_tavily_status_code(exc)
    if status in (401, 403, 429, 432, 433):
        return True
    if _is_tavily_sdk_exception(exc, _TAVILY_SDK_FATAL_NAMES):
        return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in ("unauthorized", "invalid api key", "too many requests", "rate limit", "usage limit")
    )


def _log_tavily_retry(retry_state: Any) -> None:
    """Log retry metadata without Tenacity's raw exception representation."""
    try:
        outcome = getattr(retry_state, "outcome", None)
        exc = outcome.exception() if outcome is not None else None
    except Exception:  # pragma: no cover - defensive logging path
        exc = None
    error_type, status = _external_error_metadata(exc)
    logger.warning(
        "Tavily request retrying attempt=%s error_type=%s status=%s",
        getattr(retry_state, "attempt_number", "?"),
        error_type,
        status,
    )


def _tavily_request_retryable(exc: BaseException) -> bool:
    """Predicate to determine if a Tavily error should be retried.

    Retries only transient failures (network timeouts, connection errors, and
    HTTP 429/5xx); application-level errors (invalid key, quota exhaustion) are
    not retried.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        # tavily-python exposes the HTTP status directly on TavilyError.
        status = getattr(exc, "status_code", None)
    if status is not None and not isinstance(status, bool):
        if isinstance(status, int):
            return status in (500, 502, 503, 504)
        try:
            parsed_status = int(status)
        except (TypeError, ValueError, OverflowError):
            parsed_status = None
        return parsed_status in (500, 502, 503, 504)
    if _is_tavily_sdk_exception(exc, _TAVILY_SDK_FATAL_NAMES):
        return False
    if _is_tavily_sdk_exception(exc, _TAVILY_SDK_TIMEOUT_NAMES):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError)):
        return True
    msg = str(exc).lower()
    return "timeout" in msg or "timed out" in msg or "connection" in msg


def _fit_tavily_attempt_timeout(base_timeout: float) -> float:
    """Clamp one attempt's HTTP timeout to the remaining shared deadline budget.

    Earlier code pre-divided the total budget per retry (remaining / 4), which
    gave a healthy Tavily API an aggressively short ~4.5s client-side timeout
    and produced spurious TimeoutError retries. Each attempt now gets the full
    per-request budget whenever it still fits, shrinking only when the shared
    deadline is closer than the requested timeout.
    """
    deadline = _TAVILY_SHARED_DEADLINE.get()
    if deadline is None:
        return base_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 1.0
    return max(1.0, min(base_timeout, remaining))


@retry(
    retry=retry_if_exception(_tavily_request_retryable),
    stop=stop_any(
        stop_after_attempt(3),
        _STOP_BEFORE_SHARED_TAVILY_DEADLINE,
    ),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
    before_sleep=_log_tavily_retry,
)
def _tavily_client_search_retrying(client: Any, kwargs: dict[str, Any], base_timeout: float) -> Any:
    """Tavily client.search with bounded retry for transient failures."""
    return client.search(**{**kwargs, "timeout": _fit_tavily_attempt_timeout(base_timeout)})


def _tavily_client_search(client: Any, kwargs: dict[str, Any]) -> Any:
    """Dispatch Tavily client.search with retry disabled during HALF_OPEN probes."""
    base_timeout = float(kwargs.get("timeout") or _TAVILY_REQUEST_TIMEOUT_SEC)
    if _TAVILY_SINGLE_ATTEMPT.get():
        return client.search(**{**kwargs, "timeout": _fit_tavily_attempt_timeout(base_timeout)})
    return _tavily_client_search_retrying(client, kwargs, base_timeout)


def _get_tavily_client(api_key: str):
    """Lazy-create a TavilyClient. Raises ImportError if tavily is not installed."""
    from tavily import TavilyClient

    return TavilyClient(api_key=api_key)


def tavily_search(
    query,
    api_key,
    max_results=8,
    timelimit="d",
    topic="news",
    errors_out=None,
    timeout: float | None = None,
):
    """Performs a web search via Tavily API."""
    normalized_query = " ".join(str(query or "").split())
    if not normalized_query:
        return []
    if not api_key:
        raise ValueError("Tavily API key is required")
    eff_max_results = normalize_search_limit(max_results, default=8, max_value=20)
    if eff_max_results is None:
        return []
    circuit_probe_claimed = False
    use_atomic_circuit = (
        _is_tavily_circuit_open is _DEFAULT_IS_TAVILY_CIRCUIT_OPEN
        and _is_tavily_circuit_half_open is _DEFAULT_IS_TAVILY_CIRCUIT_HALF_OPEN
        and _try_claim_tavily_probe is _DEFAULT_TRY_CLAIM_TAVILY_PROBE
    )
    if use_atomic_circuit:
        try:
            from app_state import app_state

            market = getattr(app_state, "market", None)
            if market is not None and hasattr(market, "enter_circuit_call"):
                allowed, circuit_probe_claimed, deny_reason = market.enter_circuit_call(
                    _TAVILY_CIRCUIT_NAME
                )
                if not allowed:
                    if deny_reason == "busy":
                        logger.info(
                            "Tavily circuit recovery probe already in progress; skipping search request"
                        )
                    else:
                        logger.info("Tavily circuit is open; skipping search request")
                    return []
        except Exception as exc:
            # Fail-open: a broken circuit helper must not disable search, but
            # leave a trace so a silent regression in the helper is visible.
            logger.debug("Tavily circuit helper unavailable: %s", type(exc).__name__)
    else:
        if _is_tavily_circuit_open():
            logger.info("Tavily circuit is open; skipping search request")
            return []

        if _is_tavily_circuit_half_open():
            if not _try_claim_tavily_probe():
                if _is_tavily_circuit_half_open():
                    logger.info(
                        "Tavily circuit recovery probe already in progress; skipping search request"
                    )
                    return []
                if _is_tavily_circuit_open():
                    logger.info(
                        "Tavily circuit opened while acquiring probe; skipping search request"
                    )
                    return []
            else:
                circuit_probe_claimed = True

    time_range_map = {
        "d": "day",
        "w": "week",
        "m": "month",
        "y": "year",
    }
    time_range = time_range_map.get(str(timelimit).lower())

    client: Any = None
    try:
        client = _get_tavily_client(api_key)
        req_timeout = _TAVILY_REQUEST_TIMEOUT_SEC if timeout is None else max(1.0, float(timeout))
        kwargs: dict[str, Any] = {
            "query": normalized_query,
            "search_depth": "advanced" if eff_max_results > 5 else "basic",
            "topic": topic,
            "max_results": eff_max_results,
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
            "timeout": req_timeout,
        }
        if time_range:
            kwargs["time_range"] = time_range

        single_attempt_token = _TAVILY_SINGLE_ATTEMPT.set(circuit_probe_claimed)
        try:
            response = _tavily_client_search(client, kwargs)
        finally:
            _TAVILY_SINGLE_ATTEMPT.reset(single_attempt_token)
        _report_tavily_circuit(True)
        circuit_probe_claimed = False
        results = response.get("results", []) if isinstance(response, dict) else []
        return results if isinstance(results, list) else []
    except ImportError as exc:
        logger.error("Tavily package not installed error_type=%s", type(exc).__name__)
        if isinstance(errors_out, list):
            errors_out.append(exc)
        return []
    except Exception as exc:
        error_type, status = _external_error_metadata(exc)
        if _is_tavily_circuit_failure(exc):
            _report_tavily_circuit(False)
            circuit_probe_claimed = False
        logger.warning(
            "Tavily search failed query_length=%s error_type=%s status=%s",
            len(normalized_query),
            error_type,
            status,
        )
        if isinstance(errors_out, list):
            errors_out.append(exc)
        return []
    finally:
        session = getattr(client, "session", None) if client is not None else None
        if session is not None and getattr(client, "_external_session", None) is False:
            close_response_quietly(session)
        if circuit_probe_claimed:
            _release_tavily_probe()


def _format_tavily_items(items):
    """Normalizes Tavily search result items into a common internal format."""
    rows: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for x in items:
        if not isinstance(x, dict):
            continue
        rows.append(
            {
                "title": x.get("title", ""),
                "summary": x.get("content") or x.get("body") or "",
                "url": x.get("url", ""),
                "source": x.get("source", "tavily"),
                "date": x.get("published_date") or x.get("date") or "",
            }
        )
    return rows


def _collect_tavily_items(
    queries,
    api_key,
    timelimit,
    max_results=6,
    limit=10,
    query_limit=3,
    topic="news",
    errors_out=None,
):
    """Collects search items from Tavily API across multiple queries."""
    if not api_key:
        return []
    eff_limit = normalize_search_limit(limit)
    eff_query_limit = normalize_search_limit(query_limit)
    if eff_limit is None or eff_query_limit is None:
        return []

    items: list[dict[str, Any]] = []
    query_list = list(queries)
    deadline = time.monotonic() + _TAVILY_TOTAL_DEADLINE_SEC
    local_errors = errors_out if isinstance(errors_out, list) else []
    deadline_token = _TAVILY_SHARED_DEADLINE.set(deadline)

    try:
        for q in query_list[:eff_query_limit]:
            if len(items) >= eff_limit * 2:
                break
            if time.monotonic() >= deadline or _is_tavily_circuit_open():
                break
            err_start = len(local_errors)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Give each attempt the full per-request budget; the retry helper
            # shrinks individual attempts to fit the shared deadline instead of
            # pre-shrinking every attempt to budget/4 (which timed out healthy
            # requests and triggered spurious retry warnings).
            per_attempt_timeout = max(
                1.0,
                min(_TAVILY_REQUEST_TIMEOUT_SEC, remaining),
            )
            try:
                results = tavily_search(
                    q,
                    api_key=api_key,
                    max_results=max_results,
                    timelimit=timelimit,
                    topic=topic,
                    errors_out=local_errors,
                    timeout=per_attempt_timeout,
                )
                items.extend(_format_tavily_items(results))
            except (ValueError, RuntimeError) as exc:
                error_type, status = _external_error_metadata(exc)
                logger.warning(
                    "Tavily search failed query_length=%s error_type=%s status=%s",
                    len(str(q)),
                    error_type,
                    status,
                )
                if _is_tavily_fatal_batch_error(exc):
                    break
                continue
            if any(_is_tavily_fatal_batch_error(e) for e in local_errors[err_start:]):
                logger.info("Aborting remaining Tavily queries after terminal auth/rate-limit error")
                break
    finally:
        _TAVILY_SHARED_DEADLINE.reset(deadline_token)

    return ts.dedupe_items(items)[:eff_limit]
