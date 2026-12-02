#!/usr/bin/env python3
"""Fetch public Fab listing metadata (no login) in the catalog's field names.

Usage: python fab_listing.py <listing uuid or Fab listing URL>
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from functools import lru_cache
from html.parser import HTMLParser
from itertools import islice
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlsplit


API = "https://www.fab.com/i/listings/"
THUMBNAIL_HOSTS = ("media.fab.com", "cdn1.epicgames.com")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
MIN_INTERVAL = 1.5  # seconds between requests; Fab is called at most ~1/s
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
ENGINE_RE = re.compile(r"^UE_(\d+)\.(\d+)")
DETAIL_FIELDS = ("description", "media_urls", "licenses", "published_at", "rating_average",
                 "rating_count", "is_ai_generated")
HTML_TAG = re.compile(r"</?[a-zA-Z][^<>]*>|<!--[\s\S]*?-->")
MAX_DESCRIPTION = 4000
MAX_MEDIA = MAX_LICENSES = 8
MAX_LICENSE = 100

_last_request = 0.0
_tag_group_lock = threading.Lock()
_request_lock = threading.Lock()


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(NoRedirects())


def safe_thumbnail_url(value):
    if not isinstance(value, str) or any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return ""
    if parts.scheme == "https" and host in THUMBNAIL_HOSTS and parts.netloc.casefold() in (host, f"{host}:443"):
        return value
    return ""


class _DescriptionParser(HTMLParser):
    _breaks = {
        "address", "article", "blockquote", "br", "div", "h1", "h2", "h3", "h4",
        "h5", "h6", "hr", "li", "ol", "p", "pre", "section", "table", "tr", "ul",
    }

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if self.hidden is None:
            if tag in ("script", "style"):
                self.hidden = tag
            elif tag in self._breaks:
                self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif self.hidden is None and tag in self._breaks:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.hidden is None:
            self.parts.append(data)


def clean_description(value):
    return HTML_TAG.sub("", value)[:MAX_DESCRIPTION]


def safe_media_urls(values):
    return list(islice(filter(None, map(safe_thumbnail_url, values)), MAX_MEDIA))


def clean_licenses(values):
    return list(islice(filter(None, (value.strip()[:MAX_LICENSE] for value in values)), MAX_LICENSES))


def iso_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?", value
    ):
        return ""
    # Python 3.9 accepts three or six fractional digits.
    normalized = re.sub(r"\.([0-9]+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    try:
        datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return value


def _gallery_urls(medias):
    if not isinstance(medias, list):
        return []
    urls = []
    for media in medias:
        if not isinstance(media, dict) or media.get("type", "image") != "image":
            continue
        images = media.get("images")
        if not isinstance(images, list):
            continue
        choices = []
        for image in images:
            if not isinstance(image, dict):
                continue
            width = image.get("width")
            url = safe_thumbnail_url(image.get("url"))
            if type(width) is int and width > 0 and url:
                choices.append((width, url))
        if choices:
            _, url = min(choices, key=lambda choice: (choice[0] < 640, abs(choice[0] - 640)))
            urls.append(url)
            if len(urls) == MAX_MEDIA:
                break
    return urls


def _listing_details(listing):
    details = {}
    if "description" in listing:
        parser = _DescriptionParser()
        if isinstance(listing["description"], str):
            parser.feed(listing["description"])
            parser.close()
        text = "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())
        details["description"] = clean_description(text)
    if "medias" in listing:
        details["media_urls"] = _gallery_urls(listing["medias"])
    if "licenses" in listing:
        licenses = listing["licenses"] if isinstance(listing["licenses"], list) else []
        details["licenses"] = clean_licenses(
            entry["name"] for entry in licenses if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        )
    if "publishedAt" in listing:
        details["published_at"] = iso_timestamp(listing["publishedAt"])
    if "ratings" in listing:
        ratings = listing["ratings"] if isinstance(listing["ratings"], dict) else {}
        average, count = ratings.get("averageRating"), ratings.get("total")
        details["rating_average"] = average if type(average) in (int, float) and 0 <= average <= 5 else 0
        details["rating_count"] = count if type(count) is int and count >= 0 else 0
    if "isAiGenerated" in listing:
        details["is_ai_generated"] = listing["isAiGenerated"] is True
    return details


class FabListingError(RuntimeError):
    """Raised when a listing cannot be fetched or parsed; the message says why."""

    def __init__(self, message: str, *, reason: str = "", blocked: bool = False,
                 rejection: str = "", retryable: bool = False):
        super().__init__(message)
        self.reason = reason or UUID_RE.sub("<listing>", message.split("https://", 1)[0]).strip()
        self.blocked = blocked
        self.rejection = rejection
        self.retryable = retryable


def _is_challenge(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    error = " ".join(str(payload.get(key, "")) for key in ("detail", "error", "message")).casefold()
    return "captcha" in payload or "challenge" in payload or any(word in error for word in ("captcha", "challenge"))


def _get_json(url: str) -> Any:
    with _request_lock:
        return _request_json(url)


def _request_json(url: str) -> Any:
    global _last_request
    wait = _last_request + MIN_INTERVAL - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with _opener.open(request, timeout=20) as response:
            body = response.read()
            if response.headers.get("cf-mitigated"):
                raise FabListingError("Cloudflare challenge", reason="Cloudflare challenge", blocked=True)
    except urllib.error.HTTPError as exc:
        hint = " (Cloudflare challenge)" if exc.headers.get("cf-mitigated") else ""
        rejection = ""
        if exc.code == 404 and not hint and url.startswith(API) and UUID_RE.match(url[len(API):]):
            rejection = "HTTP 404"
        json_forbidden = (exc.code == 403 and not hint
                          and exc.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold() == "application/json")
        body = b""
        # In Python 3.9 a streamless HTTPError does not initialize the response wrapper.
        if exc.fp is not None:
            try:
                if json_forbidden or exc.code == 404:
                    body = exc.read()
            except OSError:
                pass
            finally:
                exc.close()
        payload = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeError):
                pass
        if exc.code == 404 and (_is_challenge(payload) or any(marker in body.lower() for marker in (b"captcha", b"challenge", b"cf-chl-"))):
            hint = " (Challenge response)"
            rejection = ""
        if json_forbidden:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            # Only a listing-specific JSON reason completes a refused lookup.
            if (url.startswith(API) and UUID_RE.match(url[len(API):]) and not _is_challenge(payload)
                    and isinstance(detail, str) and detail.strip()
                    and detail.strip().casefold() not in ("forbidden", "access denied", "unauthorized")):
                rejection = detail
        raise FabListingError(
            f"HTTP {exc.code} {exc.reason}{hint}{': ' + rejection if rejection else ''}: {url}",
            reason=f"HTTP {exc.code}", blocked=not rejection and (exc.code in (401, 403, 429) or bool(hint)),
            rejection=rejection, retryable=exc.code == 408 or 500 <= exc.code < 600,
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = str(getattr(exc, "reason", exc))
        raise FabListingError(f"Network error: {reason}: {url}", reason=f"Network error: {reason}", retryable=True) from exc
    finally:
        _last_request = time.monotonic()
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise FabListingError(
            f"Response is not JSON (block page?): {url}", reason="Non-JSON response", blocked=True,
        ) from exc
    if _is_challenge(payload):
        raise FabListingError(f"Challenge response: {url}", reason="Challenge response", blocked=True)
    return payload


@lru_cache(maxsize=1)
def _tag_groups() -> Union[Dict[str, Any], FabListingError]:
    try:
        return _get_json("https://www.fab.com/i/tags/groups")
    except FabListingError as exc:
        return exc


def get_tag_groups() -> Union[Dict[str, Any], FabListingError]:
    with _tag_group_lock:
        return _tag_groups()


def _engine_versions(formats: Optional[Dict[str, Any]]) -> List[str]:
    found = set()
    for version in (formats or {}).get("versions") or []:
        for name in version.get("engineVersions") or []:
            match = ENGINE_RE.match(str(name))
            if match:
                found.add((int(match.group(1)), int(match.group(2))))
    return [f"{major}.{minor}" for major, minor in sorted(found)]


def build_listing_metadata(
    listing: Dict[str, Any], formats: Optional[Dict[str, Any]],
    tag_groups: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    uid = str(listing.get("uid") or "")
    thumbnails = listing.get("thumbnails") or [{}]
    tags = listing.get("tags") or []
    group_ids = {"style": set(), "technical_features": set()}
    for group in (tag_groups or {}).get("results") or []:
        if group.get("category") in group_ids:
            group_ids[group["category"]].update(tag["uid"] for tag in group.get("tags") or [] if tag.get("uid"))
    tech_details = (formats or {}).get("techDetails") or {}
    return {
        **_listing_details(listing),
        "listing_id": uid,
        "listing_url": f"https://www.fab.com/listings/{uid}" if uid else "",
        "title": str(listing.get("title") or ""),
        "publisher": str((listing.get("user") or {}).get("sellerName") or ""),
        "category": str((listing.get("category") or {}).get("name") or ""),
        "tags": [t["name"] for t in tags if t.get("name")],
        "style_tags": [t["name"] for t in tags if t.get("name") and t.get("uid") in group_ids["style"]],
        "feature_tags": [t["name"] for t in tags if t.get("name") and t.get("uid") in group_ids["technical_features"]],
        "listing_type": str(listing.get("listingType") or ""),
        "distribution_method": next(
            (str(details["distributionMethod"]) for details in tech_details.values()
             if isinstance(details, dict) and details.get("distributionMethod")), "",
        ),
        "target_platforms": sorted({
            str(platform) for version in (formats or {}).get("versions") or []
            for platform in version.get("targetPlatforms") or [] if platform
        }, key=str.casefold),
        "engine_versions": _engine_versions(formats),
        "asset_formats": [
            f["assetFormatType"]["code"]
            for f in listing.get("assetFormats") or []
            if (f.get("assetFormatType") or {}).get("code")
        ],
        "thumbnail_url": safe_thumbnail_url(thumbnails[0].get("mediaUrl")),
    }


def fetch_listing(listing_id: str) -> Dict[str, Any]:
    """Return the agreed catalog fields for one Fab listing.

    Accepts a bare uuid or any Fab listing URL (the launcher DB stores both).
    """
    match = UUID_RE.search(listing_id or "")
    if not match:
        raise FabListingError(f"No Fab listing uuid in: {listing_id!r}")
    uid = match.group(0).lower()
    listing = _get_json(API + uid)
    if not isinstance(listing, dict) or str(listing.get("uid") or "").lower() != uid:
        raise FabListingError(f"Unexpected listing payload for {uid}")
    try:
        codes = [
            (f.get("assetFormatType") or {}).get("code")
            for f in listing.get("assetFormats") or []
        ]
        # Engine versions only exist on the Unreal Engine format.
        formats = (
            _get_json(f"{API}{uid}/asset-formats/unreal-engine")
            if "unreal-engine" in codes
            else None
        )
        groups = get_tag_groups()
        if isinstance(groups, FabListingError):
            raise groups
        return build_listing_metadata(listing, formats, groups)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise FabListingError(f"Unexpected listing metadata for {uid}: {exc}", reason="Unexpected metadata") from exc


def main(argv: List[str]) -> int:
    if len(argv) != 2:
        print("usage: fab_listing.py <listing uuid or URL>", file=sys.stderr)
        return 2
    try:
        result = fetch_listing(argv[1])
    except FabListingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # ASCII escapes keep the output safe on non-UTF-8 consoles (e.g. cp949).
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
