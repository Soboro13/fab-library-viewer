"""Launcher import, Fab metadata, private edits, and installed cache operations."""

from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing, contextmanager, nullcontext
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Optional
from urllib.parse import urlsplit
from uuid import UUID

from .fab_listing import DETAIL_FIELDS, FabListingError, build_listing_metadata, fetch_listing, get_tag_groups, safe_thumbnail_url
from .storage import (
    CatalogError, CatalogInputError, ListingNotFoundError, MAX_COLLECTION_NAME_LENGTH,
    DETAIL_DEFAULTS, MAX_COLLECTIONS, MAX_USER_NOTE, asset_key, blank_catalog, clean_collection_name, collection_names,
    ensure_catalog, fab_id, needs_listing_details, persist_document, project_catalog, read_document, upgrade_document,
    valid_user_note,
)


MAX_TAG_LENGTH = 100
MAX_COLLECTION_ITEM_IDS = 256
MAX_MANUAL_REQUEST_BYTES = 4 * 1024 * 1024
MAX_PASTED_JSON_BYTES = 1024 * 1024
MAX_SOURCE_STRING = 256 * 1024
MAX_METADATA_STRING = 2048
MAX_METADATA_LIST = 256
DEFAULT_LAUNCHER_DB = Path(
    "C:/ProgramData/Epic/EpicGamesLauncher/VaultCache/FabLibrary/listings_v1.db"
)
DEFAULT_CATALOG_CACHE = Path("C:/ProgramData/Epic/EpicGamesLauncher/Data/Catalog/catcache.bin")
FAB_NAMESPACE = "89efe5924d3d467c839449ab6ab52e7f"


ENRICH_FIELDS = (
    "publisher", "category", "tags", "engine_versions", "asset_formats", "thumbnail_url",
    "style_tags", "feature_tags", "listing_type", "distribution_method", "target_platforms",
)


class UnsafeCachePath(CatalogError):
    """Raised when a cache directory cannot be verified for removal."""


class LauncherSourcesMissing(CatalogError):
    public_message = "Launcher database not found and catalog cache not found. At least one source is required."


