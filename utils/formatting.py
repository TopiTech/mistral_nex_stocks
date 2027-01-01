import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from utils.validators import normalize_analysis_result

# Basic UTC timestamp format without separators (e.g. 20260806T123000Z)
_UTC_COMPACT_FORMAT = "%Y%m%dT%H%M%SZ"


def _parse_datetime_to_utc(value):
    if value is None:
        return None

    text = str(value).strip()
    if not text:
        return None

    # Unix timestamp (epoch seconds). Guard on digit count: a bare numeric
    # date such as "20260701" (YYYYMMDD, 8 digits) is not a timestamp and must
    # not be silently misparsed as seconds-since-epoch (which would yield a
    # 1970s date). Real epoch values in this app's date range have >= 9 digits.
    if re.fullmatch(r"\d{9,16}(?:\.\d+)?", text):
        try:
            int_part = text.split(".", 1)[0]
            if len(int_part) >= 16:
                ts_val = float(text) / 1_000_000.0
            elif len(int_part) >= 13:
                ts_val = float(text) / 1_000.0
            else:
                ts_val = float(text)
            return datetime.fromtimestamp(ts_val, UTC)
        except (ValueError, OverflowError, OSError):
            pass

    # RFC 2822 / RFC 1123 and other common formats
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        pass

    # Basic UTC timestamp format without separators
    try:
        return datetime.strptime(text, _UTC_COMPACT_FORMAT).replace(tzinfo=UTC)
    except (ValueError, TypeError):
        pass

    # ISO 8601 variants. RFC 3339 permits a lowercase "z" UTC designator as
    # well as "Z"; without this the same instant parsed only in uppercase.
    try:
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def build_fallback_analysis_result(reason: str = "") -> dict[str, Any]:
    """Builds a neutral fallback result when AI analysis fails."""
    base = normalize_analysis_result({})
    if reason:
        base["analysis_summary"] = f"構造化出力に失敗したため保守的判定: {reason[:80]}"
    base["fallback_used"] = True
    return base
