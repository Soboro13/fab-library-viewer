"""Read, check, and save private viewer data."""

import json
import os
from datetime import datetime
from pathlib import Path
import re
import sys
import tempfile
from uuid import UUID

from .fab_listing import safe_thumbnail_url

ENV_CATALOG = "FAB_LIBRARY_VIEWER_CATALOG"
SCHEMA_VERSION = 4
MAX_COLLECTION_NAME_LENGTH = 64
MAX_COLLECTIONS = 50

TEXT_FIELDS = (
    "title", "publisher", "category", "listing_id", "listing_url", "thumbnail_url",
    "local_path", "listing_type", "distribution_method", "enriched_at", "enrich_note",
)
LIST_FIELDS = (
    "tags", "user_tags", "engine_versions", "asset_formats", "style_tags",
    "feature_tags", "target_platforms",
)
ITEM_FIELDS = TEXT_FIELDS + LIST_FIELDS + ("collections", "cache_size_bytes", "ownership_status")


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


def persist_document(location, document):
    items = document.get("items")
    if isinstance(items, list):
        document = {
            **document, "items": [
                {**item, "thumbnail_url": safe_thumbnail_url(item["thumbnail_url"])}
                if isinstance(item, dict) and "thumbnail_url" in item else item
                for item in items
            ],
        }
    location.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=location.parent, prefix=f".{location.name}.", suffix=".tmp",
            delete=False, mode="w", encoding="utf-8", newline="\n",
        ) as stage:
            pending = Path(stage.name)
            stage.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
            stage.flush()
            os.fsync(stage.fileno())
        pending.replace(location)
        pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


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


def project_catalog(document):
    projected = blank_catalog()
    projected["synced_at"] = document.get("synced_at")
    projected["legacy_excluded"] = document.get("legacy_excluded", 0)
    projected["collections"] = collection_names(document.get("collections", []), trim=True)
    rows = document.get("items", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CatalogError("Expected an array of catalog items")
    for row in rows:
        asset = {key: str(row.get(key) or "").strip() for key in TEXT_FIELDS if key != "enrich_note"}
        asset["enrich_note"] = str(row.get("enrich_note") or "")
        asset["thumbnail_url"] = safe_thumbnail_url(row.get("thumbnail_url"))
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


def catalog_summary(document):
    assets = document["items"]
    stamp = document.get("synced_at")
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
