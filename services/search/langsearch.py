import itertools
import json
import logging
import math
import os
import time
from contextvars import ContextVar
from typing import Any

import requests
from curl_cffi import requests as curl_requests
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import exceptions as curl_exceptions
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_any,
    stop_before_delay,
    wait_exponential,
)
from tenacity.stop import stop_base

import trend_sources as ts
from app_state import app_state
from constants import (
    LANGSEARCH_RERANK_ENABLED,
    LANGSEARCH_TIMEOUT,
    LANGSEARCH_TOTAL_TIMEOUT_SEC,
)
from utils.http_utils import close_response_quietly, parse_retry_after
from utils.http_utils import extract_external_error_metadata as _external_error_metadata
from utils.normalization import is_bool_like, normalize_search_limit

logger = logging.getLogger(__name__)
_REAL_TIME_SLEEP = time.sleep

LANGSEARCH_BASE_URL = os.environ.get("LANGSEARCH_BASE_URL", "https://api.langsearch.com").rstrip(
    "/"
)
LANGSEARCH_WEB_SEARCH_ENDPOINT = f"{LANGSEARCH_BASE_URL}/v1/web-search"

_LANGSEARCH_SHARED_DEADLINE: ContextVar[float | None] = ContextVar(
    "langsearch_shared_deadline", default=None
)


def _log_langsearch_retry(retry_state: Any) -> None:
    """Log retry metadata without Tenacity's raw exception representation."""
    try:
        outcome = getattr(retry_state, "outcome", None)
        exc = outcome.exception() if outcome is not None else None
    except Exception:  # pragma: no cover - defensive logging path
        exc = None
    error_type, status = _external_error_metadata(exc)
    logger.warning(
        "LangSearch request retrying attempt=%s error_type=%s status=%s",
        getattr(retry_state, "attempt_number", "?"),
        error_type,
        status,
    )


_LANGSEARCH_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_ORIG_CURL_POST = curl_requests.post


class _LangSearchDeadlineExceeded(RuntimeError):
    """Raised when the local LangSearch deadline expires before an HTTP attempt."""


def _to_requests_response(response: object, status_code: object) -> requests.Response | None:
    """Adapt curl_cffi/mock responses into ``requests.Response`` for ``HTTPError``."""
    if isinstance(response, requests.Response):
        return response
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        resp = requests.Response()
        resp.status_code = status_code
        headers = getattr(response, "headers", None)
        items_fn = getattr(headers, "items", None)
        if callable(items_fn):
            try:
                for key, val in items_fn():
                    if key is not None and val is not None:
                        resp.headers[str(key)] = str(val)
            except (AttributeError, TypeError, ValueError) as exc:
                logger.debug("Skipping non-iterable response headers: %s", type(exc).__name__)
        return resp
    return None


def _check_langsearch_response_size(response: Any) -> None:
    """Enforce bounded response size on real HTTP responses while keeping mocks compatible."""
    headers = getattr(response, "headers", None)
    cl_raw = headers.get("Content-Length") if headers is not None and hasattr(headers, "get") else None
    if isinstance(cl_raw, (int, str)) and not isinstance(cl_raw, bool):
        try:
            if int(str(cl_raw).strip()) > _LANGSEARCH_MAX_RESPONSE_BYTES:
                raise requests.RequestException("LangSearch response exceeds size limit")
        except ValueError:
            pass
    raw_content = getattr(response, "content", None)
    if (
        isinstance(raw_content, (bytes, bytearray))
        and len(raw_content) > _LANGSEARCH_MAX_RESPONSE_BYTES
    ):
        raise requests.RequestException("LangSearch response exceeds size limit")


