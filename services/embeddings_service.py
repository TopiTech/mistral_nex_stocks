"""
embeddings_service.py - Mistral Embeddings API (mistral-embed) Integration.

Provides 1024-dimensional semantic embeddings for:
  - Financial news & market intelligence relevance scoring
  - Natural language investment theme to stock catalog semantic matching
  - Watchlist & portfolio semantic alignment analysis
"""

import hashlib
import logging
import math
import threading
from typing import Any

import httpx
from cachetools import LRUCache

logger = logging.getLogger(__name__)

# Thread-safe LRU Cache to avoid duplicate embedding API calls
_EMBEDDINGS_CACHE: LRUCache[str, list[float]] = LRUCache(maxsize=1024)
_EMBEDDINGS_CACHE_LOCK = threading.Lock()


def _compute_text_hash(text: str, namespace: str = "mistral:mistral-embed") -> str:
    digest = hashlib.sha256(text.strip().encode("utf-8", errors="ignore")).hexdigest()
    return f"{namespace}:{digest}"


def _get_client(api_key: str):
    """Retrieve Mistral client instance from centralized app_state pool."""
    if not api_key or not isinstance(api_key, str) or not api_key.strip():
        return None
    from app_state import app_state

    return app_state.ai.get_or_create_mistral_client(api_key.strip())


