"""Build a fingerprint lookup and validate the bounded response."""
import json
from urllib.parse import urlencode
from urllib.request import Request


def request_for(fingerprint, api_key):
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("An AcoustID application key is required.")
    data = urlencode({
        "client": api_key,
        "duration": round(fingerprint["duration"]),
        "fingerprint": fingerprint["fingerprint"],
        "meta": "recordings",
        "format": "json"
    }).encode("utf-8")
    return Request(
        "https://api.acoustid.org/v2/lookup",
        data=data,
        headers={"User-Agent": "MIXIE/0.1"}
    )


def results(request, open_url, timeout, limit):
    with open_url(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("AcoustID response exceeds 2 MB.")
    results = json.loads(data)
    if not isinstance(results, dict) or results.get("status") != "ok":
        raise ValueError("AcoustID lookup failed or returned malformed data.")
    matches = results.get("results", [])
    if not isinstance(matches, list):
        raise ValueError("AcoustID results must be a list.")
    return matches