def _request_json_post(url, payload, headers, timeout=LANGSEARCH_TIMEOUT):
    """Perform a bounded JSON POST and validate the LangSearch response.

    ``requests`` treats its read timeout as a maximum *idle* interval. An
    upstream that continuously trickles bytes can therefore occupy the worker
    indefinitely even when the logical operation has a deadline. ``curl_cffi``
    maps the same ``(connect, read)`` tuple to libcurl's CONNECTTIMEOUT plus a
    total TIMEOUT equal to their sum, so the deadline passed by
    ``_langsearch_timeout_within`` also bounds an in-progress transfer.

    Translate transport exceptions back to ``requests`` exceptions to preserve
    this module's public retry/fallback contract.
    """
    use_bounded_callback = curl_requests.post is _ORIG_CURL_POST
    body_chunks: list[bytes] = []
    body_total = 0
    body_exceeded = False

    def _collect_bounded_chunk(chunk: bytes) -> int:
        nonlocal body_total, body_exceeded
        size = len(chunk)
        body_total += size
        if body_total > _LANGSEARCH_MAX_RESPONSE_BYTES:
            body_exceeded = True
            return CURL_WRITEFUNC_ERROR  # Abort libcurl write immediately upon exceeding cap.
        body_chunks.append(bytes(chunk))
        return size

    try:
        if use_bounded_callback:
            with curl_requests.Session(trust_env=False) as ls_session:
                response: Any = ls_session.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=False,
                    content_callback=_collect_bounded_chunk,
                )
        else:
            response = curl_requests.post(
                url,
                json=payload,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
    except curl_exceptions.Timeout as exc:
        raise requests.Timeout(str(exc)) from exc
    except curl_exceptions.ConnectionError as exc:
        raise requests.ConnectionError(str(exc)) from exc
    except curl_exceptions.RequestException as exc:
        if body_exceeded:
            raise requests.RequestException("LangSearch response exceeds size limit") from exc
        raise requests.RequestException(str(exc)) from exc

    if body_exceeded:
        close_response_quietly(response)
        raise requests.RequestException("LangSearch response exceeds size limit")

    parsed: Any = {}
    try:
        status_code = getattr(response, "status_code", 0)
        if (
            isinstance(status_code, int)
            and not isinstance(status_code, bool)
            and 300 <= status_code < 400
        ):
            raise requests.HTTPError(
                f"LangSearch redirects are not permitted (HTTP {status_code})",
                response=_to_requests_response(response, status_code),
            )
        _check_langsearch_response_size(response)
        if use_bounded_callback:
            raw_body = b"".join(body_chunks)
            if raw_body:
                try:
                    parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
                except (ValueError, TypeError):
                    pass
        else:
            try:
                parsed = response.json()
            except (ValueError, TypeError):
                pass

        if not response.ok:
            error_msg = "Unknown LangSearch error"
            if isinstance(parsed, dict):
                error_msg = str(parsed.get("msg") or parsed.get("message") or f"HTTP {status_code}")
                code = parsed.get("code")
                if code is not None:
                    error_msg = f"LangSearch code={code} msg={error_msg}"

            raise requests.HTTPError(
                error_msg,
                response=_to_requests_response(response, status_code),
            )

        if isinstance(parsed, dict):
            code = parsed.get("code")
            if code is not None:
                try:
                    code_int = int(code)
                except (ValueError, TypeError, OverflowError):
                    # json.loads("1e400") yields inf; it is an application-
                    # level malformed code, not a transport failure.
                    code_int = None
                if code_int is not None and code_int != 200:
                    msg = str(parsed.get("msg") or "LangSearch application-level error")
                    effective_status = code_int if 400 <= code_int <= 599 else status_code
                    raise requests.HTTPError(
                        f"LangSearch code={code_int} msg={msg}",
                        response=_to_requests_response(response, effective_status),
                    )
        return parsed
    finally:
        close_response_quietly(response)


def _langsearch_request_retryable(exc: BaseException) -> bool:
    """Predicate to determine if a LangSearch error should be retried."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        msg = str(exc).lower()
        if any(
            x in msg
            for x in [
                "insufficient balance",
                "quota exceeded",
                "balance not enough",
                "langsearch code=401",
                "langsearch code=403",
            ]
        ):
            return False

        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        return status in (429, 503)
    return False


# Upper bound for the LangSearch rate-limit slot wait. After a 429 the
# cooldown (default 90s) tells us to back off, but tenacity re-runs
# ``_langsearch_post_json`` (and therefore this function) on every retry attempt,
# so an unbounded sleep would let ONE search call block its request/worker
# thread for minutes (4 attempts × ~90s). Calls arriving inside an active
# cooldown instead fail fast with a non-retryable error; callers already treat
# LangSearch errors as degradable (empty results / next provider).
_LANGSEARCH_SLOT_MAX_WAIT_SEC = 15.0


def _langsearch_acquire_slot(deadline: float | None = None):
    """Acquires a rate-limit slot for LangSearch calls.

    The wait is bounded by ``_LANGSEARCH_SLOT_MAX_WAIT_SEC``. When the next
    allowed time is farther out than the bound (an active 429 cooldown), raise
    a non-retryable ``RuntimeError`` instead of sleeping for minutes inside a
    tenacity retry loop.
    """
    if app_state.execution.shutdown_event.is_set():
        raise _LangSearchDeadlineExceeded("Shutdown requested before LangSearch rate-limit wait")
    with app_state.ai.langsearch_rate_lock:
        now = time.time()
        wait_seconds = max(0.0, app_state.ai.langsearch_next_allowed_ts - now)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _LangSearchDeadlineExceeded("LangSearch operation deadline exceeded")
            if wait_seconds > remaining:
                raise _LangSearchDeadlineExceeded(
                    "LangSearch operation deadline would expire during cooldown"
                )
        if wait_seconds > _LANGSEARCH_SLOT_MAX_WAIT_SEC:
            raise RuntimeError(f"LangSearch rate-limit cooldown active ({wait_seconds:.0f}s)")
        app_state.ai.langsearch_next_allowed_ts = (
            max(app_state.ai.langsearch_next_allowed_ts, now)
            + app_state.ai.langsearch_min_interval_sec
        )
    if wait_seconds > 0:
        if time.sleep is not _REAL_TIME_SLEEP:
            time.sleep(wait_seconds)
            interrupted = app_state.execution.shutdown_event.is_set()
        else:
            interrupted = app_state.execution.shutdown_event.wait(wait_seconds)
        if interrupted:
            raise _LangSearchDeadlineExceeded(
                "Shutdown requested during LangSearch rate-limit wait"
            )


def _langsearch_mark_retry_after_429(retry_after_sec=None):
    """Flags that LangSearch has rate-limited our requests."""
    cooldown = (
        retry_after_sec if retry_after_sec is not None else app_state.ai.langsearch_429_cooldown_sec
    )
    with app_state.ai.langsearch_rate_lock:
        app_state.ai.langsearch_next_allowed_ts = max(
            app_state.ai.langsearch_next_allowed_ts,
            time.time() + max(0.0, cooldown),
        )


def _langsearch_timeout_within(deadline: float) -> tuple[float, float]:
    """Return a requests timeout tuple that fits within the operation deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _LangSearchDeadlineExceeded("LangSearch operation deadline exceeded")

    # requests applies connect and read values independently. Partition the
    # remaining budget so even a worst-case connect followed by a worst-case
    # read cannot exceed the logical operation deadline by design.
    connect_timeout = min(LANGSEARCH_TIMEOUT[0], remaining / 3.0)
    read_timeout = min(LANGSEARCH_TIMEOUT[1], remaining - connect_timeout)
    if connect_timeout <= 0 or read_timeout <= 0:
        raise _LangSearchDeadlineExceeded("LangSearch operation deadline exhausted")
    return connect_timeout, read_timeout


class _StopBeforeSharedLangSearchDeadline(stop_base):
    """Stop before retry sleep would cross the current collection deadline."""

    def __call__(self, retry_state: Any) -> bool:
        deadline = _LANGSEARCH_SHARED_DEADLINE.get()
        if deadline is None:
            return False
        upcoming_sleep = float(getattr(retry_state, "upcoming_sleep", 0.0) or 0.0)
        return time.monotonic() + upcoming_sleep >= deadline


_STOP_BEFORE_SHARED_LANGSEARCH_DEADLINE = _StopBeforeSharedLangSearchDeadline()


class _LangSearchCircuitOpenError(requests.HTTPError):
    """Sentinel HTTPError when the LangSearch circuit opens mid-retry."""


def _langsearch_post_json_single(endpoint, payload, headers, deadline: float):
    """Single LangSearch attempt within a bounded operation deadline (no retry)."""
    if app_state.market.is_circuit_open("langsearch"):
        logger.warning("LangSearch circuit is OPEN. Skipping API call.")
        raise _LangSearchCircuitOpenError("LangSearch circuit is OPEN", response=None)

    try:
        _langsearch_acquire_slot(deadline)
        result = _request_json_post(
            endpoint,
            payload,
            headers,
            timeout=_langsearch_timeout_within(deadline),
        )
        app_state.market.report_circuit_result("langsearch", success=True)
        return result
    except requests.HTTPError as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)

        if status_code == 429:
            error_type, _status = _external_error_metadata(exc)
            logger.warning("LangSearch rate limited error_type=%s status=429", error_type)

            # Parse and clamp the Retry-After header with the shared helper so a
            # malformed value ("inf"/"NaN") or an absurdly large value cannot
            # set ``langsearch_next_allowed_ts`` to (near-)infinity and disable
            # LangSearch for the rest of the process lifetime. Invalid/non-finite
            # values resolve to None, which falls back to the default cooldown.
            # Pass the exception so the helper reads its ``.response`` (the
            # header source); the helper accepts either shape.
            retry_after = parse_retry_after(exc)
            _langsearch_mark_retry_after_429(retry_after)

        raise