def get_mistral_embeddings_batch(
    texts: list[str],
    api_key: str,
    batch_size: int = 32,
) -> list[list[float] | None]:
    """Compute or retrieve cached 1024-dim embedding vectors in batches.

    Leverages Mistral Embeddings API batching (inputs=[...]) for uncached
    texts while retrieving already cached vectors with thread-safety and
    rate-limit slot protection.
    """
    from credential_manager import (
        get_openai_api_key,
        get_openai_base_url,
        get_openai_embeddings_model,
        is_openai_provider,
        is_preview_api_key,
    )
    from schemas.config import normalize_openai_base_url_for_compare

    if not isinstance(texts, (list, tuple)):
        return []
    if not texts:
        return []
    if is_preview_api_key(api_key):
        return [None] * len(texts)
    openai_active = is_openai_provider()
    if not openai_active and (not api_key or not isinstance(api_key, str) or not api_key.strip()):
        return [None] * len(texts)

    try:
        parsed_batch_size = int(batch_size)
    except (TypeError, ValueError, OverflowError):
        parsed_batch_size = 32
    # P-15: bound the single-request batch; an unbounded value would send one
    # giant embeddings request. 128 matches the provider batching guidance.
    effective_batch_size = max(1, min(parsed_batch_size, 128))

    if openai_active:
        norm_base = normalize_openai_base_url_for_compare(get_openai_base_url() or "")
        base_tag = hashlib.sha256(norm_base.encode("utf-8", errors="ignore")).hexdigest()[:12]
        emb_namespace = f"openai:{base_tag}:{get_openai_embeddings_model()}"
    else:
        emb_namespace = "mistral:mistral-embed"

    results: list[list[float] | None] = [None] * len(texts)
    uncached_indices: list[int] = []
    uncached_texts: list[str] = []
    uncached_hashes: list[str] = []

    # Step 1: Check cache for each text
    with _EMBEDDINGS_CACHE_LOCK:
        for idx, raw_text in enumerate(texts):
            if not raw_text or not isinstance(raw_text, str) or not raw_text.strip():
                results[idx] = None
                continue
            clean = raw_text.strip()[:4000]
            chash = _compute_text_hash(clean, namespace=emb_namespace)
            if chash in _EMBEDDINGS_CACHE:
                results[idx] = list(_EMBEDDINGS_CACHE[chash])
            else:
                uncached_indices.append(idx)
                uncached_texts.append(clean)
                uncached_hashes.append(chash)

    if not uncached_texts:
        return results

    from app_state import app_state
    from constants import MISTRAL_MIN_INTERVAL_SEC
    from services.ai_service import (
        _acquire_mistral_call_slot_with_reservation,
        _extract_error_payload,
        _extract_error_response,
        _extract_mistral_usage_dict,
        _extract_mistral_wait_seconds,
        _is_mistral_capacity_error,
        _release_mistral_call_slot,
        _wait_for_rate_limit_slot,
    )

    if openai_active:
        from services.openai_service import get_openai_embeddings_batch

        eff_key = (
            api_key
            if (
                isinstance(api_key, str)
                and api_key.strip()
                and not is_preview_api_key(api_key)
                and not api_key.startswith("mns-preview")
            )
            else (get_openai_api_key() or "")
        )
        openai_embs = get_openai_embeddings_batch(
            uncached_texts, api_key=eff_key, batch_size=effective_batch_size
        )
        with _EMBEDDINGS_CACHE_LOCK:
            for data_idx, emb in enumerate(openai_embs):
                if emb and isinstance(emb, list) and data_idx < len(uncached_indices):
                    target_orig_idx = uncached_indices[data_idx]
                    target_hash = uncached_hashes[data_idx]
                    emb_copy = list(emb)
                    results[target_orig_idx] = list(emb_copy)
                    _EMBEDDINGS_CACHE[target_hash] = emb_copy
        return results

    def _mistral_circuit_blocked() -> tuple[bool, str]:
        circuit_st = app_state.market.get_circuit_state("mistral")
        status_label = str(circuit_st.get("status") or "OPEN")
        blocked = app_state.market.is_circuit_open("mistral") or status_label in (
            "OPEN",
            "HALF_OPEN",
        )
        return blocked, status_label

    blocked_pre, status_pre = _mistral_circuit_blocked()
    if blocked_pre:
        logger.warning(
            "Mistral circuit is open or in recovery (status=%s); skipping batch embedding call.",
            status_pre,
        )
        return results

    # Step 2: Query Mistral API in chunks for uncached texts
    client = _get_client(api_key)
    if client is None:
        return results

    for i in range(0, len(uncached_texts), effective_batch_size):
        chunk_texts = uncached_texts[i : i + effective_batch_size]
        chunk_hashes = uncached_hashes[i : i + effective_batch_size]
        chunk_indices = uncached_indices[i : i + effective_batch_size]

        wait_before, reserved_ts = _acquire_mistral_call_slot_with_reservation(
            MISTRAL_MIN_INTERVAL_SEC
        )
        wait_status = _wait_for_rate_limit_slot(wait_before)
        if wait_status != "ready":
            # Abort without issuing a request: roll the unused pacing
            # reservation back so recovery traffic is not delayed (SVC-02).
            # The reservation token makes the rollback conditional: a newer
            # chat/stream reservation made by another thread must survive.
            _release_mistral_call_slot(reserved_ts)
            if wait_status == "rate_limited":
                logger.warning(
                    "Mistral rate-limit cooldown exceeds the wait cap; "
                    "returning partial embeddings for the remaining chunks"
                )
            break

        try:
            with app_state.ai.mistral_call_semaphore:
                blocked_chunk, status_chunk = _mistral_circuit_blocked()
                if blocked_chunk:
                    _release_mistral_call_slot(reserved_ts)
                    logger.warning(
                        "Mistral circuit is open or in recovery (status=%s); "
                        "returning partial embeddings for the remaining chunks",
                        status_chunk,
                    )
                    break
                resp = client.embeddings.create(model="mistral-embed", inputs=chunk_texts)
            app_state.market.report_circuit_result("mistral", success=True)
            app_state.ai.reset_mistral_streak()

            if resp and getattr(resp, "data", None):
                with _EMBEDDINGS_CACHE_LOCK:
                    for data_idx, data_item in enumerate(resp.data):
                        if isinstance(data_item, dict):
                            raw_index = data_item.get("index")
                            emb = data_item.get("embedding")
                        else:
                            raw_index = getattr(data_item, "index", None)
                            emb = getattr(data_item, "embedding", None)
                        # The response carries ``index`` precisely because the
                        # provider may return items in a different order than
                        # the inputs. Mapping positionally would cache an
                        # embedding under the wrong text hash and poison every
                        # later lookup. Fall back to the list position only for
                        # a missing/invalid index.
                        if (
                            isinstance(raw_index, bool)
                            or not isinstance(raw_index, int)
                            or raw_index < 0
                            or raw_index >= len(chunk_indices)
                        ):
                            resolved_idx = data_idx
                        else:
                            resolved_idx = raw_index
                        if resolved_idx >= len(chunk_indices):
                            continue
                        if emb and isinstance(emb, list):
                            target_orig_idx = chunk_indices[resolved_idx]
                            target_hash = chunk_hashes[resolved_idx]
                            emb_copy = list(emb)
                            results[target_orig_idx] = list(emb_copy)
                            _EMBEDDINGS_CACHE[target_hash] = emb_copy

            usage = _extract_mistral_usage_dict(getattr(resp, "usage", None))
            if usage:
                app_state.ai.record_mistral_usage(usage, model="mistral-embed")
        except Exception as exc:
            raw_status_code = getattr(exc, "status_code", 0)
            try:
                status_code = int(raw_status_code) if not isinstance(raw_status_code, bool) else 0
            except (TypeError, ValueError, OverflowError):
                status_code = 0
            response_obj = _extract_error_response(exc)
            if status_code <= 0:
                raw_response_status = getattr(response_obj, "status_code", 0)
                try:
                    status_code = (
                        int(raw_response_status) if not isinstance(raw_response_status, bool) else 0
                    )
                except (TypeError, ValueError, OverflowError):
                    status_code = 0
            logger.warning(
                "Mistral batch embeddings API call failed items=%d error_type=%s status=%s",
                len(chunk_texts),
                type(exc).__name__,
                status_code,
            )
            retry_after_sec = _extract_mistral_wait_seconds(response_obj)
            err_payload = _extract_error_payload(exc)

            if status_code == 429 or _is_mistral_capacity_error(err_payload):
                app_state.ai.mark_mistral_429(retry_after_sec)
                break
            elif 400 <= status_code < 500:
                # M8 (2026-11-07 review): a permanent client error (401/403
                # auth, unknown model, bad request) cannot succeed on the
                # next chunk; check BEFORE keyword matching so 4xx messages
                # containing "timeout"/"connection" never trip the breaker.
                logger.warning(
                    "Mistral batch embeddings aborted after client error (status=%s); "
                    "remaining chunks fall back to None",
                    status_code,
                )
                break
            elif (
                status_code >= 500
                or isinstance(exc, (TimeoutError, ConnectionError, OSError, httpx.TransportError))
                or "timeout" in str(exc).lower()
                or "timed out" in str(exc).lower()
                or "connection" in str(exc).lower()
            ):
                app_state.market.report_circuit_result(
                    "mistral", success=False, threshold=3, open_sec=60
                )
                if app_state.market.is_circuit_open("mistral"):
                    break

    return results


