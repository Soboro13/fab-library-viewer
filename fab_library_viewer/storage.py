"""Read, check, and save private viewer data."""

import json
import os
from datetime import date, datetime
from pathlib import Path
import re
import stat
import sys
import tempfile
from uuid import UUID

from .fab_listing import clean_description, clean_licenses, iso_timestamp, safe_media_urls, safe_thumbnail_url

ENV_CATALOG = "FAB_LIBRARY_VIEWER_CATALOG"
SCHEMA_VERSION = 4
MAX_COLLECTION_NAME_LENGTH = 64
MAX_COLLECTIONS = 50
MAX_USER_NOTE = 500
BACKUPS_TO_KEEP = 7
DETAIL_DEFAULTS = {
    "description": "", "media_urls": [], "licenses": [], "published_at": "",
    "rating_average": 0, "rating_count": 0, "is_ai_generated": False, "details_at": "", "user_note": "",
}

TEXT_FIELDS = (
    "title", "publisher", "category", "listing_id", "listing_url", "thumbnail_url",
    "local_path", "listing_type", "distribution_method", "enriched_at", "enrich_note",
)
LIST_FIELDS = (
    "tags", "user_tags", "engine_versions", "asset_formats", "style_tags",
    "feature_tags", "target_platforms",
)
ITEM_FIELDS = TEXT_FIELDS + LIST_FIELDS + ("collections", "cache_size_bytes", "ownership_status", *DETAIL_DEFAULTS)


class CatalogError(RuntimeError):
    """A catalog operation could not be completed."""


class CatalogInputError(CatalogError):
    """The caller supplied invalid input."""


class ListingNotFoundError(CatalogError):
    """The requested product is missing from the loaded library."""


def fab_id(text):
    try:
        token = text.strip().rstrip("/").split("/")[-1]
        return str(UUID(token))
    except (AttributeError, ValueError) as cause:
        raise CatalogError(f"Invalid Fab listing UUID: {text!r}") from cause


def asset_key(item):
    if item.get("listing_id"):
        return ("fab", fab_id(item["listing_id"]))
    # Old catalogs can contain rows recorded before the Fab ID was available.
    return ("legacy", " ".join(item["title"].casefold().split()), " ".join(item["publisher"].casefold().split()))


def read_document(location):
    try:
        document = json.loads(location.read_text(encoding="utf-8"))
    except FileNotFoundError as cause:
        raise CatalogError(f"Catalog not found: {location}") from cause
    except (UnicodeError, json.JSONDecodeError) as cause:
        raise CatalogError(f"Could not read UTF-8 catalog JSON: {location}: {cause}") from cause
    if isinstance(document, dict):
        return document
    raise CatalogError(f"Expected a catalog object in {location}")


def _write_atomic(location, content, *, create_only=False):
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=location.parent, prefix=f".{location.name}.", suffix=".tmp",
            delete=False, mode="wb",
        ) as stage:
            pending = Path(stage.name)
            stage.write(content)
            stage.flush()
            os.fsync(stage.fileno())
        if create_only:
            try:
                if os.name == "nt":
                    pending.rename(location)
                    pending = None
                else:
                    os.link(pending, location)
            except FileExistsError:
                return False
        else:
            pending.replace(location)
            pending = None
        return True
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _clean_stored_images_and_text(item):
    if "thumbnail_url" in item:
        item["thumbnail_url"] = safe_thumbnail_url(item["thumbnail_url"])
    if isinstance(item.get("media_urls"), list):
        item["media_urls"] = safe_media_urls(item["media_urls"])
    if isinstance(item.get("description"), str):
        item["description"] = clean_description(item["description"])
    if isinstance(item.get("licenses"), list) and all(isinstance(value, str) for value in item["licenses"]):
        item["licenses"] = clean_licenses(item["licenses"])
    return item