@retry(
    retry=retry_if_exception(_langsearch_request_retryable),
    # Bound one logical HTTP operation, not just each requests timeout. This
    # keeps transient LangSearch failures from occupying an executor worker for
    # the full sum of four request timeouts plus exponential backoff.
    stop=stop_any(
        stop_after_attempt(4),
        stop_before_delay(LANGSEARCH_TOTAL_TIMEOUT_SEC),
        _STOP_BEFORE_SHARED_LANGSEARCH_DEADLINE,
    ),
    wait=wait_exponential(multiplier=1, min=1, max=16),
    reraise=True,
    before_sleep=_log_langsearch_retry,
)
def _langsearch_post_json_attempt(endpoint, payload, headers, deadline: float):
    """One retryable LangSearch attempt within a bounded operation deadline."""
    return _langsearch_post_json_single(endpoint, payload, headers, deadline)


def _langsearch_post_json(endpoint, payload, headers):
    """Run a bounded LangSearch operation with retry and circuit protection."""
    allowed, circuit_probe_claimed, deny_reason = app_state.market.enter_circuit_call(
        "langsearch"
    )
    if not allowed:
        if deny_reason == "busy":
            # A HALF_OPEN circuit already has a live recovery probe. Do not
            # send concurrent probes; callers degrade to their next provider.
            raise RuntimeError("LangSearch circuit recovery probe already in progress")
        logger.warning("LangSearch circuit is OPEN. Skipping API call.")
        raise requests.HTTPError("LangSearch circuit is OPEN", response=None)

    deadline = _LANGSEARCH_SHARED_DEADLINE.get()
    deadline_token = None
    if deadline is None:
        deadline = time.monotonic() + LANGSEARCH_TOTAL_TIMEOUT_SEC
        deadline_token = _LANGSEARCH_SHARED_DEADLINE.set(deadline)
    try:
        if deadline <= time.monotonic():
            raise _LangSearchDeadlineExceeded("LangSearch operation deadline exceeded")
        try:
            if circuit_probe_claimed:
                # HALF_OPEN recovery probe: run a single attempt without retry amplification.
                result = _langsearch_post_json_single(endpoint, payload, headers, deadline)
            else:
                result = _langsearch_post_json_attempt(endpoint, payload, headers, deadline)
            circuit_probe_claimed = False
            return result
        except (_LangSearchCircuitOpenError, _LangSearchDeadlineExceeded):
            raise
        except requests.HTTPError as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code is None or status_code >= 500:
                app_state.market.report_circuit_result(
                    "langsearch", success=False, threshold=3, open_sec=60
                )
                circuit_probe_claimed = False
            raise
        except requests.RequestException:
            app_state.market.report_circuit_result(
                "langsearch", success=False, threshold=3, open_sec=60
            )
            circuit_probe_claimed = False
            raise
    finally:
        if deadline_token is not None:
            _LANGSEARCH_SHARED_DEADLINE.reset(deadline_token)
        if circuit_probe_claimed:
            # Success/failure reporting normally clears this flag. Release it
            # defensively for 429 and other non-circuit errors so a probe can
            # never leave the service permanently stuck in HALF_OPEN.
            app_state.market.release_circuit_probe("langsearch")