def get_mistral_embedding(text: str, api_key: str) -> list[float] | None:
    """Compute or retrieve cached 1024-dim embedding vector using Mistral Embed API."""
    res = get_mistral_embeddings_batch([text], api_key)
    return res[0] if res else None


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two float vectors (-1.0 to 1.0)."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0

    dot_product = 0.0
    sum_sq_a = 0.0
    sum_sq_b = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        if (
            isinstance(a, bool)
            or isinstance(b, bool)
            or not (isinstance(a, (int, float)) and isinstance(b, (int, float)))
        ):
            return 0.0
        try:
            fa = float(a)
            fb = float(b)
        except (TypeError, ValueError, OverflowError):
            # Huge ints (e.g. 10**400) are unrepresentable as floats.
            return 0.0
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0
        dot_product += fa * fb
        sum_sq_a += fa * fa
        sum_sq_b += fb * fb

    norm_a = math.sqrt(sum_sq_a)
    norm_b = math.sqrt(sum_sq_b)

    if norm_a <= 0.0 or norm_b <= 0.0 or not math.isfinite(dot_product):
        return 0.0

    cos_val = dot_product / (norm_a * norm_b)
    if not math.isfinite(cos_val):
        return 0.0

    return max(-1.0, min(1.0, cos_val))


def rank_news_by_semantic_relevance(
    news_items: list[dict[str, Any]],
    query_or_symbols: str | list[str],
    api_key: str,
) -> list[dict[str, Any]]:
    """Rank market news articles by semantic relevance to a query or portfolio themes.

    Uses Delta-Batch Embeddings to calculate all article vectors in a single API call.
    """
    from credential_manager import is_openai_provider, is_preview_api_key

    if not news_items or not isinstance(news_items, list):
        return []
    if is_preview_api_key(api_key):
        return news_items
    if not is_openai_provider() and (not api_key or not isinstance(api_key, str) or not api_key.strip()):
        return news_items

    if isinstance(query_or_symbols, (list, tuple)):
        query_text = " ".join(
            item.strip() for item in query_or_symbols if isinstance(item, str) and item.strip()
        ).strip()
    elif isinstance(query_or_symbols, str):
        query_text = query_or_symbols.strip()
    else:
        query_text = ""

    if not query_text:
        return news_items

    # 1. Compute query vector
    query_vec = get_mistral_embedding(query_text, api_key)
    if not query_vec:
        return news_items

    # 2. Extract article texts
    valid_items: list[dict[str, Any]] = []
    article_texts: list[str] = []
    for item in news_items:
        if not isinstance(item, dict):
            continue
        title = item.get("title", "")
        snippet = item.get("snippet") or item.get("summary") or item.get("body", "")
        article_text = f"{title}\n{snippet}".strip()
        valid_items.append(item)
        article_texts.append(article_text)

    if not valid_items:
        return []

    # 3. Batch compute embeddings for all articles in one round-trip. The
    # batch helper is the single dependency here; callers/tests that need to
    # substitute it patch this module attribute directly.
    article_vecs = get_mistral_embeddings_batch(article_texts, api_key)

    # 4. Score and sort
    scored_items = []
    for item, article_vec in zip(valid_items, article_vecs, strict=True):
        score = cosine_similarity(query_vec, article_vec) if article_vec else 0.0
        item_copy = dict(item)
        item_copy["semantic_score"] = round(score, 4)
        scored_items.append(item_copy)

    scored_items.sort(key=lambda x: x.get("semantic_score", 0.0), reverse=True)
    return scored_items
