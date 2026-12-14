"""Cover Art Archive lookups shared by releases and release groups."""
import json
from urllib.error import HTTPError
from urllib.request import Request


def front_art(kind, identifier, open_url, limit):
    url = f"https://coverartarchive.org/{kind}/{identifier}"
    request = Request(url, headers={"User-Agent": "MIXIE/0.1", "Accept": "application/json"})
    try:
        with open_url(request, timeout=20) as response:
            payload = response.read(limit + 1)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    if len(payload) > limit:
        raise ValueError("Cover metadata response exceeds 2 MB.")
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("images", []), list):
        raise ValueError("Malformed cover metadata response.")
    for artwork in data.get("images", []):
        if not isinstance(artwork, dict):
            raise ValueError("Malformed cover image metadata.")
        if artwork.get("front") is not True or artwork.get("approved") is not True:
            continue
        image = artwork.get("image")
        thumbnails = artwork.get("thumbnails", {})
        if not isinstance(image, str) or not image or not isinstance(thumbnails, dict):
            raise ValueError("Malformed approved cover image URL.")
        preview = thumbnails.get("500")
        if preview is not None and not isinstance(preview, str):
            raise ValueError("Malformed cover preview URL.")
        return {"release_id": identifier, "image": image, "preview": preview}
    return None


def fetch_image(artwork, preview, open_url):
    if artwork is None:
        return None
    url = artwork["preview"] if preview and artwork.get("preview") else artwork["image"]
    url = url.replace("http://coverartarchive.org/", "https://coverartarchive.org/", 1)
    # Cover Art Archive directs image downloads to the Internet Archive.
    from urllib.parse import urlsplit
    target = urlsplit(url)
    if target.scheme != "https" or target.hostname not in ("coverartarchive.org", "archive.org") or target.username or target.password:
        raise ValueError("Cover image URL is not a trusted artwork host.")
    request = Request(url, headers={"User-Agent": "MIXIE/0.1"})
    with open_url(request, timeout=8 if preview else 30) as response:
        mime = response.headers.get_content_type()
        data = response.read(20_000_001)
    if mime not in ("image/jpeg", "image/png"):
        raise ValueError("Unsupported cover image format.")
    if not data or len(data) > 20_000_000:
        raise ValueError("Cover artwork size is invalid.")
    return {"mime": mime, "data": data}