def _summarize_http_error(exc: Exception) -> str:
    """Return safe error metadata without a provider-controlled response body."""
    error_type, status = _external_error_metadata(exc)
    return f"error_type={error_type} status={status}"


def _extract_langsearch_entries(payload):
    """Locates the list of search results within a LangSearch response."""
    if not isinstance(payload, dict):
        return []

    data = payload.get("data")
    if isinstance(data, dict):
        web_pages = data.get("webPages")
        if isinstance(web_pages, dict) and isinstance(web_pages.get("value"), list):
            return web_pages.get("value")

    candidates = []
    if isinstance(data, dict):
        candidates.extend(
            [
                data.get("results"),
                data.get("items"),
                (
                    data.get("webPages", {}).get("value")
                    if isinstance(data.get("webPages"), dict)
                    else None
                ),
            ]
        )
    candidates.extend(
        [
            payload.get("results"),
            payload.get("items"),
            (
                payload.get("webPages", {}).get("value")
                if isinstance(payload.get("webPages"), dict)
                else None
            ),
        ]
    )

    for candidate in candidates:
        if isinstance(candidate, list):
            return candidate
    return []


def _format_langsearch_items(items):
    """Normalizes LangSearch result items into a common internal format."""
    rows: list[dict[str, Any]] = []
    for x in items:
        if not isinstance(x, dict):
            continue
        rows.append(
            {
                "title": x.get("title") or x.get("name") or "",
                "summary": x.get("snippet")
                or x.get("summary")
                or x.get("description")
                or x.get("body")
                or "",
                "url": x.get("url") or x.get("link") or x.get("href") or "",
                "source": x.get("source")
                or x.get("siteName")
                or x.get("site")
                or x.get("displayUrl")
                or "langsearch",
                "date": x.get("datePublished")
                or x.get("published_at")
                or x.get("publishedAt")
                or x.get("date")
                or x.get("time")
                or "",
            }
        )
    return rows