def persist_document(location, document):
    items = document.get("items")
    if isinstance(items, list):
        document = {
            **document, "items": [
                _clean_stored_images_and_text(item.copy()) if isinstance(item, dict) else item
                for item in items
            ],
        }
    location.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(location, (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _reparse_point(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_regular_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not _reparse_point(info) and info.st_nlink == 1


def _backup_directory(location):
    folder = location.parent / "backups"
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return folder, False
    if not stat.S_ISDIR(info.st_mode) or _reparse_point(info):
        raise CatalogError("The backup location must be a regular directory.")
    return folder, True


def _backup_files(location, folder):
    pattern = re.compile(re.escape(location.stem) + r"-([0-9]{4})([0-9]{2})([0-9]{2})\.json")
    backups = []
    for path in folder.iterdir():
        match = pattern.fullmatch(path.name)
        if match:
            try:
                day = date(*map(int, match.groups()))
            except ValueError:
                continue
            if _is_regular_file(path):
                backups.append((day.isoformat(), path))
    return sorted(backups, reverse=True)


def backup_catalog(location):
    created, error = False, ""
    try:
        if not location.is_file():
            return {"created": False, "error": ""}
        folder, exists = _backup_directory(location)
        if not exists:
            folder.mkdir(exist_ok=True)
            _backup_directory(location)
        destination = folder / f"{location.stem}-{date.today():%Y%m%d}.json"
        try:
            info = destination.lstat()
        except FileNotFoundError:
            created = _write_atomic(destination, location.read_bytes(), create_only=True)
        else:
            if not stat.S_ISREG(info.st_mode) or _reparse_point(info):
                raise CatalogError("Today's backup location is not a regular file.")
        for _, old in _backup_files(location, folder)[BACKUPS_TO_KEEP:]:
            if _is_regular_file(old):
                old.unlink(missing_ok=True)
    except (CatalogError, OSError) as exc:
        error = str(exc)
    return {"created": created, "error": error}


def _backup_summary(location):
    try:
        folder, exists = _backup_directory(location)
        backups = _backup_files(location, folder) if exists else []
    except (CatalogError, OSError):
        backups = []
    return len(backups), backups[0][0] if backups else ""


def blank_catalog():
    return {
        "schema_version": SCHEMA_VERSION,
        "synced_at": None,
        "legacy_excluded": 0,
        "collections": [],
        "items": [],
    }


def upgrade_document(document):
    upgraded = blank_catalog()
    upgraded.update({key: value for key, value in document.items() if key in upgraded and key != "schema_version"})
    return upgraded


def clean_collection_name(value):
    trimmed = value.strip() if isinstance(value, str) else ""
    if len(trimmed) > MAX_COLLECTION_NAME_LENGTH or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", trimmed):
        return ""
    return trimmed


def collection_names(values, *, trim=False):
    if type(values) is not list or len(values) > MAX_COLLECTIONS:
        raise CatalogError(f"collections must be an array of at most {MAX_COLLECTIONS} names")
    names = [clean_collection_name(value) for value in values]
    if not all(names) or len(set(map(str.casefold, names))) != len(names):
        raise CatalogError("collections must contain valid, unique names")
    if not trim and names != values:
        raise CatalogError("collections names must not have surrounding whitespace")
    return names


def valid_user_note(value):
    return (isinstance(value, str) and len(value.strip()) <= MAX_USER_NOTE
            and not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\ud800-\udfff]", value))


def _invalid_detail_fields(item):
    for field, default in DETAIL_DEFAULTS.items():
        value = item.get(field, default)
        if field == "rating_average":
            valid = type(value) in (int, float) and 0 <= value <= 5
        elif field == "rating_count":
            valid = type(value) is int and value >= 0
        elif field == "user_note":
            valid = valid_user_note(value)
        elif isinstance(default, list):
            valid = isinstance(value, list) and all(
                isinstance(entry, str) and not re.search(r"[\ud800-\udfff]", entry) for entry in value
            )
        elif isinstance(default, str):
            valid = isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)
            if valid and value and field in ("published_at", "details_at"):
                valid = bool(iso_timestamp(value))
        else:
            valid = type(value) is type(default)
        if not valid:
            yield field


def project_catalog(document):
    projected = blank_catalog()
    projected["synced_at"] = document.get("synced_at")
    projected["legacy_excluded"] = document.get("legacy_excluded", 0)
    projected["collections"] = collection_names(document.get("collections", []), trim=True)
    rows = document.get("items", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CatalogError("Expected an array of catalog items")
    for row in rows:
        invalid = next(_invalid_detail_fields(row), None)
        if invalid is not None:
            raise CatalogError(f"Invalid catalog item field: {invalid}")
        asset = {key: str(row.get(key) or "").strip() for key in TEXT_FIELDS if key != "enrich_note"}
        asset["enrich_note"] = str(row.get("enrich_note") or "")
        asset.update({field: row.get(field, default) for field, default in DETAIL_DEFAULTS.items()})
        asset["user_note"] = asset["user_note"].strip()
        _clean_stored_images_and_text(asset)
        if asset["listing_id"]:
            identifier = fab_id(asset["listing_id"])
            asset.update(listing_id=identifier, listing_url="https://www.fab.com/listings/" + identifier)
        for key in LIST_FIELDS:
            supplied = row.get(key)
            if supplied is None:
                supplied = []
            if not isinstance(supplied, list):
                raise CatalogError(f"{key} must be an array for {asset['title']!r}.")
            entries = {str(entry).strip() for entry in supplied}
            asset[key] = sorted(entries - {""}, key=lambda entry: (entry.casefold(), entry))
        asset.update(
            ownership_status=row.get("ownership_status") or "confirmed",
            cache_size_bytes=row.get("cache_size_bytes", 0),
            collections=collection_names(row.get("collections", []), trim=True),
        )
        projected["items"].append(asset)
    return projected


def catalog_issues(document):
    problems = []
    version = document.get("schema_version")
    if type(version) is not int or version not in (1, 2, 3, SCHEMA_VERSION):
        problems.append("Unsupported catalog schema version")
    excluded = document.get("legacy_excluded", 0)
    if type(excluded) is not int or excluded < 0:
        problems.append("legacy_excluded must be a non-negative integer")
    try:
        declared = set(collection_names(document.get("collections", [])))
    except CatalogError as cause:
        problems.append(str(cause))
        declared = set()

    rows = document.get("items")
    if not isinstance(rows, list):
        return [*problems, "Catalog items must be an array"]
    if version in (1, 2, 3) and document.get("indexed_products", len(rows)) != len(rows):
        problems.append(f"indexed_products={document.get('indexed_products')} but items={len(rows)}")
    seen = set()
    for position, item in enumerate(rows):
        prefix = f"item {position}"
        if type(item) is not dict:
            problems.append(f"{prefix} is not an object")
            continue
        has_id = bool(item.get("listing_id"))
        for field in TEXT_FIELDS:
            entry = item.get(field, "")
            required = field == "title" or (field in ("publisher", "category") and not has_id)
            if not isinstance(entry, str) or (required and not entry.strip()):
                problems.append(f"{prefix} has invalid {field}")
        for field in LIST_FIELDS:
            values = item.get(field, [])
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                problems.append(f"{prefix} {field} must be an array of strings")
        problems.extend(f"{prefix} has invalid {field}" for field in _invalid_detail_fields(item))
        try:
            memberships = set(collection_names(item.get("collections", [])))
            if memberships - declared:
                problems.append(f"{prefix} belongs to an unknown collection")
            if memberships and not has_id:
                problems.append(f"{prefix} needs a listing_id to belong to a collection")
        except CatalogError as cause:
            problems.append(f"{prefix} {cause}")
        if item.get("enriched_at"):
            try:
                datetime.fromisoformat(str(item["enriched_at"]).replace("Z", "+00:00"))
            except ValueError:
                problems.append(f"{prefix} enriched_at must be an ISO timestamp or empty")
        size = item.get("cache_size_bytes", 0)
        if type(size) is not int or size < 0:
            problems.append(f"{prefix} cache_size_bytes must be a non-negative integer")
        if item.get("ownership_status") != "confirmed":
            problems.append(f"{prefix} does not have confirmed ownership")
        try:
            identity = asset_key(item)
        except (CatalogError, AttributeError, KeyError):
            problems.append(f"{prefix} has an invalid product identity")
        else:
            if identity in seen:
                problems.append(f"duplicate product: {item.get('title')}")
            seen.add(identity)
    return problems


def ensure_catalog(document):
    problems = catalog_issues(document)
    if problems:
        raise CatalogError("Invalid library catalog:\n" + "\n".join(problems))


def needs_listing_details(asset):
    return bool(asset.get("listing_id") and asset.get("enriched_at")
                and not asset.get("enrich_note") and not asset.get("details_at"))


def catalog_summary(document, location):
    assets = document["items"]
    stamp = document.get("synced_at")
    backup_count, last_backup = _backup_summary(location)
    # Keep the wire keys used by existing clients without storing redundant summaries.
    return dict(
        indexed_products=len(assets),
        total_products=len(assets),
        synced_at=stamp,
        fab_products=sum(1 for asset in assets if asset.get("listing_id")),
        downloaded=sum(1 for asset in assets if asset.get("local_path")),
        legacy_excluded=document.get("legacy_excluded", 0),
        category_counts={},
        sync_status="launcher-library-index" if stamp else "not-synced",
        sync_notes="",
        details_pending=sum(needs_listing_details(asset) for asset in assets),
        backup_count=backup_count,
        last_backup=last_backup,
    )


def resolve_catalog(explicit):
    supplied = explicit if explicit is not None else os.environ.get(ENV_CATALOG)
    if supplied:
        chosen = Path(supplied).expanduser()
        return chosen.resolve()
    if sys.platform != "win32":
        xdg = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
        return (Path(xdg) / "fab-library-viewer" / "library_catalog.json").resolve()
    return (Path.home() / "FabLibraryViewer" / "library_catalog.json").resolve()
