"""Classify catalog requests and decide which failures are safe to retry."""
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import math
import time
from urllib.error import HTTPError, URLError
from xml.parsers.expat import ExpatError

import musicbrainzngs


def category(provider, options):
    name = getattr(provider, "__name__", "")
    fixed = {"get_recording_by_id": "recording_hydration", "browse_releases": "membership_browse",
             "search_recordings": "recording_search", "search_releases": "release_search"}
    if name in fixed:
        return fixed[name]
    if name == "get_release_by_id":
        includes = options.get("includes", [])
        if "recordings" in includes:
            return "release_tracklist"
        return "release_metadata" if "artists" in includes else "release_type"
    return "other"


def exception_chain(error):
    pending, seen, result = [error], set(), []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        result.append(current)
        for name in ("cause", "__cause__", "reason"):
            nested = getattr(current, name, None)
            if isinstance(nested, BaseException):
                pending.append(nested)
    return result


def retry_after(error):
    for current in exception_chain(error):
        headers = getattr(current, "headers", None)
        value = headers.get("Retry-After") if isinstance(current, HTTPError) and headers is not None else None
        if not isinstance(value, str):
            continue
        try:
            delay = float(value)
        except (ValueError, OverflowError):
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = date.timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            return delay
    return None


def failure(error):
    chain = exception_chain(error)
    status = next((current.code for current in chain if isinstance(current, HTTPError)
                   and type(current.code) is int), None)
    if status is None:
        status = next((current.http_status for current in chain
                       if type(getattr(current, "http_status", None)) is int), None)
    if isinstance(error, (ValueError, TypeError, KeyError, ExpatError)):
        kind, retryable = "malformed_data", False
    elif status is not None:
        kind = f"http_{status}" if status in (408, 429, 503) else "http_5xx" if 500 <= status <= 599 else "http_error"
        retryable = status in (408, 429) or 500 <= status <= 599
    elif any(isinstance(current, TimeoutError) for current in chain):
        kind, retryable = "timeout", True
    elif any(isinstance(current, (URLError, ConnectionError, HTTPException, musicbrainzngs.NetworkError))
             for current in chain):
        kind, retryable = "transport", True
    elif any(isinstance(current, (ValueError, TypeError, KeyError, ExpatError)) for current in chain):
        kind, retryable = "malformed_data", False
    else:
        kind, retryable = "provider_error", False
    return {"failure_kind": kind, "http_status": status, "retryable": retryable}