def _map_langsearch_freshness(timelimit):
    """Maps internal freshness identifiers to LangSearch strings."""
    mapping = {
        "d": "oneDay",
        "w": "oneWeek",
        "m": "oneMonth",
        "y": "oneYear",
        "none": "noLimit",
        "": "noLimit",
        None: "noLimit",
    }
    return mapping.get(str(timelimit).lower(), "noLimit")


def langsearch_search(query, api_key, max_results=8, timelimit="d", errors_out=None):
    """Performs a web search via LangSearch API."""
    normalized_query = " ".join(str(query or "").split())[:500]
    if not normalized_query:
        return []
    if not api_key:
        raise ValueError("LangSearch API key is required")

    eff_max_results = normalize_search_limit(max_results, default=8, max_value=50)
    if eff_max_results is None:
        return []

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "query": normalized_query,
        "freshness": _map_langsearch_freshness(timelimit),
        "summary": True,
        "count": eff_max_results,
    }
    try:
        return _extract_langsearch_entries(
            _langsearch_post_json(LANGSEARCH_WEB_SEARCH_ENDPOINT, payload, headers)
        )
    except requests.HTTPError as exc:
        if isinstance(errors_out, list):
            errors_out.append(exc)
        raise
    except Exception as exc:
        if isinstance(errors_out, list):
            errors_out.append(exc)
        raise