class ManualEnrichmentError(CatalogInputError):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class CollectionError(CatalogError):
    def __init__(self, message: str, code: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def local_installation_path(location: Optional[str], *, junction_target: bool = False) -> Optional[Path]:
    # Validate the spelling before any filesystem access, including lstat.
    if not isinstance(location, str) or not location or any(ord(c) < 32 for c in location):
        return None
    if os.name != "nt":
        path = Path(location)
        return path if path.is_absolute() and not location.startswith("//") and ".." not in path.parts else None
    location = location.replace("/", "\\")
    extended = ""
    if junction_target and location.startswith(("\\\\?\\", "\\??\\")):
        location = location[4:]
        if location.casefold().startswith("volume{"):
            extended = "\\\\?\\"
    volume = r"Volume\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}" if extended else r"[a-z]:"
    root = re.match(f"^({volume})\\\\", location, re.IGNORECASE)
    if root is None:
        return None
    segments = filter(None, location[root.end():].split("\\"))
    if any(segment.endswith((" ", ".")) or re.search(r'[:*?"<>|]', segment)
           or PureWindowsPath(segment).is_reserved() for segment in segments):
        return None
    # Inspect the DOS-device mapping without opening the drive root.
    target = ctypes.create_unicode_buffer(1024)
    if not _query_dos_device(root[1], target, len(target)):
        return None
    if not re.fullmatch(r"\\Device\\(?:HarddiskVolume|CdRom|Floppy)\d+", target.value, re.IGNORECASE):
        return None
    return Path(extended + location)


def path_components(directory: Path):
    # Older pathlib versions treat the bare extended-path prefix as a Volume GUID parent.
    return (part for part in (*reversed(directory.parents), directory) if str(part) != "\\\\?\\")


def local_directory_stats(directory: Path):
    # An ancestor junction can turn a drive-letter path into a remote lookup.
    for part in path_components(directory):
        info = part.lstat()
        if is_cache_link(info):
            raise UnsafeCachePath("The installation folder or a parent is a link or junction.")
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(str(part))
        yield info


def resolve_local_directory(directory: Path, *, allow_leaf_junction=True, missing_ok=False):
    visited = set()
    while True:
        for part in path_components(directory):
            try:
                info = part.lstat()
            except FileNotFoundError:
                if missing_ok:
                    return directory, None
                raise
            if is_cache_link(info):
                if (os.name != "nt" or getattr(info, "st_reparse_tag", None) != stat.IO_REPARSE_TAG_MOUNT_POINT
                        or (part == directory and not allow_leaf_junction)):
                    raise UnsafeCachePath("The installation path contains a disallowed link.")
                if part in visited or len(visited) >= 32:
                    raise UnsafeCachePath("The installation path contains too many junctions or a loop.")
                visited.add(part)
                # readlink reads the junction's substitute name without opening its target.
                target = local_installation_path(os.readlink(part), junction_target=True)
                if target is None:
                    raise UnsafeCachePath("The junction target is not a verified local volume.")
                directory = target / directory.relative_to(part)
                break
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(str(part))
        else:
            return directory, info


def mark_removal_paths(items: list[dict[str, Any]]) -> None:
    """Show where removal really deletes when VaultCache is reached through a junction."""
    if os.name != "nt":
        return
    root = local_installation_path(str(DEFAULT_LAUNCHER_DB.parent.parent))
    try:
        resolved = root and resolve_local_directory(root, missing_ok=True)[0]
    except (OSError, ValueError, RuntimeError):
        return
    if not resolved or resolved == root:
        return
    for item in items:
        saved = item.get("local_path") and local_installation_path(item["local_path"])
        if saved and saved.parent == root:
            item["removal_path"] = str(resolved / saved.name)


def installation_exists(location: Optional[str]) -> bool:
    directory = local_installation_path(location)
    if directory is None:
        return False
    try:
        resolve_local_directory(directory)
    except (OSError, UnsafeCachePath):
        return False
    return True


def read_launcher_items(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise CatalogError(f"Launcher database not found: {path}")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            acquisitions = {
                fab_id(row["listing_uid"])
                for row in connection.execute("SELECT listing_uid FROM listing_acquisition")
            }
            downloads: dict[str, list[sqlite3.Row]] = {}
            for row in connection.execute(
                "SELECT listing_uid, format, path, cache_size FROM download_meta "
                "ORDER BY downloaded_at DESC, id DESC"
            ):
                downloads.setdefault(fab_id(row["listing_uid"]), []).append(row)
            items: dict[str, dict[str, Any]] = {}
            for row in connection.execute(
                "SELECT uid, title, user_seller_name, category_name, thumbnail FROM local_listing"
            ):
                uid = fab_id(row["uid"])
                if uid not in acquisitions:
                    continue
                metadata = downloads.get(uid, [])
                installed = [entry for entry in metadata if installation_exists(entry["path"])]
                item = {
                    "listing_id": uid,
                    "listing_url": f"https://www.fab.com/listings/{uid}",
                    "title": row["title"],
                    "publisher": row["user_seller_name"],
                    "category": row["category_name"],
                    "thumbnail_url": safe_thumbnail_url(row["thumbnail"]),
                    "tags": [],
                    "engine_versions": [],
                    "asset_formats": [entry["format"] for entry in metadata if entry["format"]],
                    "local_path": installed[0]["path"] if installed else "",
                    "cache_size_bytes": sum(int(entry["cache_size"] or 0) for entry in installed),
                    "user_tags": [],
                    "ownership_status": "confirmed",
                }
                previous = items.get(uid, {})
                for field in ("title", "publisher", "category", "thumbnail_url"):
                    if not item[field] and previous.get(field):
                        item[field] = previous[field]
                items[uid] = item
    except sqlite3.Error as exc:
        raise CatalogError(f"Cannot read launcher database {path}: {exc}") from exc
    return list(items.values())


def cache_thumbnail(row: dict[str, Any]) -> str:
    images = sorted(row.get("keyImages") or [], key=lambda image: str(image.get("type", "")).casefold() != "thumbnail")
    return next(filter(None, (safe_thumbnail_url(image.get("url")) for image in images)), "")


def read_catalog_cache(path: Path) -> tuple[list[dict[str, Any]], int]:
    try:
        rows = json.loads(base64.b64decode(b"".join(path.read_bytes().split()), validate=True).decode("utf-8"))
    except (binascii.Error, UnicodeError, ValueError) as exc:
        raise CatalogError(f"Invalid launcher catalog cache {path}: {exc}") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CatalogError(f"Launcher catalog cache must contain an array of objects: {path}")
    items: dict[str, dict[str, Any]] = {}
    formats: dict[str, dict[str, set[str]]] = {}
    legacy_titles: set[str] = set()
    legacy_matches: dict[tuple[str, str], list[tuple[str, str]]] = {}
    try:
        for row in rows:
            paths = {entry["path"] for entry in row.get("categories") or []}
            if row.get("namespace") == "ue" and any(p.startswith(("assets/", "projects/", "plugins/")) for p in paths):
                legacy_titles.add(str(row.get("title") or "").strip().casefold())
                key = (str(row.get("title") or "").strip().casefold(), str(row.get("developer") or "").strip().casefold())
                categories = {p for p in paths if p.startswith(("assets/", "projects/", "plugins/"))}
                leaves = sorted(p for p in categories if not any(other.startswith(p + "/") for other in categories))
                if all(key):
                    legacy_matches.setdefault(key, []).append((cache_thumbnail(row), leaves[0] if len(leaves) == 1 else ""))
            if row.get("namespace") != FAB_NAMESPACE or not paths.intersection(("type/asset", "type/format-item")):
                continue
            uid = fab_id(((row.get("customAttributes") or {}).get("ListingIdentifier") or {}).get("value", ""))
            if "type/asset" in paths:
                items[uid] = {
                    "title": row.get("title"), "publisher": row.get("developer"), "category": "", "tags": [],
                    "listing_id": uid, "listing_url": f"https://www.fab.com/listings/{uid}",
                    "thumbnail_url": cache_thumbnail(row),
                    "ownership_status": "confirmed",
                }
            if "type/format-item" in paths:
                metadata = formats.setdefault(uid, {"engine_versions": set(), "asset_formats": set(), "target_platforms": set()})
                metadata["asset_formats"].update(
                    p.rsplit("/", 1)[-1] for p in paths if p.startswith("asset-format/") and p.count("/") >= 2
                    and not any(other.startswith(p + "/") for other in paths)
                )
                for release in row.get("releaseInfo") or []:
                    apps, platforms = release.get("compatibleApps") or [], release.get("platform") or []
                    if not isinstance(apps, list) or not isinstance(platforms, list):
                        raise CatalogError(f"Unexpected release metadata in launcher catalog cache: {path}")
                    metadata["engine_versions"].update(name[3:] for name in apps if isinstance(name, str) and re.fullmatch(r"UE_\d+\.\d+", name))
                    metadata["target_platforms"].update(str(platform) for platform in platforms if platform)
    except (AttributeError, KeyError, TypeError) as exc:
        raise CatalogError(f"Unexpected launcher catalog cache structure: {path}: {exc}") from exc
    for uid, item in items.items():
        item.update({field: sorted(values, key=str.casefold) for field, values in formats.get(uid, {}).items()})
        key = (str(item["title"] or "").strip().casefold(), str(item["publisher"] or "").strip().casefold())
        candidates = legacy_matches.get(key, [])
        if len(candidates) == 1:
            image, category = candidates[0]
            if not item["thumbnail_url"]:
                item["thumbnail_url"] = image
            if not item["category"]:
                item["category"] = category
    fab_titles = {str(item["title"] or "").strip().casefold() for item in items.values()}
    return list(items.values()), len(legacy_titles - fab_titles - {""})


def import_launcher(catalog_path: Path, launcher_db: Path, catalog_cache: Path = DEFAULT_CATALOG_CACHE) -> dict[str, int]:
    if catalog_path.resolve() in (launcher_db.resolve(), catalog_cache.resolve()):
        raise CatalogError("The catalog destination must differ from the launcher database and catalog cache.")
    if not launcher_db.is_file() and not catalog_cache.is_file():
        raise LauncherSourcesMissing(f"Launcher database not found: {launcher_db}; catalog cache not found: {catalog_cache}. At least one source is required.")
    cache_items, legacy_only = read_catalog_cache(catalog_cache) if catalog_cache.is_file() else ([], 0)
    downloaded = read_launcher_items(launcher_db) if launcher_db.is_file() else []
    launcher_ids = {item["listing_id"] for item in downloaded}
    combined = {item["listing_id"]: item for item in cache_items}
    for item in downloaded:
        previous = combined.setdefault(item["listing_id"], {})
        for field in ("engine_versions", "asset_formats", "target_platforms"):
            previous[field] = sorted(set(previous.get(field, [])) | set(item.get(field, [])), key=str.casefold)
        previous.update({field: value for field, value in item.items()
                         if field in ("local_path", "cache_size_bytes") or not previous.get(field)})
    incoming = project_catalog({"items": list(combined.values())})["items"]
    catalog = project_catalog(read_document(catalog_path)) if catalog_path.exists() else blank_catalog()
    ensure_catalog(catalog)
    existing = {asset_key(item): item for item in catalog["items"]}
    added = updated = 0
    for item in incoming:
        previous = existing.get(asset_key(item))
        if previous is None:
            catalog["items"].append(item)
            existing[asset_key(item)] = item
            added += 1
        else:
            for field, value in item.items():
                if field in ("local_path", "cache_size_bytes"):
                    if item["listing_id"] in launcher_ids:
                        previous[field] = value
                    continue
                if field in DETAIL_DEFAULTS or field in ("user_tags", "collections", "enriched_at", "enrich_note") or not value:
                    continue
                if field == "category" and previous.get(field):
                    continue
                if previous.get("enriched_at") and field in ENRICH_FIELDS and previous.get(field):
                    continue
                previous[field] = value
            updated += 1
    for item in catalog["items"]:
        if not installation_exists(item["local_path"]):
            item.update(local_path="", cache_size_bytes=0)
    catalog.update(synced_at=datetime.now(timezone.utc).isoformat(), legacy_excluded=legacy_only)
    ensure_catalog(catalog)
    persist_document(catalog_path, catalog)
    return {"added": added, "updated": updated}


def enrichment_updates(item, collections, metadata):
    updates = {field: value for field, value in metadata.items()
               if field in DETAIL_FIELDS or (field in ENRICH_FIELDS and value)}
    cleaned = project_catalog({"collections": collections, "items": [{**item, **updates}]})
    ensure_catalog(cleaned)
    asset = cleaned["items"][0]
    return {field: asset[field] for field in updates if field in DETAIL_FIELDS or asset[field]}


def save_enrichment(catalog_path: Path, item: dict[str, Any], updates: dict[str, Any],
                    note: str = "", file_lock: Any = None) -> dict[str, Any]:
    lock = file_lock if file_lock is not None else nullcontext()
    with lock:
        latest = project_catalog(read_document(catalog_path))
        current = next((entry for entry in latest["items"] if entry["listing_id"] == item["listing_id"]), None)
        if current is None:
            raise ListingNotFoundError(f"Listing disappeared during enrichment: {item['listing_id']}")
        # A late refusal must not undo a manual import completed during the request.
        if note and not current["enrich_note"] and (
            current["enriched_at"], current["details_at"]
        ) != (item["enriched_at"], item["details_at"]):
            return current
        current.update(updates)
        stamp = datetime.now(timezone.utc).isoformat()
        current["enrich_note"] = note
        if not note or not current["enriched_at"]:
            current["enriched_at"] = stamp
        if not note:
            current["details_at"] = stamp
        ensure_catalog(latest)
        persist_document(catalog_path, latest)
        return current


def enrich_catalog(catalog_path: Path, *, all_items: bool = False, listing_id: str = "",
                   limit: Optional[int] = None, deferred_ids: Optional[set[str]] = None,
                   file_lock: Any = None, include_details: bool = False) -> dict[str, Any]:
    if limit is not None and (type(limit) is not int or limit < 1):
        raise CatalogInputError("Enrichment limit must be a positive integer.")
    lock = file_lock if file_lock is not None else nullcontext()
    with lock:
        catalog = project_catalog(read_document(catalog_path))
        ensure_catalog(catalog)
    uid = fab_id(listing_id) if listing_id else None

    def pending(item):
        return item["listing_id"] and (not item["enriched_at"] or (include_details and needs_listing_details(item)))

    selected = [
        item for item in catalog["items"] if item["listing_id"]
        and (uid is None or item["listing_id"] == uid)
        and (all_items or uid or pending(item))
    ]
    if uid and not selected:
        raise ListingNotFoundError(f"Listing not found in catalog: {uid}")
    if include_details or deferred_ids is not None:
        deferred = deferred_ids if deferred_ids is not None else set()
        selected.sort(key=lambda item: (item["listing_id"] in deferred, include_details and bool(item["enriched_at"])))
    succeeded = consecutive = 0
    failures: list[dict[str, str]] = []
    last_reason = stop_reason = ""

    for item in selected[:limit]:
        try:
            metadata = fetch_listing(item["listing_id"])
            if not isinstance(metadata, dict):
                raise CatalogError("Listing metadata must be an object.")
            updates = enrichment_updates(item, catalog["collections"], metadata)
            save_enrichment(catalog_path, item, updates, file_lock=lock)
            if deferred_ids is not None:
                deferred_ids.discard(item["listing_id"])
            succeeded += 1
            consecutive = 0
            last_reason = ""
        except (FabListingError, CatalogError) as exc:
            failures.append({"listing_id": item["listing_id"], "title": item["title"], "reason": str(exc)})
            if isinstance(exc, FabListingError) and exc.rejection and not exc.blocked:
                save_enrichment(catalog_path, item, {}, exc.rejection, file_lock=lock)
                if deferred_ids is not None:
                    deferred_ids.discard(item["listing_id"])
                consecutive = 0
                last_reason = ""
                continue
            if deferred_ids is not None:
                deferred_ids.add(item["listing_id"])
            reason = exc.reason if isinstance(exc, FabListingError) else str(exc)
            transient = isinstance(exc, FabListingError) and exc.retryable
            consecutive = (consecutive + 1 if reason == last_reason else 1) if transient else 0
            last_reason = reason if transient else ""
            if isinstance(exc, FabListingError) and exc.blocked:
                stop_reason = "Blocked response; no further requests sent."
                break
            if consecutive >= 2:
                stop_reason = f"Two consecutive failures with the same cause: {reason}"
                break
    with lock:
        catalog = project_catalog(read_document(catalog_path))
        ensure_catalog(catalog)
    remaining = [item for item in catalog["items"] if pending(item)]
    if deferred_ids is not None and remaining and all(item["listing_id"] in deferred_ids for item in remaining):
        stop_reason = stop_reason or "Only failed products remain. Retry synchronization to try them again."
        deferred_ids.clear()
    return {
        "succeeded": succeeded, "failed": len(failures),
        "errors": failures, "remaining": len(remaining),
        "not_attempted": len(selected) - succeeded - len(failures), "stopped": stop_reason,
    }


def parse_manual_json(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ManualEnrichmentError("Expected pasted JSON text.", "unexpected_shape")
    try:
        if len(text.encode("utf-8")) > MAX_PASTED_JSON_BYTES:
            raise ManualEnrichmentError("Pasted JSON is too large.", "too_large")
        payload = json.loads(text)
    except (UnicodeError, ValueError) as exc:
        raise ManualEnrichmentError("Invalid JSON.", "not_json") from exc
    except RecursionError as exc:
        raise ManualEnrichmentError("JSON nesting is too deep.", "too_large") from exc
    if not isinstance(payload, dict):
        raise ManualEnrichmentError("Expected a product JSON object.", "unexpected_shape")
    pending = [(payload, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 32 or isinstance(value, (list, dict)) and len(value) > MAX_METADATA_LIST:
            raise ManualEnrichmentError("Too many JSON entries.", "too_large")
        if isinstance(value, str) and len(value) > MAX_SOURCE_STRING:
            raise ManualEnrichmentError("JSON text is too long.", "too_large")
        if isinstance(value, dict):
            pending.extend((entry, depth + 1) for entry in value.values())
        elif isinstance(value, list):
            pending.extend((entry, depth + 1) for entry in value)
    if any(payload.get(key) for key in ("detail", "error", "message", "captcha", "challenge")):
        raise ManualEnrichmentError("Fab refused this request.", "refused")
    return payload


def require_fab_url(value: str) -> None:
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        valid = (parts.scheme == "https" and (host == "fab.com" or host.endswith(".fab.com"))
                 and parts.port in (None, 443) and not parts.username and not parts.password
                 and not any(character.isspace() or ord(character) < 32 for character in value))
    except ValueError:
        valid = False
    if not valid:
        raise ManualEnrichmentError("Only HTTPS Fab URLs are allowed.", "unexpected_shape")


def enrich_manual(catalog_path: Path, listing_id: str, listing_json: str,
                  formats_json: str = "", *, file_lock: Any = None) -> dict[str, Any]:
    try:
        uid = str(UUID(listing_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ManualEnrichmentError("Invalid listing UUID.", "unexpected_shape") from exc
    lock = file_lock if file_lock is not None else nullcontext()
    with lock:
        catalog = project_catalog(read_document(catalog_path))
        ensure_catalog(catalog)
        item = next((entry for entry in catalog["items"] if entry["listing_id"] == uid), None)
        if item is None:
            raise ListingNotFoundError("Listing not found in catalog.")
    listing = parse_manual_json(listing_json)
    if not isinstance(formats_json, str):
        raise ManualEnrichmentError("Expected pasted format JSON text.", "unexpected_shape")
    formats = parse_manual_json(formats_json) if formats_json.strip() else None
    try:
        source_uid = str(UUID(listing["uid"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ManualEnrichmentError("Product UUID is missing or invalid.", "unexpected_shape") from exc
    if source_uid != uid:
        raise ManualEnrichmentError("JSON belongs to another product.", "wrong_listing")
    try:
        if (not isinstance(listing.get("title"), str) or not listing["title"].strip()
                or not isinstance(listing.get("listingType"), str) or not listing["listingType"].strip()
                or not isinstance(listing.get("assetFormats"), list)):
            raise ValueError()
        for asset_format in listing["assetFormats"]:
            if not isinstance(asset_format.get("assetFormatType", {}).get("code"), str):
                raise ValueError()
        for field, leaf in (("user", "sellerName"), ("category", "name")):
            node = listing.get(field) or {}
            if not isinstance(node, dict) or not isinstance(node.get(leaf, ""), str):
                raise ValueError()
        for field, leaf in (("tags", "name"), ("thumbnails", "mediaUrl")):
            entries = listing.get(field) or []
            if not isinstance(entries, list) or any(not isinstance(entry, dict) or not isinstance(entry.get(leaf, ""), str) for entry in entries):
                raise ValueError()
        if formats is not None:
            if (formats.get("assetFormatType", {}).get("code") != "unreal-engine"
                    or not isinstance(formats.get("versions"), list)
                    or not isinstance(formats.get("techDetails"), dict)):
                raise ValueError()
            for version in formats["versions"]:
                for field in ("engineVersions", "targetPlatforms"):
                    values = version.get(field) or []
                    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                        raise ValueError()
                    if any(len(value) > MAX_METADATA_STRING for value in values):
                        raise ManualEnrichmentError("Product metadata is too large.", "too_large")
            for details in formats["techDetails"].values():
                if details is not None and (not isinstance(details, dict) or not isinstance(details.get("distributionMethod", ""), str)):
                    raise ValueError()
        metadata = build_listing_metadata(listing, formats)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ManualEnrichmentError("Unexpected product JSON structure.", "unexpected_shape") from exc
    for field, value in metadata.items():
        if field in DETAIL_FIELDS:
            continue
        values = value if isinstance(value, list) else [value]
        if any(not isinstance(entry, str) for entry in values):
            raise ManualEnrichmentError("Unexpected metadata structure.", "unexpected_shape")
        if len(values) > MAX_METADATA_LIST or any(len(entry) > MAX_METADATA_STRING for entry in values):
            raise ManualEnrichmentError("Product metadata is too large.", "too_large")
        try:
            for entry in values:
                entry.encode("utf-8")
        except UnicodeError as exc:
            raise ManualEnrichmentError("Invalid Unicode in product metadata.", "unexpected_shape") from exc
    if metadata["listing_url"]:
        require_fab_url(metadata["listing_url"])
    try:
        groups = get_tag_groups()
    except FabListingError:
        groups = None
    if isinstance(groups, dict):
        try:
            classified = build_listing_metadata(listing, formats, groups)
            metadata.update({field: classified[field] for field in ("style_tags", "feature_tags")})
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    updates = enrichment_updates(item, catalog["collections"], metadata)
    return save_enrichment(catalog_path, item, updates, file_lock=lock)


def update_user_tags(catalog_path: Path, listing_id: str, add: list[str], remove: list[str]) -> dict[str, Any]:
    uid = fab_id(listing_id)
    if not isinstance(add, list) or not isinstance(remove, list):
        raise CatalogInputError("add and remove must be arrays of tag strings.")
    if any(not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_TAG_LENGTH
           for value in add + remove):
        raise CatalogInputError(f"Tags must be non-empty strings of at most {MAX_TAG_LENGTH} characters.")
    catalog = project_catalog(read_document(catalog_path))
    ensure_catalog(catalog)
    for item in catalog["items"]:
        if item["listing_id"] == uid:
            tags = {value.casefold(): value for value in item["user_tags"]}
            tags.update({value.strip().casefold(): value.strip() for value in add})
            for value in remove:
                tags.pop(value.strip().casefold(), None)
            item["user_tags"] = sorted(tags.values(), key=str.casefold)
            if add or remove:
                persist_document(catalog_path, catalog)
            return item
    raise ListingNotFoundError(f"Listing not found in catalog: {uid}")


def update_user_note(catalog_path: Path, listing_id: str, note: str) -> dict[str, Any]:
    try:
        uid = str(UUID(listing_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CatalogInputError("listing_id must be a Fab UUID.") from exc
    if not valid_user_note(note):
        raise CatalogInputError(f"Note must be text of at most {MAX_USER_NOTE} characters without control characters except LF.")
    catalog = project_catalog(read_document(catalog_path))
    ensure_catalog(catalog)
    for item in catalog["items"]:
        if item["listing_id"] == uid:
            if item["user_note"] != note.strip():
                item["user_note"] = note.strip()
                persist_document(catalog_path, catalog)
            return item
    raise ListingNotFoundError(f"Listing not found in catalog: {uid}")


def requested_collection_name(value: Any) -> str:
    name = clean_collection_name(value)
    if not name:
        raise CollectionError(f"Use a collection name of 1 to {MAX_COLLECTION_NAME_LENGTH} characters.", "invalid_name")
    return name


def update_collections(catalog_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    catalog = read_document(catalog_path)
    ensure_catalog(catalog)
    catalog = upgrade_document(catalog)
    names = catalog.get("collections", [])
    by_key = {name.casefold(): name for name in names}
    action = request.get("action")
    changed_items = 0
    if action == "reorder":
        try:
            order = [name.casefold() for name in collection_names(request.get("names"), trim=True)]
        except CatalogError as exc:
            raise CollectionError("List each current collection name once.", "invalid_order") from exc
        if set(order) != set(by_key):
            raise CollectionError("List each current collection name once.", "invalid_order")
        next_names = [by_key[key] for key in order]
    elif action in ("create", "rename", "delete"):
        name = requested_collection_name(request.get("name"))
        current = by_key.get(name.casefold())
        if action == "create":
            if current is not None:
                raise CollectionError("A collection with this name already exists.", "exists", 409)
            if len(names) >= MAX_COLLECTIONS:
                raise CollectionError(f"A catalog can contain at most {MAX_COLLECTIONS} collections.", "limit_reached")
            next_names = [*names, name]
        else:
            if current is None:
                raise CollectionError("Collection not found.", "not_found", 404)
            replacement = requested_collection_name(request.get("new_name")) if action == "rename" else None
            if replacement is not None and replacement.casefold() in by_key and by_key[replacement.casefold()] != current:
                raise CollectionError("A collection with this name already exists.", "exists", 409)
            next_names = [replacement if entry == current else entry
                          for entry in names if entry != current or replacement is not None]
            if current != replacement:
                for item in catalog["items"]:
                    memberships = item.get("collections", [])
                    if current in memberships:
                        item["collections"] = [replacement if entry == current else entry
                                               for entry in memberships if entry != current or replacement is not None]
                        changed_items += 1
    else:
        raise CollectionError("Unknown collection action.", "invalid_action")
    if next_names != names:
        catalog["collections"] = next_names
        ensure_catalog(catalog)
        persist_document(catalog_path, catalog)
    return {"collections": next_names, "changed_items": changed_items}


def update_collection_items(catalog_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    key = requested_collection_name(request.get("name")).casefold()
    add, remove = request.get("add", []), request.get("remove", [])
    if not isinstance(add, list) or not isinstance(remove, list) or len(add) + len(remove) > MAX_COLLECTION_ITEM_IDS:
        raise CollectionError(f"Use add and remove arrays with at most {MAX_COLLECTION_ITEM_IDS} IDs in total.", "invalid_ids")
    try:
        added, removed = [str(UUID(value)) for value in add], [str(UUID(value)) for value in remove]
    except (AttributeError, TypeError, ValueError) as exc:
        raise CollectionError("Each listing_id must be a Fab UUID.", "invalid_ids") from exc
    to_add, to_remove = set(added), set(removed)
    catalog = read_document(catalog_path)
    ensure_catalog(catalog)
    catalog = upgrade_document(catalog)
    names = catalog.get("collections", [])
    name = next((name for name in names if name.casefold() == key), None)
    if name is None:
        raise CollectionError("Collection not found.", "not_found", 404)
    changed = []
    found = set()
    for item in catalog["items"]:
        if not item.get("listing_id"):
            continue
        uid = fab_id(item["listing_id"])
        found.add(uid)
        memberships = item.get("collections", [])
        if uid in to_remove and name in memberships:
            item["collections"] = [entry for entry in memberships if entry != name]
        elif uid in to_add and uid not in to_remove and name not in memberships:
            item["collections"] = [*memberships, name]
        else:
            continue
        changed.append(item)
    skipped = [uid for uid in dict.fromkeys(added + removed) if uid not in found]
    if changed:
        ensure_catalog(catalog)
        persist_document(catalog_path, catalog)
    items = project_catalog({"collections": names, "items": changed})["items"]
    return {"collections": names, "items": items, "skipped": skipped}


def open_catalog_folder(catalog_path: Path, listing_id: str, *, file_lock: Any = None) -> tuple[int, dict[str, Any]]:
    try:
        uid = str(UUID(listing_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CatalogInputError("listing_id must be a Fab UUID.") from exc
    lock = file_lock if file_lock is not None else nullcontext()
    with lock:
        catalog = project_catalog(read_document(catalog_path))
        ensure_catalog(catalog)
        item = next((entry for entry in catalog["items"] if entry["listing_id"] == uid), None)
        if item is None:
            raise ListingNotFoundError("Listing not found in catalog.")
        local_path = item["local_path"]
    if sys.platform != "win32":
        return 501, {"error": "Opening folders is supported on Windows only.", "code": "unsupported"}
    if not local_path:
        return 409, {"error": "This product is not installed on this PC.", "code": "not_installed"}
    directory = local_installation_path(local_path)
    if directory is None:
        return 409, {"error": "The installation folder must be on a local drive.", "code": "missing_folder"}
    try:
        directory, _ = resolve_local_directory(directory)
        os.startfile(str(directory), "explore")
        return 200, {"ok": True}
    except UnsafeCachePath:
        return 409, {"error": "The installation folder uses an unverified link.", "code": "missing_folder"}
    except (FileNotFoundError, NotADirectoryError):
        pass
    return 409, {"error": "The installation folder is missing.", "code": "missing_folder"}


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _query_dos_device = _kernel32.QueryDosDeviceW
    _query_dos_device.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    _query_dos_device.restype = wintypes.DWORD
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _create_mutex = _kernel32.CreateMutexW
    _create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    _create_mutex.restype = wintypes.HANDLE
    _wait_for_object = _kernel32.WaitForSingleObject
    _wait_for_object.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _wait_for_object.restype = wintypes.DWORD
    _release_mutex = _kernel32.ReleaseMutex
    _release_mutex.argtypes = (wintypes.HANDLE,)
    _release_mutex.restype = wintypes.BOOL


@contextmanager
def installation_slot(*, wait: bool = False):
    if os.name != "nt":
        yield True
        return
    handle = _create_mutex(None, False, r"Local\FabLibraryViewer-VaultCache-Update")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        acquired, abandoned, timed_out, infinite = 0, 0x80, 0x102, 0xFFFFFFFF
        result = _wait_for_object(handle, infinite if wait else 0)
        if result == timed_out:
            yield False
            return
        if result not in (acquired, abandoned):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield True
        finally:
            _release_mutex(handle)
    finally:
        _close_handle(handle)


def is_cache_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@contextmanager
def pin_cache_directory(path: Path, *, share_writes: bool = False):
    # Deny renames and open the directory itself even if it has become a link.
    file_list_directory, share_read, share_write, open_existing = 1, 1, 2, 3
    backup_semantics, open_reparse_point = 0x02000000, 0x00200000
    sharing = share_read | share_write if share_writes else share_read
    handle = _create_file(str(path), file_list_directory, sharing, None,
                          open_existing, backup_semantics | open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or is_cache_link(info):
            raise UnsafeCachePath(f"Not a plain cache directory: {path}")
        yield info
    finally:
        _close_handle(handle)


def check_cache_entry(path: Path, expected: os.stat_result, current: os.stat_result) -> None:
    if (not os.path.samestat(expected, current) or stat.S_IFMT(expected.st_mode) != stat.S_IFMT(current.st_mode)
            or is_cache_link(expected) != is_cache_link(current)):
        raise OSError(f"Cache entry changed during removal: {path}")


def cache_entries(directory: Path, expected: os.stat_result):
    with pin_cache_directory(directory) as current:
        check_cache_entry(directory, expected, current)
        for child in directory.iterdir():
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode) and not is_cache_link(info):
                yield from cache_entries(child, info)
            else:
                yield child, info
    yield directory, current


def cache_file_size(info: os.stat_result) -> int:
    return info.st_size if stat.S_ISREG(info.st_mode) and not is_cache_link(info) else 0


def clear_cache_directory(directory: Path, original: os.stat_result) -> tuple[int, Optional[int], str, bool]:
    manifest_path, data_path = directory / "manifest", directory / "data"
    with pin_cache_directory(directory) as current:
        check_cache_entry(directory, original, current)
        try:
            manifest, data = manifest_path.lstat(), data_path.lstat()
        except FileNotFoundError as exc:
            raise UnsafeCachePath("The installation folder needs a manifest file and data directory.") from exc
        if not stat.S_ISREG(manifest.st_mode) or not stat.S_ISDIR(data.st_mode) or any(map(is_cache_link, (manifest, data))):
            raise UnsafeCachePath("The installation folder needs a plain manifest file and data directory.")
        with closing(cache_entries(directory, original)) as entries:
            before = dict(entries)
        if manifest_path not in before or data_path not in before:
            raise UnsafeCachePath("The installation folder changed before removal.")
        check_cache_entry(manifest_path, manifest, before[manifest_path])
        check_cache_entry(data_path, data, before[data_path])

    freed_bytes = removed = 0
    try:
        with closing(cache_entries(directory, original)) as entries:
            for path, _ in entries:
                if path not in before:
                    raise OSError(f"A cache entry appeared during removal: {path}")
                current = path.lstat()
                check_cache_entry(path, before[path], current)
                if stat.S_ISDIR(current.st_mode):
                    path.rmdir()
                else:
                    path.unlink()
                removed += 1
                freed_bytes += cache_file_size(current)
        return freed_bytes, None, "", False
    except (OSError, UnsafeCachePath, RecursionError) as exc:
        if not removed:
            return 0, None, str(exc), False
        try:
            try:
                original = directory.lstat()
            except FileNotFoundError:
                return freed_bytes, None, str(exc), True
            with closing(cache_entries(directory, original)) as entries:
                remaining = sum(cache_file_size(info) for _, info in entries)
        except (OSError, UnsafeCachePath, RecursionError):
            remaining = max(0, sum(map(cache_file_size, before.values())) - freed_bytes)
            return freed_bytes, remaining, f"{exc}. Remaining size estimated from the files removed.", True
        return freed_bytes, remaining, str(exc), True


def uninstall_selection(catalog_path: Path, listing_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        uid = str(UUID(listing_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CatalogInputError("listing_id must be a Fab UUID.") from exc
    payload = read_document(catalog_path)
    ensure_catalog(payload)
    payload = upgrade_document(payload)
    item = next((entry for entry in payload["items"] if entry.get("listing_id") == uid), None)
    if item is None:
        raise ListingNotFoundError("Listing not found in catalog.")
    return payload, item


def uninstall_catalog_item(catalog_path: Path, listing_id: str, confirm_path: str,
                           *, file_lock: Any = None) -> tuple[int, dict[str, Any]]:
    lock = file_lock if file_lock is not None else nullcontext()
    with lock:
        payload, item = uninstall_selection(catalog_path, listing_id)
    local_path = item.get("local_path", "")
    if not local_path:
        return 409, {"error": "This product is not installed on this PC.", "code": "not_installed"}
    if not isinstance(confirm_path, str):
        raise CatalogInputError("confirm_path must be a string.")
    if confirm_path != local_path:
        return 409, {"error": "The installation path changed. Refresh and confirm the current path.", "code": "path_changed"}
    if os.name != "nt":
        return 409, {"error": "Cache removal is supported on Windows only.", "code": "unsafe_path"}

    saved = local_installation_path(local_path)
    try:
        root = local_installation_path(str(DEFAULT_LAUNCHER_DB.parent.parent))
        if saved is None or root is None:
            raise UnsafeCachePath("The installation folder must be on a verified local drive.")
        resolved_root, _ = resolve_local_directory(root, missing_ok=True)
        if saved.parent not in (root, resolved_root):
            raise UnsafeCachePath("The installation folder must be a direct child of VaultCache.")
        if saved.name.casefold() == "fablibrary":
            raise UnsafeCachePath("The installation folder is outside the removable VaultCache folders.")
        directory, info = resolve_local_directory(resolved_root / saved.name, allow_leaf_junction=False, missing_ok=True)
        if directory.parent != resolved_root:
            raise UnsafeCachePath("The VaultCache location changed during removal.")
        catalog_location = catalog_path.resolve()
        if (catalog_location.is_relative_to(directory)
                or info is not None and any(os.path.samestat(info, part) for part in local_directory_stats(catalog_location.parent))):
            raise UnsafeCachePath("The installation folder contains the private catalog.")
        for other in payload["items"]:
            if other is item:
                continue
            other_path = local_installation_path(other.get("local_path"))
            if other_path is None:
                continue
            shared = other_path.is_relative_to(directory)
            if not shared and info is not None:
                # Match the same directory even when the other record uses a DOS short name.
                try:
                    other_path, _ = resolve_local_directory(other_path)
                    shared = any(os.path.samestat(info, part) for part in local_directory_stats(other_path))
                except (FileNotFoundError, NotADirectoryError, UnsafeCachePath):
                    pass
            if shared:
                raise UnsafeCachePath("Another product uses the same installation folder or a folder inside it.")
    except (OSError, ValueError, RuntimeError) as exc:
        return 409, {"error": str(exc), "code": "unsafe_path"}

    freed_bytes, remaining, failure, partial = 0, None, "", False
    if info is not None:
        try:
            with ExitStack() as parents:
                for parent in path_components(directory.parent):
                    parents.enter_context(pin_cache_directory(parent, share_writes=True))
                freed_bytes, remaining, failure, partial = clear_cache_directory(directory, info)
        except UnsafeCachePath as exc:
            return 409, {"error": str(exc), "code": "unsafe_path"}
        except (OSError, RecursionError) as exc:
            return 500, {"error": str(exc), "code": "delete_failed", "partial": False}
    if failure and not partial:
        return 500, {"error": failure, "code": "delete_failed", "partial": False}
    try:
        with lock:
            latest, updated = uninstall_selection(catalog_path, listing_id)
            if updated.get("local_path") != local_path:
                raise CatalogError("The installed path changed while the cache was being removed.")
            updated.update(local_path=local_path if remaining is not None else "", cache_size_bytes=remaining or 0)
            persist_document(catalog_path, latest)
    except (CatalogError, OSError, ValueError) as exc:
        detail = f"The cache operation finished, but the catalog could not be updated: {exc}"
        return 500, {"error": detail, "code": "delete_failed", "partial": partial and remaining is not None}
    if failure:
        return 500, {"error": failure, "code": "delete_failed", "partial": remaining is not None}
    item = project_catalog({"collections": latest.get("collections", []), "items": [updated]})["items"][0]
    return 200, {"item": item, "freed_bytes": freed_bytes}