def langsearch_rerank(query, documents, api_key):
    """LangSearch Semantic Rerank APIを使用してドキュメントを再評価し、関連性の高い順にソートする。

    注意: LangSearchのrerank API (/v1/rerank) はサービス提供元により廃止されました。
    将来のAPI復活時に迅速に対応できるよう実装は保持されていますが、
    アプリケーションのデフォルト動作(_collect_langsearch_items)ではLANGSEARCH_RERANK_ENABLED
    フラグ(デフォルトFalse)によって呼び出しがバイパスされます。
    """
    if not api_key or not documents or len(documents) < 2:
        return documents

    # クエリの検証と正規化。空のクエリの場合はリランクせずにそのまま返す
    normalized_query = " ".join(str(query or "").split())[:500]
    if not normalized_query:
        return documents

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    # ドキュメントテキストの抽出とサニタイズ。
    candidates = list(documents[:50])
    doc_texts = []
    for d in candidates:
        if isinstance(d, dict):
            text = (d.get("summary") or d.get("title") or "").strip()
        elif isinstance(d, str):
            text = d.strip()
        else:
            text = str(d).strip()
        if not text:
            text = "[no content]"
        doc_texts.append(text[:1000])

    payload = {
        "model": "langsearch-reranker-v1",
        "query": normalized_query,
        "documents": doc_texts,
    }

    try:
        parsed = _langsearch_post_json(f"{LANGSEARCH_BASE_URL}/v1/rerank", payload, headers)
        if not isinstance(parsed, dict):
            # The rerank endpoint can return a bare JSON array (or another
            # non-object) on some error paths. Treat it like an empty result
            # set instead of failing the caller with AttributeError.
            return documents
        raw_results = (
            parsed.get("results")
            or (
                parsed.get("data", {}).get("results")
                if isinstance(parsed.get("data"), dict)
                else parsed.get("data")
            )
            or []
        )
        results = raw_results if isinstance(raw_results, list) else []

        # スコアに基づいてドキュメントをマッピング
        scored_docs: list[dict[str, Any]] = []
        seen_indices: set[int] = set()
        for result in results:
            if not isinstance(result, dict):
                continue
            idx = result.get("index")
            if (
                isinstance(idx, int)
                and not is_bool_like(idx)
                and 0 <= idx < len(doc_texts)
                and idx not in seen_indices
            ):
                seen_indices.add(idx)
                raw_doc = candidates[idx]
                doc: dict[str, Any] = (
                    dict(raw_doc) if isinstance(raw_doc, dict) else {"text": str(raw_doc)}
                )
                score_raw = result.get("relevance_score")
                try:
                    score = (
                        float(score_raw)
                        if score_raw is not None and not is_bool_like(score_raw)
                        else 0.0
                    )
                    if not math.isfinite(score):
                        score = 0.0
                except (TypeError, ValueError, OverflowError):
                    score = 0.0
                doc["relevance_score"] = score
                scored_docs.append(doc)

        if not scored_docs:
            return documents

        # スコア降順でソート
        return sorted(scored_docs, key=lambda x: x.get("relevance_score", 0.0), reverse=True)
    # RuntimeError is the fail-fast signal from ``_langsearch_acquire_slot``
    # when a 429 cooldown is active (wait > _LANGSEARCH_SLOT_MAX_WAIT_SEC). It
    # is a degradable condition, not a hard failure: the search path already
    # treats it that way (``_collect_langsearch_items`` catches RuntimeError per
    # query), so the rerank step must degrade to the un-reranked documents
    # instead of letting the exception escape and fail the whole caller (e.g.
    # /api/analyze-v2 turning an active cooldown into a 500).
    except (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError) as exc:
        error_type, status = _external_error_metadata(exc)
        logger.warning("LangSearch rerank failed error_type=%s status=%s", error_type, status)
        return documents


def _collect_langsearch_items(
    queries, api_key, timelimit, max_results=6, limit=10, query_limit=3, errors_out=None
):
    """Sequentially searches multiple queries and collects unique results."""
    if not api_key:
        return []
    eff_limit = normalize_search_limit(limit)
    eff_query_limit = normalize_search_limit(query_limit)
    if eff_limit is None or eff_query_limit is None:
        return []

    items: list[dict[str, Any]] = []
    shared_deadline = time.monotonic() + LANGSEARCH_TOTAL_TIMEOUT_SEC
    deadline_token = _LANGSEARCH_SHARED_DEADLINE.set(shared_deadline)
    try:
        query_list = list(itertools.islice(queries, eff_query_limit))
        for q in query_list:
            if len(items) >= eff_limit * 2:
                break
            if time.monotonic() >= shared_deadline:
                break
            if app_state.market.is_circuit_open("langsearch"):
                break
            try:
                results = langsearch_search(
                    q,
                    api_key=api_key,
                    max_results=max_results,
                    timelimit=timelimit,
                    errors_out=errors_out,
                )
                items.extend(_format_langsearch_items(results))
            except (ValueError, RuntimeError, requests.RequestException) as exc:
                logger.warning(
                    "LangSearch search failed query_length=%s %s",
                    len(str(q)),
                    _summarize_http_error(exc),
                )
                if isinstance(
                    exc,
                    (_LangSearchDeadlineExceeded, _LangSearchCircuitOpenError, RuntimeError),
                ):
                    break
                if isinstance(exc, requests.HTTPError):
                    resp = getattr(exc, "response", None)
                    code = getattr(resp, "status_code", None)
                    if code in (401, 403, 429):
                        break
                continue

        unique_items = ts.dedupe_items(items)

        # NOTE: LangSearch Semantic Rerank API (/v1/rerank) was discontinued upstream.
        # Reranking is bypassed by default to prevent HTTP errors and latency.
        # If the API is revived upstream, set MNS_LANGSEARCH_RERANK_ENABLED=true or
        # enable LANGSEARCH_RERANK_ENABLED to reactivate reranking.
        if LANGSEARCH_RERANK_ENABLED and len(unique_items) > eff_limit and query_list:
            unique_items = langsearch_rerank(query_list[0], unique_items, api_key)

        return unique_items[:eff_limit]
    finally:
        _LANGSEARCH_SHARED_DEADLINE.reset(deadline_token)
