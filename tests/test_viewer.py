"""Catalog regression tests using synthetic launcher records only."""

import contextlib
import base64
import hashlib
import http.client
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from unittest.mock import Mock, call, patch
from uuid import uuid4

from fab_library_viewer import __main__ as cli, fab_listing, operations as catalog, server, storage


FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
UNOWNED = "33333333-3333-4333-8333-333333333333"
OTHER_USER = "44444444-4444-4444-8444-444444444444"
NONLOCAL_PATHS = (
    r"\\offline.invalid\share\Asset", "//offline.invalid/share/Asset",
    r"\\?\C:\Asset", r"\\.\C:\Asset", r"\Asset", "relative/Asset", r"C:Asset",
)
BAD_THUMBNAIL = "https://media.fab.com.invalid/fixture.png"


@contextlib.contextmanager
def forbid_path_probes(paths, *, include_parents=True):
    blocked = {Path(value) for value in paths}
    if include_parents:
        blocked.update(path.parent for path in tuple(blocked) if path.is_absolute())

    def guard(method):
        def checked(path, *args, **kwargs):
            if path in blocked:
                raise AssertionError(f"Non-local path probed: {path}")
            return method(path, *args, **kwargs)
        return checked

    with contextlib.ExitStack() as stack:
        for name in ("exists", "is_dir", "lstat", "stat", "resolve"):
            stack.enter_context(patch.object(Path, name, guard(getattr(Path, name))))
        yield


def fixture_junction(test, target, link):
    if os.name == "nt":
        import _winapi

        try:
            _winapi.CreateJunction(str(target), str(link))
            return
        except OSError as exc:
            if exc.winerror not in (1, 5, 50, 1314):
                raise
            reason = f"Cannot create junction on this filesystem or with these permissions: {exc}"
    else:
        reason = "Windows is required to create directory junctions."
    print(f"Skipping {test.id()}: {reason}", file=sys.stderr)
    test.skipTest(reason)


def manual_sources(uid=FIRST):
    listing = {
        "uid": uid, "title": "Synthetic Manual Product", "listingType": "3d-model",
        "user": {"sellerName": "Manual Studio"}, "category": {"name": "Environment"},
        "tags": [{"uid": "synthetic-style", "name": "Fantasy"}, {"uid": "synthetic-feature", "name": "Rigged"}],
        "assetFormats": [{"assetFormatType": {"code": "unreal-engine"}}],
        "thumbnails": [{"mediaUrl": "https://media.fab.com/synthetic/thumb.png"}],
        "description": "<p>Synthetic &amp; useful</p><p>Second paragraph</p>",
        "user_tags": ["Overwrite"], "collections": ["Overwrite"], "local_path": "C:/Overwrite", "cache_size_bytes": 1,
        "ownership_status": "unconfirmed", "account_private": "synthetic-do-not-store",
    }
    formats = {"assetFormatType": {"code": "unreal-engine"},
               "techDetails": {"threeDModel": {"distributionMethod": "asset_pack"}},
               "versions": [{"uid": UNOWNED, "engineVersions": ["UE_5.8"], "targetPlatforms": ["Windows"]}]}
    groups = {"results": [{"category": "style", "tags": [{"uid": "synthetic-style"}]},
                          {"category": "technical_features", "tags": [{"uid": "synthetic-feature"}]}]}
    return listing, formats, groups


def cache_row(uid, title, paths, namespace=catalog.FAB_NAMESPACE):
    return {
        "id": "synthetic-internal-id", "entitlementName": "synthetic-private-entitlement",
        "namespace": namespace, "title": title, "developer": "Synthetic Cache Studio",
        "categories": [{"path": path} for path in paths],
        "customAttributes": {"ListingIdentifier": {"value": uid}},
        "keyImages": [{"type": "Screenshot", "url": "https://cdn1.epicgames.com/screen.png"},
                      {"type": "Thumbnail", "url": "https://cdn1.epicgames.com/thumb.png"}],
    }


def seed_collections(payload):
    payload["collections"] = ["Projects", "Empty"]
    payload["items"][0]["collections"] = ["Projects"]


class CatalogPathTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-data"
        scratch.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="catalog-path-", dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / "FabLibraryViewer" / "library_catalog.json"
        patches = contextlib.ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(Path, "home", return_value=self.root))
        patches.enter_context(patch("sys.platform", "win32"))
        self.environment = patches.enter_context(patch.dict("os.environ", {
            "XDG_DATA_HOME": str(self.root / "xdg"),
        }))
        self.environment.pop(storage.ENV_CATALOG, None)

    def run_path(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(cli.main([*arguments, "path"]), 0, errors.getvalue())
        self.assertEqual(errors.getvalue(), "")
        return Path(output.getvalue().strip())

    def test_explicit_path_takes_precedence_over_environment(self):
        override = self.root / "environment.json"
        self.environment[storage.ENV_CATALOG] = str(override)
        self.assertEqual(self.run_path(), override)
        self.assertEqual(self.run_path("--catalog", str(self.destination)), self.destination)
        self.assertFalse(self.destination.parent.exists())

    def test_windows_default_path_does_not_create_a_file(self):
        self.assertEqual(self.run_path(), self.destination)
        self.assertFalse(self.destination.parent.exists())

    def test_non_windows_default_keeps_xdg_path(self):
        with patch("sys.platform", "linux"):
            self.assertEqual(self.run_path(), self.root / "xdg" / "fab-library-viewer" / "library_catalog.json")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-data"
        scratch.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="B-catalog-test-", dir=scratch)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db = self.root / "launcher cache #1.db"
        self.cache = self.root / "catcache.bin"
        self.destination = self.root / "private.json"
        self.old_install = self.root / "Synthetic" / "Old"
        self.install = self.root / "Synthetic" / "New"
        self.old_install.mkdir(parents=True)
        self.install.mkdir()
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executescript("""
                CREATE TABLE local_listing (
                    uid TEXT PRIMARY KEY, user_uid TEXT, category_uid TEXT,
                    entitlement_uid TEXT, title TEXT, description TEXT,
                    average_rating REAL, review_count INTEGER,
                    is_ai_forbidden INTEGER, is_ai_generated INTEGER,
                    listing_type TEXT, created_at TEXT, updated_at TEXT,
                    published_at TEXT, published_at_unix INTEGER,
                    last_updated_at TEXT, thumbnail TEXT, media TEXT,
                    user_seller_name TEXT, category_name TEXT,
                    category_path TEXT, category_slug TEXT
                );
                CREATE TABLE listing_acquisition (listing_uid TEXT, user_uid TEXT);
                CREATE TABLE download_meta (
                    id INTEGER PRIMARY KEY, listing_uid TEXT, format TEXT,
                    quality TEXT, path TEXT, platform_included TEXT,
                    is_converted INTEGER, downloaded_at TEXT, cache_size INTEGER
                );
                CREATE TABLE tag (tag_uid TEXT, listing_uid TEXT, name TEXT, slug TEXT);
                CREATE TABLE format (
                    code TEXT, listing_uid TEXT, icon TEXT, name TEXT,
                    group_name TEXT, extensions TEXT
                );
                CREATE TABLE catalog (
                    listing_uid TEXT, title TEXT, description TEXT,
                    thumbnail TEXT, namespace TEXT
                );
            """)
            for uid, title in ((FIRST, "Synthetic Forest"), (SECOND, "Synthetic Audio"),
                               (UNOWNED, "Unowned Example"), (OTHER_USER, "Different User")):
                connection.execute(
                    "INSERT INTO local_listing "
                    "(uid, user_uid, entitlement_uid, title, thumbnail, user_seller_name, category_name) "
                    "VALUES (?, 'synthetic-seller', 'synthetic-entitlement', ?, ?, '', '')",
                    (f"https://www.fab.com/ko/listings/{uid}", title, "https://cdn1.epicgames.com/thumb.png"),
                )
            connection.executemany(
                "INSERT INTO listing_acquisition VALUES (?, ?)",
                [(FIRST, "synthetic-user"), (f"https://www.fab.com/listings/{SECOND}", "synthetic-user"),
                 (FIRST, "another-synthetic-user")],
            )
            connection.executemany(
                "INSERT INTO download_meta (listing_uid, format, path, downloaded_at, cache_size) "
                "VALUES (?, ?, ?, ?, ?)",
                [(FIRST, "unreal-engine", str(self.old_install), "2026-01-01", 100),
                 (FIRST, "fbx", str(self.install), "2026-02-01", 200),
                 (UNOWNED, "unreal-engine", str(self.install.parent / "Unowned"), "2026-02-01", 500)],
            )

    def run_cli(self, *arguments, expected=0):
        if arguments[0] == "import-launcher" and "--catalog-cache" not in arguments:
            arguments = (*arguments, "--catalog-cache", str(self.cache))
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["catalog.py", "--catalog", str(self.destination), *arguments]):
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                result = cli.main()
        self.assertEqual(result, expected, errors.getvalue())
        return output.getvalue(), errors.getvalue()

    def import_launcher(self):
        return self.run_cli("import-launcher", "--launcher-db", str(self.db))

    def load(self):
        return storage.read_document(self.destination)

    def test_import_clears_missing_install_and_ignores_files_as_directories(self):
        self.import_launcher()
        self.install.rmdir()
        self.import_launcher()
        item = next(entry for entry in self.load()["items"] if entry["listing_id"] == FIRST)
        self.assertEqual((item["local_path"], item["cache_size_bytes"]), (str(self.old_install), 100))
        self.old_install.rmdir()
        self.install.touch()
        self.import_launcher()
        item = next(entry for entry in self.load()["items"] if entry["listing_id"] == FIRST)
        self.assertEqual((item["local_path"], item["cache_size_bytes"]), ("", 0))
        self.assertEqual(item["asset_formats"], ["fbx", "unreal-engine"])

    @unittest.skipUnless(os.name == "nt", "Windows local-drive policy")
    def test_import_rejects_nonlocal_paths_before_probing_new_and_saved_values(self):
        for location in NONLOCAL_PATHS:
            with self.subTest(location=location):
                with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute("UPDATE download_meta SET path=? WHERE listing_uid=?", (location, FIRST))
                stored = storage.project_catalog({"items": [{"title": "Stored", "listing_id": UNOWNED}]})
                stored["items"][0].update(local_path=location, cache_size_bytes=999)
                storage.persist_document(self.destination, stored)
                with forbid_path_probes((location,)):
                    self.import_launcher()
                items = {item["listing_id"]: item for item in self.load()["items"]}
                for uid in (FIRST, UNOWNED):
                    self.assertEqual((items[uid]["local_path"], items[uid]["cache_size_bytes"]), ("", 0))

    @unittest.skipUnless(os.name == "nt", "Windows mapped drive policy")
    def test_installation_exists_rejects_mapped_drive_without_filesystem_probe(self):
        location = r"Z:\Asset"
        for target in (r"\Device\Mup\offline.invalid\share", r"\??\C:\Substituted"):
            with self.subTest(target=target):
                def mapping(drive, buffer, capacity):
                    self.assertEqual(drive, "Z:")
                    buffer.value = target
                    return len(target) + 1
                with patch.object(catalog, "_query_dos_device", side_effect=mapping), forbid_path_probes((location,)):
                    self.assertFalse(catalog.installation_exists(location))

    def test_import_keeps_installation_below_relocated_vaultcache(self):
        target = self.root / "Relocated VaultCache"
        folder = target / "PackA"
        folder.mkdir(parents=True)
        link = self.root / "VaultCache"
        fixture_junction(self, target, link)
        saved = link / folder.name
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE download_meta SET path=? WHERE listing_uid=?", (str(saved), FIRST))
        self.assertTrue(catalog.installation_exists(str(saved)))
        self.import_launcher()
        item = next(row for row in self.load()["items"] if row["listing_id"] == FIRST)
        self.assertEqual((item["local_path"], item["cache_size_bytes"]), (str(saved), 300))

    @unittest.skipUnless(os.name == "nt", "Windows volume-mapping policy")
    def test_junction_volume_guid_is_accepted_only_from_link_metadata(self):
        volume = r"\\?\Volume{11111111-2222-3333-4444-555555555555}\Pack"
        with patch.object(catalog, "_query_dos_device") as query:
            self.assertIsNone(catalog.local_installation_path(volume))
            query.assert_not_called()

        def mapping(device, buffer, capacity):
            self.assertEqual(device, "Volume{11111111-2222-3333-4444-555555555555}")
            buffer.value = r"\Device\HarddiskVolume2"
            return len(buffer.value) + 1

        with patch.object(catalog, "_query_dos_device", side_effect=mapping):
            local = catalog.local_installation_path(volume, junction_target=True)
        self.assertEqual(local, Path(volume))
        self.assertNotIn(Path("\\\\?\\"), list(catalog.path_components(local)))

    def test_thumbnail_filter_covers_launcher_cache_and_automatic_enrichment(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE local_listing SET thumbnail=?", (BAD_THUMBNAIL,))
        row = cache_row(FIRST, "Fixture", ["type/asset"])
        row["keyImages"] = [{"type": "Thumbnail", "url": BAD_THUMBNAIL}]
        self.write_cache([row])
        self.import_launcher()
        self.assertTrue(all(not item["thumbnail_url"] for item in self.load()["items"]))
        with patch.object(catalog, "fetch_listing", return_value={"thumbnail_url": BAD_THUMBNAIL}):
            result = catalog.enrich_catalog(self.destination, listing_id=FIRST)
        self.assertEqual(result["succeeded"], 1)
        self.assertTrue(all(not item["thumbnail_url"] for item in self.load()["items"]))

    def test_atomic_save_keeps_original_and_cleans_staging_after_fsync_or_replace_errors(self):
        storage.persist_document(self.destination, storage.blank_catalog())
        original = self.destination.read_bytes()
        replacement = dict(storage.blank_catalog(), collections=["QA"])
        for target in ("fab_library_viewer.storage.os.fsync", "pathlib.Path.replace"):
            with self.subTest(target=target), patch(target, side_effect=OSError("fixture write failure")):
                with self.assertRaisesRegex(OSError, "fixture write failure"):
                    storage.persist_document(self.destination, replacement)
                self.assertEqual(self.destination.read_bytes(), original)
                self.assertEqual(list(self.root.glob(f".{self.destination.name}.*.tmp")), [])
        storage.persist_document(self.destination, replacement)
        self.assertEqual(self.load(), replacement)

    def test_terminal_error_masks_native_quoted_and_forward_slash_home_paths(self):
        home = self.root / "Private Name"
        missing = home / "catalog.json"
        with patch.object(Path, "home", return_value=home):
            for detail in (str(missing), repr(str(missing)), missing.as_posix()):
                with self.subTest(detail=detail):
                    message = cli.terminal_message(OSError(detail))
                    self.assertNotIn("Private Name", message)
                    self.assertIn("%USERPROFILE%" if sys.platform == "win32" else "~", message)
                    self.assertIn("catalog.json", message)
            self.assertEqual(cli.mask_home_path(str(home) + "-other"), str(home) + "-other")

    def write_cache(self, rows):
        self.cache.write_bytes(base64.b64encode(json.dumps(rows).encode("utf-8")))

    def test_catalog_cache_merges_product_formats_and_excludes_other_types(self):
        fmt = cache_row(FIRST, "Format", ["type/format-item", "asset-format/game-engine", "asset-format/game-engine/unreal-engine"])
        fmt["releaseInfo"] = [{"compatibleApps": ["UE_4.27", "UE_5.4"], "platform": ["Windows", "Mac"]}]
        extra = cache_row(FIRST, "Second Format", ["type/format-item", "asset-format/3d-exchange/fbx"])
        extra["releaseInfo"] = [{"compatibleApps": ["UE_5.4", "UE_5.5"], "platform": ["Linux"]}]
        self.write_cache([
            fmt, extra, cache_row(FIRST, "Synthetic Forest", ["type/asset"]),
            cache_row(OTHER_USER, "Not Downloaded", ["type/asset"]),
            cache_row(UNOWNED, "Orphan Format", ["type/format-item"]),
            cache_row("", "UE Engine", ["engines/ue"], "ue"),
            cache_row("", "Fab Plugin", ["engines/plugins/fab"], "ue"),
            cache_row("", "Other Game", ["type/asset"], "some-game"),
            cache_row("", "Legacy Only", ["assets/props"], "ue"),
            cache_row("", "Synthetic Forest", ["assets/props"], "ue"),
        ])
        items, skipped = catalog.read_catalog_cache(self.cache)
        self.assertEqual({item["listing_id"] for item in items}, {FIRST, OTHER_USER})
        self.assertEqual(skipped, 1)
        first = items[0]
        self.assertEqual(first["engine_versions"], ["4.27", "5.4", "5.5"])
        self.assertEqual(first["asset_formats"], ["fbx", "unreal-engine"])
        self.assertEqual(first["target_platforms"], ["Linux", "Mac", "Windows"])
        self.assertEqual(first["thumbnail_url"], "https://cdn1.epicgames.com/thumb.png")
        serialized = json.dumps(items)
        self.assertNotIn("synthetic-internal-id", serialized)
        self.assertNotIn("synthetic-private-entitlement", serialized)

    def test_legacy_thumbnail_fallback_requires_unique_exact_title_and_publisher(self):
        first = cache_row(FIRST, "Matching", ["type/asset"])
        first["keyImages"] = []
        second = cache_row(SECOND, "Ambiguous", ["type/asset"])
        second["keyImages"] = []
        direct = cache_row(OTHER_USER, "Direct", ["type/asset"])
        legacy = cache_row("", "Matching", ["assets/props"], "ue")
        wrong_seller = cache_row("", "Matching", ["assets/props"], "ue")
        wrong_seller["developer"] = "Different Seller"
        wrong_seller["keyImages"] = [{"type": "Thumbnail", "url": "https://cdn1.epicgames.com/wrong.png"}]
        ambiguous = [cache_row("", "Ambiguous", ["assets/props"], "ue") for _ in range(2)]
        ambiguous[1]["keyImages"] = [{"type": "Thumbnail", "url": "https://cdn1.epicgames.com/other.png"}]
        legacy_direct = cache_row("", "Direct", ["assets/props"], "ue")
        legacy_direct["keyImages"] = [{"type": "Thumbnail", "url": "https://cdn1.epicgames.com/legacy.png"}]
        self.write_cache([legacy, wrong_seller, *ambiguous, legacy_direct, first, second, direct])
        items, _ = catalog.read_catalog_cache(self.cache)
        by_id = {item["listing_id"]: item for item in items}
        self.assertEqual(len(items), 3)
        self.assertEqual(by_id[FIRST]["thumbnail_url"], "https://cdn1.epicgames.com/thumb.png")
        self.assertEqual(by_id[SECOND]["thumbnail_url"], "")
        self.assertEqual(by_id[OTHER_USER]["thumbnail_url"], "https://cdn1.epicgames.com/thumb.png")

    def test_legacy_category_fallback_requires_one_matching_record(self):
        product = cache_row(FIRST, "Synthetic Forest", ["type/asset"])
        product["keyImages"] = []
        legacy = cache_row("", "Synthetic Forest", ["assets/environments", "assets/environments/city"], "ue")
        legacy["keyImages"] = []
        wrong_seller = cache_row("", "Synthetic Forest", ["assets/props"], "ue")
        wrong_seller["developer"] = "Another Studio"
        self.write_cache([product, legacy, wrong_seller])
        self.import_launcher()
        item = self.load()["items"][0]
        self.assertEqual(item["category"], "assets/environments/city")
        self.assertEqual(item["listing_type"], "")
        self.assertEqual(item["distribution_method"], "")
        with patch("fab_library_viewer.operations.fetch_listing", return_value={"category": "Public Fab Category"}):
            self.run_cli("enrich", "--listing-id", FIRST)
        self.import_launcher()
        self.assertEqual(self.load()["items"][0]["category"], "Public Fab Category")
        payload = self.load()
        payload["items"][0].update(category="Existing Category", enriched_at="")
        storage.persist_document(self.destination, payload)
        self.import_launcher()
        self.assertEqual(self.load()["items"][0]["category"], "Existing Category")
        for candidates in ([legacy, dict(legacy)], [wrong_seller],
                           [dict(legacy, categories=[{"path": "assets/props"}, {"path": "projects/showcases"}])]):
            with self.subTest(candidates=len(candidates)):
                self.write_cache([product, *candidates])
                items, _ = catalog.read_catalog_cache(self.cache)
                self.assertEqual(items[0]["category"], "")
                self.assertEqual(items[0]["thumbnail_url"], "")

    def test_unicode_title_survives_cache_import_and_utf8_file(self):
        title = "Synthetic \u2013 \u2014 Caf\u00e9 \U0001f41f ?"
        self.write_cache([cache_row(FIRST, title, ["type/asset"])])
        self.import_launcher()
        self.assertEqual(self.load()["items"][0]["title"], title)
        self.assertIn(title.encode("utf-8"), self.destination.read_bytes())

    def test_summary_numeric_source_counts_persist_after_import(self):
        self.write_cache([cache_row(OTHER_USER, "Cache Product", ["type/asset"]),
                          cache_row("", "Legacy Missing", ["assets/props"], "ue")])
        self.import_launcher()
        self.assertEqual(self.load()["legacy_excluded"], 1)
        summary = storage.catalog_summary(self.load(), self.destination)
        self.assertEqual({field: summary[field] for field in ("fab_products", "legacy_excluded", "downloaded")},
                         {"fab_products": 3, "legacy_excluded": 1, "downloaded": 1})
        catalog.update_user_tags(self.destination, FIRST, ["Keep counts"], [])
        self.assertEqual(self.load()["legacy_excluded"], 1)

    def test_two_launcher_sources_union_download_state_and_preserve_user_metadata(self):
        fmt = cache_row(FIRST, "Format", ["type/format-item", "asset-format/game-engine/unreal-engine"])
        fmt["releaseInfo"] = [{"compatibleApps": ["UE_5.4"], "platform": ["Windows"]}]
        self.write_cache([cache_row(FIRST, "Synthetic Forest", ["type/asset"]),
                          cache_row(OTHER_USER, "Not Downloaded", ["type/asset"]), fmt])
        output, _ = self.import_launcher()
        self.assertIn("3개 추가, 0개 갱신", output)
        payload = self.load()
        first = next(item for item in payload["items"] if item["listing_id"] == FIRST)
        self.assertEqual(first["local_path"], str(self.install))
        self.assertEqual(first["cache_size_bytes"], 300)
        self.assertEqual(first["engine_versions"], ["5.4"])
        self.assertFalse(next(item for item in payload["items"] if item["listing_id"] == OTHER_USER)["local_path"])
        catalog.update_user_tags(self.destination, FIRST, ["Personal"], [])
        with patch("fab_library_viewer.operations.fetch_listing", return_value={"engine_versions": ["5.8"], "publisher": "New Public Studio"}):
            self.run_cli("enrich", "--listing-id", FIRST)
        stamp = next(item for item in self.load()["items"] if item["listing_id"] == FIRST)["enriched_at"]
        self.import_launcher()
        first = next(item for item in self.load()["items"] if item["listing_id"] == FIRST)
        self.assertEqual(first["user_tags"], ["Personal"])
        self.assertEqual(first["engine_versions"], ["5.8"])
        self.assertEqual(first["publisher"], "New Public Studio")
        self.assertEqual(first["enriched_at"], stamp)

    def test_each_source_can_be_missing_and_invalid_cache_is_actionable(self):
        output, _ = self.import_launcher()
        self.assertIn("카탈로그 캐시가 없어", output)
        self.write_cache([cache_row(FIRST, "Cache Only", ["type/asset"])])
        output, _ = self.run_cli("import-launcher", "--launcher-db", str(self.root / "missing.db"))
        self.assertIn("런처 DB가 없어", output)
        self.cache.write_bytes(b"not valid base64")
        _, errors = self.import_launcher_failure()
        self.assertIn("Invalid launcher catalog cache", errors)

    def test_catalog_cannot_replace_catalog_cache(self):
        self.write_cache([cache_row(FIRST, "Cache Only", ["type/asset"])])
        original = self.cache.read_bytes()
        self.destination = self.cache
        _, errors = self.run_cli("import-launcher", "--launcher-db", str(self.db), expected=1)
        self.assertIn("must differ", errors)
        self.assertEqual(self.cache.read_bytes(), original)

    def import_launcher_failure(self):
        return self.run_cli("import-launcher", "--launcher-db", str(self.db), expected=1)

    def test_enrichment_stamp_and_limit_not_engine_versions_decide_work(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0]["engine_versions"] = ["5.4"]
        payload["items"][1]["enriched_at"] = "2026-01-01T00:00:00+00:00"
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.fetch_listing", return_value={"engine_versions": []}) as fetch:
            self.run_cli("enrich", "--limit", "1")
            fetch.assert_called_once_with(FIRST)
            fetch.reset_mock()
            self.run_cli("enrich")
            fetch.assert_not_called()
        first = self.load()["items"][0]
        self.assertTrue(first["enriched_at"])
        self.assertEqual(first["engine_versions"], ["5.4"])
        with patch("fab_library_viewer.operations.fetch_listing") as fetch:
            self.run_cli("enrich", "--limit", "0", expected=1)
            fetch.assert_not_called()

    def test_limit_counts_attempts_and_failure_moves_behind_fresh_items(self):
        self.import_launcher()
        deferred = set()
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=catalog.FabListingError("HTTP 503", reason="HTTP 503", retryable=True)) as fetch:
            result = catalog.enrich_catalog(self.destination, limit=1, deferred_ids=deferred)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["remaining"], 2)
        self.assertEqual(result["errors"][0], {"listing_id": FIRST, "title": "Synthetic Forest", "reason": "HTTP 503"})
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            result = catalog.enrich_catalog(self.destination, limit=1, deferred_ids=deferred)
        fetch.assert_called_once_with(SECOND)
        self.assertEqual(result["remaining"], 1)
        self.assertIn("Only failed products remain", result["stopped"])

    def test_empty_engine_response_is_successfully_stamped(self):
        self.import_launcher()
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich", "--limit", "1")
            fetch.reset_mock()
            self.run_cli("enrich", "--limit", "1")
            fetch.assert_called_once_with(SECOND)
        self.assertTrue(all(item["enriched_at"] for item in self.load()["items"]))

    def test_local_engine_versions_do_not_lose_authoritative_distribution_details(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0].update({"engine_versions": ["5.4"], "target_platforms": ["Windows"]})
        storage.persist_document(self.destination, payload)
        fab_listing._tag_groups.cache_clear()
        self.addCleanup(fab_listing._tag_groups.cache_clear)
        with patch("fab_library_viewer.fab_listing._get_json", side_effect=[
            {"uid": FIRST, "assetFormats": [{"assetFormatType": {"code": "unreal-engine"}}]},
            {"versions": [{"engineVersions": ["UE_5.4", "UE_5.8"], "targetPlatforms": ["Windows", "Mac"]}],
             "techDetails": {"threeDModel": {"distributionMethod": "asset_pack"}}},
            {"results": []},
        ]) as get:
            self.run_cli("enrich", "--listing-id", FIRST)
        self.assertEqual(get.call_count, 3)
        self.assertTrue(any(call.args[0].endswith("/asset-formats/unreal-engine") for call in get.call_args_list))
        self.assertEqual(self.load()["items"][0]["engine_versions"], ["5.4", "5.8"])
        self.assertEqual(self.load()["items"][0]["distribution_method"], "asset_pack")

    def test_enrichment_reloads_latest_file_and_only_updates_received_fields(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0]["publisher"] = "Before fetch"
        storage.persist_document(self.destination, payload)
        def fetch(uid):
            latest = self.load()
            latest["items"][0].update({"publisher": "Changed while fetching", "user_tags": ["Concurrent"]})
            seed_collections(latest)
            storage.persist_document(self.destination, latest)
            return {"engine_versions": ["5.8"]}
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=fetch):
            self.run_cli("enrich", "--listing-id", FIRST)
        first = self.load()["items"][0]
        self.assertEqual(first["publisher"], "Changed while fetching")
        self.assertEqual(first["user_tags"], ["Concurrent"])
        self.assertEqual(first["collections"], ["Projects"])
        self.assertEqual(self.load()["collections"], ["Projects", "Empty"])
        self.assertEqual(first["engine_versions"], ["5.8"])

    def test_import_counts_uuid_join_and_read_only_source(self):
        original = self.db.read_bytes()
        output, _ = self.import_launcher()
        self.assertIn("2개 추가, 0개 갱신", output)
        self.assertEqual(self.db.read_bytes(), original)
        payload = self.load()
        self.assertEqual(payload["schema_version"], storage.SCHEMA_VERSION)
        self.assertEqual(len(payload["items"]), 2)
        self.assertEqual({item["listing_id"] for item in payload["items"]}, {FIRST, SECOND})
        first = payload["items"][0]
        self.assertEqual(first["listing_url"], f"https://www.fab.com/listings/{FIRST}")
        self.assertEqual(first["asset_formats"], ["fbx", "unreal-engine"])
        self.assertEqual(first["local_path"], str(self.install))
        self.assertEqual(first["cache_size_bytes"], 300)
        self.assertEqual(first["engine_versions"], [])
        self.assertEqual(first["ownership_status"], "confirmed")
        self.assertEqual(set(first), set(storage.ITEM_FIELDS))
        serialized = json.dumps(payload)
        self.assertNotIn("synthetic-user", serialized)
        self.assertNotIn("synthetic-seller", serialized)
        self.assertNotIn("synthetic-entitlement", serialized)
        self.run_cli("validate")

    def test_reimport_preserves_user_tags_and_enriched_metadata(self):
        self.import_launcher()
        catalog.update_user_tags(self.destination, FIRST, ["Stylized", "Night"], [])
        payload = self.load()
        seed_collections(payload)
        payload["items"][0].update({
            "publisher": "Synthetic Studio", "category": "Environment",
            "tags": ["Forest"], "engine_versions": ["5.4"],
        })
        storage.persist_document(self.destination, payload)
        output, _ = self.import_launcher()
        self.assertIn("0개 추가, 2개 갱신", output)
        first = self.load()["items"][0]
        self.assertEqual(first["user_tags"], ["Night", "Stylized"])
        self.assertEqual(first["collections"], ["Projects"])
        self.assertEqual(self.load()["collections"], ["Projects", "Empty"])
        self.assertEqual(first["publisher"], "Synthetic Studio")
        self.assertEqual(first["category"], "Environment")
        self.assertEqual(first["tags"], ["Forest"])
        self.assertEqual(first["engine_versions"], ["5.4"])
        catalog.update_user_tags(self.destination, FIRST.upper(), ["STYLIZED"], ["night"])
        self.assertEqual(self.load()["items"][0]["user_tags"], ["STYLIZED"])
        self.assertEqual(self.load()["items"][0]["collections"], ["Projects"])
        self.assertEqual(self.load()["collections"], ["Projects", "Empty"])

    def test_url_and_bare_uuid_rows_merge_once_without_losing_metadata(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                "INSERT INTO local_listing (uid, title, user_seller_name, category_name, thumbnail) "
                "VALUES (?, '', 'Duplicate Studio', '', '')", (FIRST,),
            )
        output, _ = self.import_launcher()
        self.assertIn("2개 추가, 0개 갱신", output)
        first = self.load()["items"][0]
        self.assertEqual(first["title"], "Synthetic Forest")
        self.assertEqual(first["publisher"], "Duplicate Studio")
        self.assertEqual(first["thumbnail_url"], "https://cdn1.epicgames.com/thumb.png")
        self.assertEqual(first["cache_size_bytes"], 300)
        self.assertIn("0개 추가, 2개 갱신", self.import_launcher()[0])

    def test_version_two_catalog_still_reads_and_migrates(self):
        payload = storage.blank_catalog()
        payload.update({"schema_version": 2, "total_products": 1, "indexed_products": 1})
        payload["items"] = [{
            "title": "Legacy Forest", "publisher": "Legacy Studio", "category": "Environment",
            "tags": ["Forest"], "ownership_status": "confirmed",
        }]
        storage.persist_document(self.destination, payload)
        self.run_cli("validate")
        results = json.loads(self.run_cli("search", "forest", "--json")[0])
        self.assertIn("Forest", results[0]["title"])
        self.assertEqual(json.loads(self.run_cli("search", "--engine", "5.4", "--json")[0]), [])
        self.assertEqual(len(json.loads(self.run_cli(
            "search", "--engine", "5.4", "--include-unknown-engine", "--json"
        )[0])), 1)
        self.import_launcher()
        self.assertEqual(self.load()["schema_version"], storage.SCHEMA_VERSION)
        self.assertEqual(len(self.load()["items"]), 3)
        self.run_cli("validate")

    def test_engine_filter_excludes_known_incompatible_versions(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0]["engine_versions"] = ["5.4", "5.5"]
        storage.persist_document(self.destination, payload)
        def results(*arguments):
            return json.loads(self.run_cli("search", *arguments, "--json")[0])
        self.assertEqual([item["listing_id"] for item in results("--engine", "5.4")], [FIRST])
        self.assertEqual(len(results("--engine", "5.4", "--include-unknown-engine")), 2)
        self.assertEqual([item["listing_id"] for item in results(
            "--engine", "5.3", "--include-unknown-engine"
        )], [SECOND])
        self.assertEqual(results("--engine", "5"), [])

    def test_other_filters_combine_with_limit(self):
        self.import_launcher()
        catalog.update_user_tags(self.destination, FIRST, ["Stylized"], [])
        payload = self.load()
        payload["items"][0].update({"category": "Environment", "tags": ["Forest"]})
        storage.persist_document(self.destination, payload)
        results = json.loads(self.run_cli(
            "search", "forest", "--category", "environment", "--format", "UNREAL-ENGINE",
            "--tag", "stylized", "--downloaded", "--limit", "1", "--json"
        )[0])
        self.assertEqual(len(results), 1)
        self.assertIn("Forest", results[0]["title"])
        self.assertEqual(len(json.loads(self.run_cli("search", "--tag", "forest", "--json")[0])), 1)
        self.assertEqual(json.loads(self.run_cli("search", "--tag", "style", "--json")[0]), [])
        self.assertEqual(json.loads(self.run_cli("search", "--limit", "0", "--json")[0]), [])

    def test_uuid_identity_detects_duplicate_products(self):
        self.import_launcher()
        catalog.update_user_tags(self.destination, FIRST, ["Stylized"], [])
        saved = self.load()
        seed_collections(saved)
        storage.persist_document(self.destination, saved)
        payload = self.load()
        self.assertEqual(len(payload["items"]), 2)
        self.assertEqual(payload["items"][0]["user_tags"], ["Stylized"])
        self.assertEqual(payload["items"][0]["collections"], ["Projects"])
        self.assertEqual(payload["collections"], ["Projects", "Empty"])
        self.assertEqual(payload["items"][0]["local_path"], str(self.install))
        duplicate = dict(payload["items"][0], title="Different Title")
        payload["items"].append(duplicate)
        self.assertTrue(any("duplicate product" in error for error in storage.catalog_issues(payload)))

    def test_sanitizer_allowlist_and_field_validation(self):
        self.import_launcher()
        payload = self.load()
        payload["account_secret"] = "discard"
        payload["items"][0]["entitlement_uid"] = "discard"
        clean = storage.project_catalog(payload)
        self.assertNotIn("account_secret", clean)
        self.assertNotIn("entitlement_uid", clean["items"][0])
        for field, value in (("engine_versions", "5.4"), ("user_tags", {})):
            with self.subTest(field=field):
                invalid = dict(clean["items"][0], **{field: value})
                with self.assertRaises(catalog.CatalogError):
                    storage.project_catalog({"items": [invalid]})
        clean["items"][0]["cache_size_bytes"] = -1
        self.assertTrue(storage.catalog_issues(clean))

    def test_missing_or_incompatible_database_does_not_write_catalog(self):
        _, errors = self.run_cli("import-launcher", "--launcher-db", str(self.root / "missing.db"), expected=1)
        self.assertIn("Launcher database not found", errors)
        self.assertFalse(self.destination.exists())
        broken = self.root / "broken.db"
        with contextlib.closing(sqlite3.connect(broken)) as connection, connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        _, errors = self.run_cli("import-launcher", "--launcher-db", str(broken), expected=1)
        self.assertIn("listing_acquisition", errors)
        self.assertFalse(self.destination.exists())
        self.destination.write_text("existing destination", encoding="utf-8")
        self.run_cli("import-launcher", "--launcher-db", str(broken), expected=1)
        self.assertEqual(self.destination.read_text(encoding="utf-8"), "existing destination")

    def test_sqlite_connection_is_read_only(self):
        connect = sqlite3.connect
        def check_connection(*arguments, **keywords):
            self.assertTrue(keywords["uri"])
            self.assertTrue(arguments[0].startswith("file:"))
            self.assertTrue(arguments[0].endswith("?mode=ro"))
            connection = connect(*arguments, **keywords)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("CREATE TABLE forbidden_write (value TEXT)")
            return connection
        with patch.object(catalog.sqlite3, "connect", side_effect=check_connection):
            self.import_launcher()

    def test_tag_errors_leave_catalog_unchanged(self):
        self.import_launcher()
        original = self.destination.read_bytes()
        for uid, tags in ((UNOWNED, ["style"]), (FIRST, [" "]), ("invalid", ["style"])):
            with self.subTest(uid=uid):
                with self.assertRaises(storage.CatalogError):
                    catalog.update_user_tags(self.destination, uid, tags, [])
                self.assertEqual(self.destination.read_bytes(), original)

    def test_collection_search_filters_members(self):
        self.import_launcher()
        self.assertEqual({"collections": self.load()["collections"]}, {"collections": []})
        catalog.update_collections(self.destination, {"action": "create", "name": "  Projects "})
        catalog.update_collections(self.destination, {"action": "create", "name": "Pinned"})
        catalog.update_collection_items(self.destination, {"name": "Projects", "add": [FIRST]})
        catalog.update_collection_items(self.destination, {"name": "Pinned", "add": [FIRST, SECOND]})
        results = json.loads(self.run_cli("search", "--collection", " PROJECTS ", "--json")[0])
        self.assertEqual([item["listing_id"] for item in results], [FIRST])
        self.assertEqual(results[0]["collections"], ["Projects", "Pinned"])
        self.assertEqual(json.loads(self.run_cli("search", "--collection", "Project", "--json")[0]), [])
        catalog.update_collection_items(self.destination, {"name": "projects", "remove": [FIRST]})
        self.assertEqual(json.loads(self.run_cli("search", "--collection", "Projects", "--json")[0]), [])
        catalog.update_collections(self.destination, {"action": "delete", "name": "projects"})
        self.assertEqual({"collections": self.load()["collections"]}, {"collections": ["Pinned"]})
        self.assertEqual(len(self.load()["items"]), 2)

    def test_cli_writes_utf8_to_pipes_with_legacy_encodings_configured(self):
        titles = ["가나다 에셋", "한글 Café™ 🐟"]
        storage.persist_document(self.destination, storage.project_catalog({
            "collections": ["Encoding QA"],
            "items": [
                {"listing_id": uid, "title": title, "publisher": "제작자", "collections": ["Encoding QA"]}
                for uid, title in zip((FIRST, SECOND), titles)
            ],
        }))
        command = [sys.executable, "-B", "-X", "utf8=0", "-m", "fab_library_viewer", "--catalog"]
        search = [*command, str(self.destination), "search", "--collection", "Encoding QA", "--limit", "100"]
        missing = self.root / "없는 Café 🐟.json"
        for encoding in ("cp949", "cp1252"):
            with self.subTest(encoding=encoding):
                env = {**os.environ, "PYTHONIOENCODING": f"{encoding}:strict"}
                plain = subprocess.run(search, env=env, capture_output=True, timeout=10, check=True)
                self.assertIn("가나다 에셋 — 제작자", plain.stdout.decode("utf-8"))
                self.assertIn(titles[1], plain.stdout.decode("utf-8"))
                self.assertEqual(plain.stderr, b"")
                structured = subprocess.run([*search, "--json"], env=env, capture_output=True, timeout=10, check=True)
                results = json.loads(structured.stdout.decode("utf-8"))
                self.assertEqual([item["title"] for item in results], titles)
                self.assertEqual(structured.stderr, b"")
                error = subprocess.run([*command, str(missing), "search"], env=env, capture_output=True, timeout=10)
                self.assertEqual(error.returncode, 1)
                self.assertIn(cli.mask_home_path(str(missing)), error.stderr.decode("utf-8"))

    def test_collection_schema_accepts_old_catalogs_and_rejects_dangling_memberships(self):
        self.import_launcher()
        payload = self.load()
        payload.pop("collections")
        for item in payload["items"]:
            item.pop("collections")
        for version in (1, 2, 3):
            with self.subTest(version=version):
                storage.ensure_catalog({**payload, "schema_version": version})
                clean = storage.project_catalog({**payload, "schema_version": version})
                self.assertEqual(clean["collections"], [])
                self.assertTrue(all(item["collections"] == [] for item in clean["items"]))

        payload["collections"] = ["Projects"]
        payload["items"][0]["collections"] = ["Missing"]
        storage.persist_document(self.destination, payload)
        _, errors = self.run_cli("validate", expected=1)
        self.assertIn("belongs to an unknown collection", errors)
        payload["items"][0].update(collections=["Projects"], listing_id="", title="Legacy", publisher="Studio", category="Props")
        self.assertIn("item 0 needs a listing_id to belong to a collection", storage.catalog_issues(payload))
        payload["collections"] = ["Projects", "PROJECTS"]
        self.assertIn("collections must contain valid, unique names", storage.catalog_issues(payload))

    def test_catalog_cannot_replace_launcher_database(self):
        original = self.db.read_bytes()
        self.destination = self.db
        _, errors = self.run_cli("import-launcher", "--launcher-db", str(self.db), expected=1)
        self.assertIn("must differ", errors)
        self.assertEqual(self.db.read_bytes(), original)

    def test_manual_cli_reuses_conversion_and_limits_file_input(self):
        self.import_launcher()
        listing, formats, groups = manual_sources()
        source = self.root / "copied listing.json"
        format_source = self.root / "copied format.json"
        source.write_text(json.dumps(listing), encoding="utf-8-sig")
        format_source.write_text(json.dumps(formats), encoding="utf-8")
        with patch("fab_library_viewer.operations.get_tag_groups", return_value=groups), patch("fab_library_viewer.operations.fetch_listing") as fetch:
            output, _ = self.run_cli("enrich", "--listing-id", FIRST, "--from-file", str(source), "--formats-file", str(format_source))
        fetch.assert_not_called()
        self.assertIn("직접 가져오기 완료", output)
        item = self.load()["items"][0]
        self.assertEqual(item["engine_versions"], ["5.8"])
        self.assertEqual(item["style_tags"], ["Fantasy"])
        self.assertEqual(item["local_path"], str(self.install))
        with patch("fab_library_viewer.operations.get_tag_groups", return_value=groups):
            self.run_cli("enrich", "--listing-id", FIRST, "--from-file", str(source))
        source.write_bytes(b" " * (catalog.MAX_PASTED_JSON_BYTES + 1))
        _, errors = self.run_cli("enrich", "--listing-id", FIRST, "--from-file", str(source), expected=1)
        self.assertIn("크기 한도", errors)
        self.run_cli("enrich", "--from-file", str(source), expected=1)
        self.run_cli("enrich", "--listing-id", FIRST, "--formats-file", str(format_source), expected=1)

    def test_enrich_fills_public_fields_and_preserves_private_state(self):
        self.import_launcher()
        catalog.update_user_tags(self.destination, FIRST, ["Personal"], [])
        saved = self.load()
        seed_collections(saved)
        storage.persist_document(self.destination, saved)
        before = saved["items"][0]
        metadata = {
            "publisher": "Public Studio", "category": "Environment", "tags": ["Fantasy", "Rigged"],
            "engine_versions": ["5.8"], "asset_formats": ["unreal-engine"],
            "thumbnail_url": "https://cdn1.epicgames.com/public.png", "style_tags": ["Fantasy"],
            "feature_tags": ["Rigged"], "listing_type": "3d-model",
            "distribution_method": "asset_pack", "target_platforms": ["Windows", "Mac"],
            "user_tags": ["Overwrite"], "collections": ["Overwrite"], "local_path": "C:/Overwrite", "cache_size_bytes": 1,
            "ownership_status": "unconfirmed", "account_secret": "discard",
        }
        with patch("fab_library_viewer.operations.fetch_listing", return_value=metadata) as fetch:
            output, _ = self.run_cli("enrich", "--listing-id", FIRST)
        fetch.assert_called_once_with(FIRST)
        self.assertIn("1개 성공, 0개 실패", output)
        first = self.load()["items"][0]
        for field in catalog.ENRICH_FIELDS:
            self.assertEqual(first[field], sorted(metadata[field], key=str.casefold) if isinstance(metadata[field], list) else metadata[field])
        for field in ("user_tags", "collections", "local_path", "cache_size_bytes", "ownership_status"):
            self.assertEqual(first[field], before[field])
        self.assertEqual(self.load()["collections"], ["Projects", "Empty"])
        self.assertNotIn("account_secret", first)
        self.import_launcher()
        for field in ("style_tags", "feature_tags", "listing_type", "distribution_method", "target_platforms"):
            self.assertEqual(self.load()["items"][0][field], first[field])
        self.run_cli("validate")

    def test_launcher_import_preserves_details_and_user_note(self):
        self.import_launcher()
        payload = self.load()
        seed_collections(payload)
        fields = {
            "description": "Detail text", "media_urls": ["https://media.fab.com/picture.png"],
            "licenses": ["Personal"], "published_at": "2026-01-01T00:00:00Z",
            "rating_average": 4.5, "rating_count": 2, "is_ai_generated": True,
            "details_at": "2026-01-01T00:00:00Z", "user_note": "Keep this note",
            "user_tags": ["Keep"], "collections": ["Projects"],
        }
        payload["items"][0].update(fields)
        storage.persist_document(self.destination, payload)
        self.import_launcher()
        actual = self.load()["items"][0]
        self.assertEqual({field: actual[field] for field in fields}, fields)

    def test_empty_enrichment_retains_existing_values(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0].update({
            "publisher": "Keep Studio", "engine_versions": ["5.8"], "style_tags": ["Fantasy"],
            "feature_tags": ["Rigged"], "listing_type": "3d-model",
            "distribution_method": "asset_pack", "target_platforms": ["Windows"],
        })
        storage.persist_document(self.destination, payload)
        before = self.load()
        for blank in ("", "   "):
            with self.subTest(blank=blank):
                metadata = {field: [blank] if isinstance(before["items"][0][field], list) else blank for field in catalog.ENRICH_FIELDS}
                with patch("fab_library_viewer.operations.fetch_listing", return_value=metadata):
                    self.run_cli("enrich", "--listing-id", FIRST)
                after = self.load()
                self.assertTrue(after["items"][0].pop("enriched_at"))
                self.assertTrue(after["items"][0].pop("details_at"))
                expected_payload = json.loads(json.dumps(before))
                expected_payload["items"][0].pop("enriched_at")
                expected_payload["items"][0].pop("details_at")
                self.assertEqual(after, expected_payload)

    def test_default_all_and_single_enrichment_selection(self):
        self.import_launcher()
        payload = self.load()
        payload["items"][0]["engine_versions"] = ["5.8"]
        payload["items"][0]["enriched_at"] = "2026-01-01T00:00:00+00:00"
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich")
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [SECOND])
            fetch.reset_mock()
            self.run_cli("enrich", "--all")
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [FIRST, SECOND])
            fetch.reset_mock()
            self.run_cli("enrich", "--listing-id", FIRST)
            fetch.assert_called_once_with(FIRST)
            fetch.reset_mock()
            self.run_cli("enrich", "--listing-id", UNOWNED, expected=1)
            fetch.assert_not_called()

    def test_enrich_partial_failure_saves_other_successes_and_returns_nonzero(self):
        self.import_launcher()
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=[
            fab_listing.FabListingError("HTTP 404 Not Found", reason="HTTP 404", rejection="HTTP 404"),
            {"engine_versions": ["5.8"], "style_tags": ["Fantasy"]},
        ]) as fetch:
            output, errors = self.run_cli("enrich", expected=1)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("1개 성공, 1개 실패", output)
        self.assertIn(FIRST, errors)
        self.assertIn("HTTP 404", errors)
        self.assertEqual(self.load()["items"][0]["engine_versions"], [])
        self.assertEqual(self.load()["items"][1]["engine_versions"], ["5.8"])
        self.run_cli("validate")

    def test_product_rejection_is_recorded_skipped_and_can_be_retried(self):
        self.import_launcher()
        catalog.update_user_tags(self.destination, FIRST, ["Keep"], [])
        detail = "Mature content hidden for user"
        refusal = fab_listing.FabListingError(f"HTTP 403 Forbidden: {detail}", reason="HTTP 403", rejection=detail)
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=[refusal, {"style_tags": ["Fantasy"]}]) as fetch:
            output, errors = self.run_cli("enrich", expected=1)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("1개 성공, 1개 실패", output)
        self.assertNotIn("Blocked response", errors)
        first = self.load()["items"][0]
        self.assertEqual(first["enrich_note"], detail)
        self.assertTrue(first["enriched_at"])
        self.assertEqual(first["user_tags"], ["Keep"])
        self.import_launcher()
        self.assertEqual(self.load()["items"][0]["enrich_note"], detail)
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich")
            fetch.assert_not_called()
            self.run_cli("enrich", "--listing-id", FIRST)
            fetch.assert_called_once_with(FIRST)
        self.assertEqual(self.load()["items"][0]["enrich_note"], "")
        payload = self.load()
        payload["items"][0]["enrich_note"] = detail
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich", "--all")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.load()["items"][0]["enrich_note"], "")
        self.run_cli("validate")

    def test_temporary_enrichment_failure_remains_retryable_without_note(self):
        self.import_launcher()
        for reason in ("HTTP 503", "Network error: timed out"):
            with self.subTest(reason=reason):
                with patch("fab_library_viewer.operations.fetch_listing", side_effect=fab_listing.FabListingError(reason, reason=reason, retryable=True)):
                    self.run_cli("enrich", "--listing-id", FIRST, expected=1)
                first = self.load()["items"][0]
                self.assertEqual(first["enrich_note"], "")
                self.assertEqual(first["enriched_at"], "")
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich")
        self.assertEqual(fetch.call_count, 2)

    def test_consecutive_not_found_results_finish_and_default_skips_them(self):
        self.import_launcher()
        payload = self.load()
        payload["items"].append(dict(payload["items"][0], listing_id=UNOWNED, listing_url=f"https://www.fab.com/listings/{UNOWNED}"))
        payload["total_products"] = payload["indexed_products"] = 3
        payload["items"][0]["user_tags"] = ["Keep"]
        storage.persist_document(self.destination, payload)
        not_found = fab_listing.FabListingError("HTTP 404 Not Found", reason="HTTP 404", rejection="HTTP 404")
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=[not_found, not_found, {}]) as fetch:
            output, errors = self.run_cli("enrich", expected=1)
        self.assertEqual(fetch.call_count, 3)
        self.assertIn("1개 성공, 2개 실패, 0개 미시도", output)
        self.assertIn("보강 대기 0개", output)
        self.assertNotIn("Two consecutive failures", errors)
        items = self.load()["items"]
        self.assertTrue(all(item["enriched_at"] for item in items))
        self.assertEqual([item["enrich_note"] for item in items], ["HTTP 404", "HTTP 404", ""])
        self.assertEqual(items[0]["user_tags"], ["Keep"])
        with patch("fab_library_viewer.operations.fetch_listing") as fetch:
            self.run_cli("enrich")
            fetch.assert_not_called()
        with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
            self.run_cli("enrich", "--listing-id", FIRST)
        self.assertEqual(self.load()["items"][0]["enrich_note"], "")

    def test_repeated_nontransient_metadata_errors_do_not_trigger_transient_stop(self):
        self.import_launcher()
        error = fab_listing.FabListingError("Unexpected metadata", reason="Unexpected metadata")
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=error) as fetch:
            result = catalog.enrich_catalog(self.destination)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["stopped"], "")
        self.assertTrue(all(not item["enriched_at"] for item in self.load()["items"]))

    def test_enrich_stops_repeated_cause_or_block_without_requesting_remainder(self):
        self.import_launcher()
        payload = self.load()
        payload["items"].append(dict(payload["items"][0], listing_id=UNOWNED, listing_url=f"https://www.fab.com/listings/{UNOWNED}"))
        payload["indexed_products"] = payload["total_products"] = 3
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=[
            fab_listing.FabListingError(f"HTTP 503 Service Unavailable: https://www.fab.com/i/listings/{FIRST}", retryable=True),
            fab_listing.FabListingError(f"HTTP 503 Service Unavailable: https://www.fab.com/i/listings/{SECOND}", retryable=True),
        ]) as fetch:
            output, errors = self.run_cli("enrich", expected=1)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("2개 실패, 1개 미시도", output)
        self.assertIn("Two consecutive failures", errors)
        with patch("fab_library_viewer.operations.fetch_listing", side_effect=[
            {"engine_versions": ["5.8"]},
            fab_listing.FabListingError("HTTP 403 Forbidden", blocked=True),
        ]) as fetch:
            output, errors = self.run_cli("enrich", expected=1)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("1개 성공, 1개 실패, 1개 미시도", output)
        self.assertIn("Blocked response", errors)
        self.assertEqual(self.load()["items"][0]["engine_versions"], ["5.8"])

    def test_style_feature_type_filters_and_all_fields_export(self):
        self.import_launcher()
        with patch("fab_library_viewer.operations.fetch_listing", return_value={
            "engine_versions": ["5.8"], "style_tags": ["Fantasy"], "feature_tags": ["Rigged"],
            "listing_type": "3d-model", "distribution_method": "asset_pack", "target_platforms": ["Windows"],
        }):
            self.run_cli("enrich", "--listing-id", FIRST)
        results = json.loads(self.run_cli(
            "search", "--engine", "5.8", "--style", "fantasy", "--feature", "RIGGED",
            "--type", "3D-MODEL", "--format", "fbx", "--downloaded", "--json", "--limit", "100"
        )[0])
        self.assertEqual(len(results), 1)
        self.assertEqual(set(results[0]), set(storage.ITEM_FIELDS))
        self.assertEqual(results[0]["distribution_method"], "asset_pack")
        self.assertEqual(json.loads(self.run_cli("search", "--style", "fant", "--json")[0]), [])
        self.assertEqual(json.loads(self.run_cli("search", "--feature", "Nanite", "--json")[0]), [])
        self.assertEqual(json.loads(self.run_cli("search", "--type", "audio", "--json")[0]), [])

    def test_versions_one_to_three_accept_absent_optional_public_fields(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                payload = storage.blank_catalog()
                payload.update({"schema_version": version, "total_products": 1, "indexed_products": 1})
                item = storage.project_catalog({"items": [{
                    "title": "Legacy", "publisher": "Studio", "category": "Props",
                }]})["items"][0]
                for field in ("style_tags", "feature_tags", "listing_type", "distribution_method", "target_platforms"):
                    item.pop(field)
                payload["items"] = [item]
                storage.persist_document(self.destination, payload)
                self.run_cli("validate")
                self.run_cli("search", "--style", "Fantasy", "--json")


class ViewerServerTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-data"
        scratch.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="E-viewer-test-", dir=scratch)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.destination = self.root / "catalog.json"
        self.launcher_db = self.root / "VaultCache" / "FabLibrary" / "listings_v1.db"
        self.launcher_cache = self.root / "catcache.bin"
        for name, path in (("DEFAULT_LAUNCHER_DB", self.launcher_db),
                           ("DEFAULT_CATALOG_CACHE", self.launcher_cache)):
            patcher = patch.object(catalog, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.index = self.root / "web/index.html"
        self.index.parent.mkdir()
        self.index.write_text("<!doctype html><title>Synthetic Viewer</title>", encoding="utf-8")
        payload = storage.project_catalog({"items": [{"listing_id": FIRST, "title": "Synthetic Forest"}]})
        payload["total_products"] = 1
        storage.persist_document(self.destination, payload)
        for name in ("fetch_listing", "read_launcher_items", "read_catalog_cache", "get_tag_groups"):
            blocked = patch.object(catalog, name, side_effect=AssertionError("No external Fab or launcher access in server tests"))
            blocked.start()
            self.addCleanup(blocked.stop)
        if os.name == "nt":
            # Keep the real Windows lock within each fixture and out of parallel suites.
            create_mutex = catalog._create_mutex
            mutex_name = rf"Local\FabLibraryViewer-Test-{uuid4().hex}"
            mutex = patch.object(catalog, "_create_mutex",
                                 lambda attributes, owner, _name: create_mutex(attributes, owner, mutex_name))
            mutex.start()
            self.addCleanup(mutex.stop)
        with patch.object(server, "PACKAGE_ROOT", self.root):
            self.server = server.create_view_server(self.destination, 0)
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.origin = f"http://{self.host}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers={"Host": self.host, **(headers or {})})
            response = connection.getresponse()
            content = response.read()
            payload = json.loads(content) if response.getheader("Content-Type", "").startswith("application/json") else content
            return response.status, payload, dict(response.getheaders())
        finally:
            connection.close()

    def post(self, path, body, headers=None):
        return self.request("POST", path, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json", **(headers or {})})

    def uninstall_fixture(self):
        if os.name != "nt":
            self.skipTest("Windows VaultCache removal")
        database = self.launcher_db
        database.parent.mkdir(parents=True)
        database.write_bytes(b"protected launcher database")
        directory = database.parent.parent.resolve() / "Synthetic Asset"
        self.write_cache_folder(directory)
        self.set_installation(directory)
        return directory, database

    def write_cache_folder(self, directory):
        (directory / "data").mkdir(parents=True, exist_ok=True)
        (directory / "manifest").write_bytes(b"manifest")
        (directory / "data" / "payload").write_bytes(b"asset payload")

    def set_installation(self, directory):
        payload = storage.read_document(self.destination)
        payload["items"][0].update(local_path=str(directory), cache_size_bytes=999, user_tags=["Keep"])
        storage.persist_document(self.destination, payload)

    def uninstall(self, directory, **fields):
        return self.post("/api/uninstall", {"listing_id": FIRST, "confirm_path": str(directory), **fields})[:2]

    def test_uninstall_removes_only_one_folder_and_updates_catalog(self):
        directory, db = self.uninstall_fixture()
        sibling = directory.with_name("Sibling")
        self.write_cache_folder(sibling)
        saved = storage.read_document(self.destination)
        seed_collections(saved)
        storage.persist_document(self.destination, saved)
        original = saved["items"][0]
        status, result = self.uninstall(directory)
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {"item": {**original, "local_path": "", "cache_size_bytes": 0}, "freed_bytes": 21})
        self.assertFalse(directory.exists())
        self.assertEqual((sibling / "data" / "payload").read_bytes(), b"asset payload")
        self.assertEqual(db.read_bytes(), b"protected launcher database")
        self.assertEqual(storage.read_document(self.destination)["items"][0], result["item"])
        self.assertEqual(storage.read_document(self.destination)["collections"], ["Projects", "Empty"])
        self.assertEqual(self.uninstall(directory)[1]["code"], "not_installed")

    def test_uninstall_missing_directory_clears_installation_marker(self):
        directory, _ = self.uninstall_fixture()
        missing = directory.with_name("Already Gone")
        self.set_installation(missing)
        status, result = self.uninstall(missing)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["freed_bytes"], 0)
        self.assertEqual((result["item"]["local_path"], result["item"]["cache_size_bytes"]), ("", 0))
        self.assertTrue(directory.is_dir())

    def test_uninstall_requires_the_current_exact_confirm_path_and_product(self):
        directory, _ = self.uninstall_fixture()
        saved = self.destination.read_bytes()
        status, result = self.uninstall(directory.with_name("Previous"), path=str(directory))
        self.assertEqual((status, result["code"]), (409, "path_changed"))
        self.assertEqual(self.uninstall(directory, listing_id=SECOND)[0], 404)
        self.assertEqual(self.uninstall(directory, listing_id="bad UUID")[0], 400)
        self.assertEqual(self.uninstall(directory, confirm_path=[])[0], 400)
        self.assertTrue(directory.is_dir())
        self.assertEqual(self.destination.read_bytes(), saved)

    def test_uninstall_refuses_root_outside_nested_protected_and_bad_structure(self):
        directory, db = self.uninstall_fixture()
        root = directory.parent
        protected = (root, self.root / "Outside", root / "wrapper" / "Nested", db.parent)
        for target in protected:
            self.write_cache_folder(target)
        invalid = root / "Bad structure"
        invalid.mkdir()
        (invalid / "manifest").touch()
        wrong_type = root / "Not a directory"
        wrong_type.touch()
        for target in (*protected, invalid, wrong_type):
            with self.subTest(target=target.name):
                self.set_installation(target)
                status, result = self.uninstall(target)
                self.assertEqual((status, result["code"]), (409, "unsafe_path"))
                self.assertTrue(target.exists())
        self.assertTrue(directory.is_dir())
        self.assertEqual(db.read_bytes(), b"protected launcher database")

    def test_uninstall_refuses_target_junction_and_removes_nested_junction_only(self):
        directory, _ = self.uninstall_fixture()

        outside = self.root / "Outside"
        self.write_cache_folder(outside)
        target_link = directory.with_name("Target junction")
        fixture_junction(self, outside, target_link)
        self.set_installation(target_link)
        status, result = self.uninstall(target_link)
        self.assertEqual((status, result["code"]), (409, "unsafe_path"))
        self.assertTrue(target_link.exists())
        linked_data = directory.with_name("Linked data")
        linked_data.mkdir()
        (linked_data / "manifest").write_bytes(b"manifest")
        fixture_junction(self, outside, linked_data / "data")
        self.set_installation(linked_data)
        status, result = self.uninstall(linked_data)
        self.assertEqual((status, result["code"]), (409, "unsafe_path"))
        self.assertTrue((linked_data / "manifest").is_file())
        fixture_junction(self, outside, directory / "data" / "Nested junction")
        self.set_installation(directory)
        status, result = self.uninstall(directory)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["freed_bytes"], 21)
        self.assertFalse(directory.exists())
        self.assertEqual((outside / "data" / "payload").read_bytes(), b"asset payload")

    def test_open_and_remove_installation_below_relocated_vaultcache(self):
        root = self.launcher_db.parent.parent
        target = self.root / "Relocated VaultCache"
        target.mkdir()
        fixture_junction(self, target, root)
        installed = target / "Pack"
        self.write_cache_folder(installed)
        outside = self.root / "Outside relocated cache"
        self.write_cache_folder(outside)
        fixture_junction(self, outside, installed / "data" / "Nested junction")
        fixture_junction(self, outside, target / "Target junction")
        saved = root / "Target junction"
        self.set_installation(saved)
        status, result = self.uninstall(saved)
        self.assertEqual((status, result["code"]), (409, "unsafe_path"))

        saved = root / installed.name
        self.set_installation(saved)
        status, shown, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(Path(shown["items"][0]["removal_path"]), installed)
        with patch.object(os, "startfile") as start:
            status, payload, _ = self.post("/api/open-folder", {"listing_id": FIRST})
        self.assertEqual((status, payload), (200, {"ok": True}))
        start.assert_called_once_with(str(installed), "explore")
        status, result = self.uninstall(saved)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["freed_bytes"], 21)
        self.assertFalse(installed.exists())
        self.assertTrue(root.is_dir())
        self.assertEqual((outside / "data" / "payload").read_bytes(), b"asset payload")

    def test_network_junction_target_is_rejected_before_any_descendant_probe(self):
        root = self.launcher_db.parent.parent
        target = self.root / "Local fixture target"
        (target / "Pack").mkdir(parents=True)
        fixture_junction(self, target, root)
        saved = root / "Pack"
        self.set_installation(saved)
        for link_value in (r"\\?\UNC\offline.invalid\share\VaultCache", r"\\offline.invalid\share\VaultCache"):
            with self.subTest(target=link_value), patch.object(os, "readlink", return_value=link_value), \
                    forbid_path_probes((saved, Path(link_value), Path(link_value) / "Pack"), include_parents=False), \
                    patch.object(os, "startfile") as start:
                self.assertFalse(catalog.installation_exists(str(saved)))
                status, opened, _ = self.post("/api/open-folder", {"listing_id": FIRST})
                self.assertEqual((status, opened["code"]), (409, "missing_folder"))
                status, removed = self.uninstall(saved)
                self.assertEqual((status, removed["code"]), (409, "unsafe_path"))
                start.assert_not_called()

    def test_uninstall_refuses_a_shared_installation_directory(self):
        directory, _ = self.uninstall_fixture()
        payload = storage.read_document(self.destination)
        payload["items"].append(dict(payload["items"][0], listing_id=SECOND, title="Other product",
                                     local_path=str(directory).upper()))
        payload["total_products"] = payload["indexed_products"] = 2
        storage.persist_document(self.destination, payload)
        status, result = self.uninstall(directory)
        self.assertEqual((status, result["code"]), (409, "unsafe_path"))
        self.assertTrue(directory.is_dir())

    def test_uninstall_reports_a_locked_installation_without_changes(self):
        directory, _ = self.uninstall_fixture()
        saved = self.destination.read_bytes()
        with (directory / "manifest").open("rb"), (directory / "data" / "payload").open("rb"):
            status, result = self.uninstall(directory)
        self.assertEqual((status, result["code"], result["partial"]), (500, "delete_failed", False))
        self.assertEqual(self.destination.read_bytes(), saved)
        self.assertTrue((directory / "data" / "payload").is_file())

    def test_uninstall_remeasures_remaining_bytes_after_partial_failure(self):
        directory, _ = self.uninstall_fixture()
        unlink = Path.unlink
        deleted = []

        def fail_after_one(path):
            if deleted:
                raise PermissionError("Synthetic locked file")
            unlink(path)
            deleted.append(path)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_after_one):
            status, result = self.uninstall(directory)
        self.assertEqual((status, result["code"], result["partial"]), (500, "delete_failed", True))
        remaining = sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
        item = storage.read_document(self.destination)["items"][0]
        self.assertEqual((item["local_path"], item["cache_size_bytes"], item["user_tags"]), (str(directory), remaining, ["Keep"]))
        self.assertGreater(remaining, 0)
        self.assertFalse(deleted[0].exists())

    def test_uninstall_rejects_foreign_origin_host_and_missing_content_type(self):
        directory, _ = self.uninstall_fixture()
        body = {"listing_id": FIRST, "confirm_path": str(directory)}
        self.assertEqual(self.post("/api/uninstall", body, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post("/api/uninstall", body, {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.request("POST", "/api/uninstall", json.dumps(body))[0], 400)
        self.assertTrue(directory.is_dir())

    def test_uninstall_while_syncing_preserves_tags_and_rejects_overlapping_removal(self):
        directory, _ = self.uninstall_fixture()
        clear = catalog.clear_cache_directory
        fetch_started, fetch_release = threading.Event(), threading.Event()
        delete_started, delete_release = threading.Event(), threading.Event()

        def paused_fetch(uid):
            fetch_started.set()
            if not fetch_release.wait(5):
                raise AssertionError("Enrichment test was not released")
            return {"engine_versions": ["5.8"]}

        def paused_clear(path, info):
            delete_started.set()
            if not delete_release.wait(5):
                raise AssertionError("Removal test was not released")
            return clear(path, info)

        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 1}):
            with patch("fab_library_viewer.operations.fetch_listing", side_effect=paused_fetch), patch("fab_library_viewer.operations.clear_cache_directory", side_effect=paused_clear):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    sync = executor.submit(self.post, "/api/sync", {"enrich_limit": 1})
                    try:
                        self.assertTrue(fetch_started.wait(2))
                        removal = executor.submit(self.uninstall, directory)
                        self.assertTrue(delete_started.wait(2))
                        status, result = self.uninstall(directory)
                        self.assertEqual((status, result["code"]), (409, "cache_busy"))
                        status, result, _ = self.post("/api/tags", {"listing_id": FIRST, "add": ["During removal"]})
                        self.assertEqual(status, 200, result)
                    finally:
                        delete_release.set()
                        fetch_release.set()
                    self.assertEqual(removal.result(timeout=3)[0], 200)
                    self.assertEqual(sync.result(timeout=3)[0], 200)
        item = storage.read_document(self.destination)["items"][0]
        self.assertEqual(item["local_path"], "")
        self.assertEqual(item["user_tags"], ["During removal", "Keep"])
        self.assertEqual(item["engine_versions"], ["5.8"])

    def test_uninstall_retries_after_launcher_import_finishes(self):
        directory, _ = self.uninstall_fixture()
        started, release = threading.Event(), threading.Event()

        def paused_import(*args):
            started.set()
            if not release.wait(5):
                raise AssertionError("Launcher import test was not released")
            return {"added": 0, "updated": 1}

        with patch("fab_library_viewer.operations.import_launcher", side_effect=paused_import), patch("fab_library_viewer.operations.fetch_listing", return_value={}):
            with ThreadPoolExecutor(max_workers=1) as executor:
                sync = executor.submit(self.post, "/api/sync", {"enrich_limit": 1})
                try:
                    self.assertTrue(started.wait(2))
                    status, result = self.uninstall(directory)
                    self.assertEqual((status, result["code"]), (409, "cache_busy"))
                    self.assertTrue(directory.is_dir())
                finally:
                    release.set()
                self.assertEqual(sync.result(timeout=3)[0], 200)
        self.assertEqual(self.uninstall(directory)[0], 200)

    def test_catalog_shape_and_safe_headers(self):
        status, payload, headers = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"summary", "collections", "items"})
        self.assertEqual(payload["collections"], [])
        self.assertEqual(payload["items"][0]["collections"], [])
        self.assertEqual(set(payload["summary"]), {
            "synced_at", "sync_status", "sync_notes", "total_products", "indexed_products",
            "category_counts", "fab_products", "legacy_excluded", "downloaded",
            "details_pending", "backup_count", "last_backup",
        })
        self.assertEqual(payload["summary"]["fab_products"], 1)
        self.assertEqual(payload["summary"]["legacy_excluded"], 0)
        self.assertEqual(payload["summary"]["downloaded"], 0)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(set(payload["items"][0]), set(storage.ITEM_FIELDS))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_html_policy_authorizes_exact_inline_blocks_only(self):
        script, style = b"\nvoid 0\n", b"\nbody {color: red}\n"
        body = b"<script>" + script.replace(b"\n", b"\r\n") + b"</script><style>" + style + b"</style>"
        self.index.write_bytes(body)
        status, response, headers = self.request("GET", "/")
        self.assertEqual((status, response), (200, body))
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cache-Control"], "no-store")
        policy = headers["Content-Security-Policy"].split("; ")
        for directive, data in (("script-src", script), ("style-src", style)):
            sha = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
            self.assertIn(f"{directive} 'sha256-{sha}'", policy)
        self.assertIn("img-src https://media.fab.com https://cdn1.epicgames.com", policy)
        self.assertIn("connect-src 'self'", policy)
        self.assertIn("style-src-attr 'unsafe-inline'", policy)
        for directive in ("script-src-attr", "object-src", "base-uri", "frame-ancestors", "form-action"):
            self.assertIn(f"{directive} 'none'", policy)

    def test_get_rejects_foreign_origin_or_cross_site_but_allows_navigation(self):
        for route in ("/", "/api/catalog"):
            for headers, expected in (
                ({}, 200), ({"Sec-Fetch-Site": "none"}, 200),
                ({"Origin": self.origin, "Sec-Fetch-Site": "same-origin"}, 200),
                ({"Origin": "https://example.invalid"}, 403), ({"Origin": "null"}, 403),
                ({"Sec-Fetch-Site": "cross-site"}, 403),
                ({"Origin": self.origin, "Sec-Fetch-Site": "cross-site"}, 403),
                ({"Origin": self.origin.replace("127.0.0.1", "localhost")}, 403),
            ):
                with self.subTest(route=route, headers=headers):
                    self.assertEqual(self.request("GET", route, headers=headers)[0], expected)

    def test_catalog_response_drops_invalid_thumbnails_from_raw_saved_document(self):
        data = storage.read_document(self.destination)
        data["items"][0]["thumbnail_url"] = BAD_THUMBNAIL
        self.destination.write_text(json.dumps(data), encoding="utf-8")
        status, payload, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(payload["items"][0]["thumbnail_url"], "")
        self.assertEqual(storage.read_document(self.destination)["items"][0]["thumbnail_url"], BAD_THUMBNAIL)
        storage.persist_document(self.destination, data)
        self.assertEqual(storage.read_document(self.destination)["items"][0]["thumbnail_url"], "")

    def test_http_errors_do_not_expose_catalog_paths_or_nested_failure_paths(self):
        original = self.destination.read_bytes()
        private_path = str(self.root / "local-private-data.txt")
        self.destination.write_text("not JSON", encoding="utf-8")
        status, payload, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 500)
        self.assertNotIn(str(self.destination), payload["error"])
        self.destination.write_bytes(original)
        with patch.object(catalog, "uninstall_catalog_item", return_value=(
            500, {"error": f"Cannot remove {private_path}", "code": "delete_failed", "partial": True}
        )):
            status, result, _ = self.post("/api/uninstall", {"listing_id": FIRST})
        self.assertEqual((status, result["code"], result["partial"]), (500, "delete_failed", True))
        self.assertNotIn(private_path, result["error"])
        failures = {"succeeded": 0, "failed": 1, "errors": [{"listing_id": FIRST, "reason": f"Network error: {private_path}"}],
                    "stopped": f"Two consecutive failures with the same cause: Network error: {private_path}", "remaining": 1}
        with patch.object(catalog, "import_launcher", return_value={}), patch.object(catalog, "enrich_catalog", return_value=failures):
            status, result, _ = self.post("/api/sync", {})
        self.assertEqual(status, 200)
        self.assertEqual(result["enriched"]["errors"][0]["reason"], "Network error")
        self.assertEqual(result["enriched"]["stopped"], "Two consecutive failures with the same cause: Network error")

    @unittest.skipUnless(os.name == "nt", "Windows local-drive policy")
    def test_legacy_items_have_default_details_and_notes_without_rewriting_source(self):
        document = storage.read_document(self.destination)
        for key in storage.DETAIL_DEFAULTS:
            document["items"][0].pop(key)
        self.destination.write_text(json.dumps(document), encoding="utf-8")
        raw = self.destination.read_bytes()
        storage.ensure_catalog(document)
        status, result, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual({key: result["items"][0][key] for key in storage.DETAIL_DEFAULTS}, storage.DETAIL_DEFAULTS)
        self.assertEqual(self.destination.read_bytes(), raw)
        for key, value in {
            "description": [], "media_urls": ["a", 1], "licenses": "Personal", "published_at": 7,
            "rating_average": True, "rating_count": 3.0, "is_ai_generated": 1, "details_at": False, "user_note": {},
        }.items():
            with self.subTest(key=key):
                invalid = {**document, "items": [{**document["items"][0], key: value}]}
                self.assertTrue(any(key in issue for issue in storage.catalog_issues(invalid)))
                with self.assertRaisesRegex(storage.CatalogError, key):
                    storage.project_catalog(invalid)

    def test_gallery_is_filtered_when_reading_and_saving_catalog(self):
        document = storage.read_document(self.destination)
        allowed = ["https://media.fab.com/gallery.png", "https://cdn1.epicgames.com:443/gallery.jpg"]
        document["items"][0].update(media_urls=["https://untrusted.invalid/a", *allowed, "http://media.fab.com/x"],
                                    description="Text <b>only</b>")
        self.destination.write_text(json.dumps(document), encoding="utf-8")
        status, result, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(result["items"][0]["media_urls"], allowed)
        self.assertEqual(result["items"][0]["description"], "Text only")
        storage.persist_document(self.destination, document)
        self.assertEqual(storage.read_document(self.destination)["items"][0]["media_urls"], allowed)

    def test_note_saves_and_clears_and_item_responses_include_private_state(self):
        text = "첫 줄\n" + "가" * 496
        status, result, _ = self.post("/api/note", {"listing_id": FIRST, "note": f"  {text}  "})
        self.assertEqual(status, 200, result)
        self.assertEqual(set(result["item"]), set(storage.ITEM_FIELDS))
        self.assertEqual(result["item"]["user_note"], text)
        status, result, _ = self.post("/api/tags", {"listing_id": FIRST, "add": ["Tag"]})
        self.assertEqual(status, 200)
        self.assertEqual(result["item"]["user_note"], text)
        self.assertEqual(self.post("/api/collections", {"action": "create", "name": "Notes"})[0], 200)
        status, result, _ = self.post("/api/collections/items", {"name": "Notes", "add": [FIRST]})
        self.assertEqual(status, 200)
        self.assertEqual(result["items"][0]["user_note"], text)
        status, result, _ = self.post("/api/note", {"listing_id": FIRST, "note": " \n "})
        self.assertEqual(status, 200)
        self.assertEqual(result["item"]["user_note"], "")
        self.assertEqual(result["item"]["user_tags"], ["Tag"])
        self.assertEqual(result["item"]["collections"], ["Notes"])
        self.assertEqual(storage.read_document(self.destination)["items"][0]["user_note"], "")

    def test_note_rejects_bad_input_and_uses_existing_request_guards(self):
        original = self.destination.read_bytes()
        for invalid in (None, 123, "a" * 501, "\tbad", "bad\r\n", "bad\x00", "\x85bad", "\ud800"):
            with self.subTest(invalid=invalid):
                status, result, _ = self.post("/api/note", {"listing_id": FIRST, "note": invalid})
                self.assertEqual((status, result["code"]), (400, "invalid_note"))
        for uid, expected in (("bad-id", 400), (UNOWNED, 404)):
            self.assertEqual(self.post("/api/note", {"listing_id": uid, "note": "text"})[0], expected)
        for headers in ({"Host": "foreign.invalid"}, {"Origin": "https://foreign.invalid"}):
            self.assertEqual(self.post("/api/note", {"listing_id": FIRST, "note": "text"}, headers)[0], 403)
        self.assertEqual(self.request("POST", "/api/note", b"{}")[0], 400)
        self.assertEqual(self.post("/api/note", {"listing_id": FIRST, "note": "x" * server.MAX_REQUEST_BYTES})[0], 400)
        self.assertEqual(self.destination.read_bytes(), original)

    def test_open_and_removal_reject_nonlocal_saved_paths_before_any_probe(self):
        for location in NONLOCAL_PATHS:
            with self.subTest(location=location):
                data = storage.read_document(self.destination)
                data["items"][0].update(local_path=location, cache_size_bytes=77)
                storage.persist_document(self.destination, data)
                with forbid_path_probes((location,)), patch.object(os, "startfile") as start:
                    status, opened, _ = self.post("/api/open-folder", {"listing_id": FIRST})
                    self.assertEqual((status, opened["code"]), (409, "missing_folder"))
                    status, removed, _ = self.post("/api/uninstall", {"listing_id": FIRST, "confirm_path": location})
                    self.assertEqual((status, removed["code"]), (409, "unsafe_path"))
                    start.assert_not_called()

    def test_removal_does_not_probe_an_unrelated_nonlocal_installation(self):
        directory, _ = self.uninstall_fixture()
        data = storage.read_document(self.destination)
        invalid = NONLOCAL_PATHS[0]
        data["items"].append({"title": "Unrelated", "listing_id": SECOND, "ownership_status": "confirmed",
                              "local_path": invalid, "cache_size_bytes": 100})
        storage.persist_document(self.destination, data)
        with forbid_path_probes((invalid,)):
            status, result = self.uninstall(directory)
        self.assertEqual(status, 200, result)
        self.assertFalse(directory.exists())

    def test_collection_actions_preserve_order_and_update_all_memberships(self):
        saved = storage.read_document(self.destination)
        saved["items"][0]["user_tags"] = ["Private"]
        saved["items"].append(dict(saved["items"][0], listing_id=SECOND, title="Second product",
                                   listing_url=f"https://www.fab.com/listings/{SECOND}"))
        saved["indexed_products"] = saved["total_products"] = 2
        storage.persist_document(self.destination, saved)
        path = "/api/collections"
        for name, order in (("  모음  ", ["모음"]), ("Empty", ["모음", "Empty"])):
            status, result, _ = self.post(path, {"action": "create", "name": name})
            self.assertEqual((status, result), (200, {"collections": order, "changed_items": 0}))
        status, result, _ = self.post(path, {"action": "reorder", "names": [" empty ", "모음"]})
        self.assertEqual((status, result), (200, {"collections": ["Empty", "모음"], "changed_items": 0}))
        self.assertEqual(self.post("/api/collections/items", {"name": "모음", "add": [FIRST, SECOND]})[0], 200)
        status, result, _ = self.post(path, {"action": "rename", "name": "모음", "new_name": " Project "})
        self.assertEqual((status, result), (200, {"collections": ["Empty", "Project"], "changed_items": 2}))
        snapshot = self.request("GET", "/api/catalog")[1]
        self.assertEqual(snapshot["collections"], ["Empty", "Project"])
        self.assertEqual([item["collections"] for item in snapshot["items"]], [["Project"], ["Project"]])
        status, result, _ = self.post(path, {"action": "rename", "name": "Project", "new_name": "PROJECT"})
        self.assertEqual((status, result), (200, {"collections": ["Empty", "PROJECT"], "changed_items": 2}))
        status, result, _ = self.post(path, {"action": "delete", "name": " project "})
        self.assertEqual((status, result), (200, {"collections": ["Empty"], "changed_items": 2}))
        snapshot = self.request("GET", "/api/catalog")[1]
        self.assertEqual(snapshot["collections"], ["Empty"])
        self.assertEqual(snapshot["items"], saved["items"])

    def test_collection_actions_report_errors_without_writing(self):
        path = "/api/collections"
        self.assertEqual(self.post(path, {"action": "create", "name": "Straße"})[0], 200)
        self.assertEqual(self.post(path, {"action": "create", "name": "Other"})[0], 200)
        saved = self.destination.read_bytes()
        cases = [
            ({"action": "create", "name": " STRASSE "}, 409, "exists"),
            ({"action": "create", "name": "  "}, 400, "invalid_name"),
            ({"action": "create", "name": "x" * (catalog.MAX_COLLECTION_NAME_LENGTH + 1)}, 400, "invalid_name"),
            ({"action": "create", "name": "An\nother"}, 400, "invalid_name"),
            ({"action": "create", "name": "\ud800"}, 400, "invalid_name"),
            ({"action": "rename", "name": "Straße", "new_name": " OTHER "}, 409, "exists"),
            ({"action": "rename", "name": "Other", "new_name": ""}, 400, "invalid_name"),
            ({"action": "rename", "name": "Missing", "new_name": "New"}, 404, "not_found"),
            ({"action": "delete", "name": "Missing"}, 404, "not_found"),
            ({"action": "reorder", "names": ["Other"]}, 400, "invalid_order"),
            ({"action": "reorder", "names": ["Other", "Missing"]}, 400, "invalid_order"),
            ({"action": "reorder", "names": ["Other", " other "]}, 400, "invalid_order"),
            ({"action": "unknown"}, 400, "invalid_action"),
        ]
        for body, expected_status, code in cases:
            with self.subTest(body=body):
                status, result, _ = self.post(path, body)
                self.assertEqual((status, result.get("code")), (expected_status, code), result)
                self.assertEqual(self.destination.read_bytes(), saved)

    def test_collection_items_add_remove_and_skip_missing_id(self):
        saved = storage.read_document(self.destination)
        saved["items"].append(dict(saved["items"][0], listing_id="", title="Legacy", publisher="Studio", category="Props"))
        saved["indexed_products"] = saved["total_products"] = 2
        storage.persist_document(self.destination, saved)
        self.post("/api/collections", {"action": "create", "name": "Projects"})
        path = "/api/collections/items"
        status, result, _ = self.post(path, {"name": " projects ", "add": [FIRST.upper(), FIRST, UNOWNED]})
        self.assertEqual(status, 200)
        self.assertEqual(result["collections"], ["Projects"])
        self.assertEqual([item["collections"] for item in result["items"]], [["Projects"]])
        self.assertEqual(result["skipped"], [UNOWNED])
        self.assertEqual(self.request("GET", "/api/catalog")[1]["items"][1]["collections"], [])
        status, result, _ = self.post(path, {"name": "Projects", "add": [FIRST], "remove": [FIRST, UNOWNED, SECOND, UNOWNED]})
        self.assertEqual(status, 200)
        self.assertEqual([item["collections"] for item in result["items"]], [[]])
        self.assertEqual(result["skipped"], [UNOWNED, SECOND])
        before = self.destination.read_bytes()
        status, result, _ = self.post(path, {"name": "Projects"})
        self.assertEqual((status, result), (200, {"collections": ["Projects"], "items": [], "skipped": []}))
        for body, expected_status, code in (
            ({"name": "Projects", "add": [""]}, 400, "invalid_ids"),
            ({"name": "Projects", "remove": FIRST}, 400, "invalid_ids"),
            ({"name": " "}, 400, "invalid_name"),
            ({"name": "Missing", "add": [FIRST]}, 404, "not_found"),
        ):
            status, result, _ = self.post(path, body)
            self.assertEqual((status, result.get("code")), (expected_status, code))
        self.assertEqual(self.destination.read_bytes(), before)

    def test_collection_requests_enforce_limits_and_viewer_guards(self):
        saved = storage.read_document(self.destination)
        saved["collections"] = [str(index) for index in range(catalog.MAX_COLLECTIONS)]
        storage.persist_document(self.destination, saved)
        before = self.destination.read_bytes()
        create = {"action": "create", "name": "Over limit"}
        add = {"name": "0", "add": [FIRST]}
        control = "/api/collections"
        membership = "/api/collections/items"
        status, result, _ = self.post(control, create)
        self.assertEqual((status, result.get("code")), (400, "limit_reached"))
        status, result, _ = self.post(membership, {**add, "add": [FIRST] * (catalog.MAX_COLLECTION_ITEM_IDS + 1)})
        self.assertEqual((status, result.get("code")), (400, "invalid_ids"))
        for path, body in ((control, create), (membership, add)):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, body, {"Origin": "https://evil.example"})[0], 403)
                self.assertEqual(self.post(path, body, {"Host": "evil.example"})[0], 403)
                self.assertEqual(self.request("POST", path, json.dumps(body))[0], 400)
                status, result, _ = self.request("POST", path, b" " * (server.MAX_REQUEST_BYTES + 1), {"Content-Type": "application/json"})
                self.assertEqual((status, result.get("code")), (400, "too_large"))
        self.assertEqual(self.destination.read_bytes(), before)

    def test_tag_add_remove_persist_and_omitted_operations_are_allowed(self):
        status, payload, _ = self.post("/api/tags", {"listing_id": FIRST, "add": ["  Stylized  "]}, {"Origin": self.origin})
        self.assertEqual(status, 200)
        self.assertEqual(payload["item"]["user_tags"], ["Stylized"])
        self.assertEqual(storage.read_document(self.destination)["items"][0]["user_tags"], ["Stylized"])
        status, payload, _ = self.post("/api/tags", {"listing_id": FIRST, "remove": ["stylized"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["item"]["user_tags"], [])
        self.assertEqual(storage.read_document(self.destination)["items"][0]["user_tags"], [])
        original = self.destination.read_bytes()
        self.assertEqual(self.post("/api/tags", {"listing_id": FIRST})[0], 200)
        self.assertEqual(self.destination.read_bytes(), original)

    def test_open_folder_uses_saved_directory_and_ignores_request_path(self):
        directory = self.root / "설치된 에셋 폴더"
        directory.mkdir()
        payload = storage.read_document(self.destination)
        payload["items"][0]["local_path"] = str(directory)
        storage.persist_document(self.destination, payload)
        before = self.destination.read_bytes()
        with patch("fab_library_viewer.operations.sys.platform", "win32"), patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
            status, result, _ = self.post("/api/open-folder", {"listing_id": FIRST,
                                         "path": "C:/Ignored/other.exe", "local_path": "C:/Ignored/other.exe"})
        self.assertEqual((status, result), (200, {"ok": True}))
        opener.assert_called_once_with(str(directory), "explore")
        self.assertEqual(self.destination.read_bytes(), before)

    def test_open_folder_not_installed_does_not_open_anything(self):
        with patch("fab_library_viewer.operations.sys.platform", "win32"), patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
            status, result, _ = self.post("/api/open-folder", {"listing_id": FIRST})
        self.assertEqual(status, 409)
        self.assertEqual(result["code"], "not_installed")
        opener.assert_not_called()

    def test_open_folder_missing_path_or_file_never_launches_a_file(self):
        document = self.root / "installed.exe"
        document.write_text("Synthetic file, never execute.", encoding="utf-8")
        for path in (self.root / "missing folder", document):
            with self.subTest(path=path.name):
                payload = storage.read_document(self.destination)
                payload["items"][0]["local_path"] = str(path)
                storage.persist_document(self.destination, payload)
                before = self.destination.read_bytes()
                with patch("fab_library_viewer.operations.sys.platform", "win32"), patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
                    status, result, _ = self.post("/api/open-folder", {"listing_id": FIRST})
                self.assertEqual(status, 409)
                self.assertEqual(result["code"], "missing_folder")
                opener.assert_not_called()
                self.assertEqual(self.destination.read_bytes(), before)

    def test_open_folder_missing_listing_and_invalid_ids_do_not_open(self):
        with patch("fab_library_viewer.operations.sys.platform", "win32"), patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
            self.assertEqual(self.post("/api/open-folder", {"listing_id": SECOND})[0], 404)
            for body in ({}, {"listing_id": "invalid"}, {"listing_id": []}):
                self.assertEqual(self.post("/api/open-folder", body)[0], 400)
        opener.assert_not_called()

    def test_open_folder_rejects_foreign_origin_host_and_missing_content_type(self):
        with patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
            body = {"listing_id": FIRST}
            self.assertEqual(self.post("/api/open-folder", body, {"Origin": "https://evil.example"})[0], 403)
            self.assertEqual(self.post("/api/open-folder", body, {"Host": "evil.example"})[0], 403)
            self.assertEqual(self.request("POST", "/api/open-folder", json.dumps(body))[0], 400)
        opener.assert_not_called()

    def test_open_folder_unsupported_platform(self):
        directory = self.root / "installed folder"
        directory.mkdir()
        payload = storage.read_document(self.destination)
        payload["items"][0]["local_path"] = str(directory)
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.sys.platform", "linux"), patch("fab_library_viewer.operations.os.startfile", create=True) as opener:
            status, result, _ = self.post("/api/open-folder", {"listing_id": FIRST})
        self.assertEqual(status, 501)
        self.assertEqual(result["code"], "unsupported")
        opener.assert_not_called()

    def test_open_folder_disappearing_before_explorer_is_missing_folder(self):
        directory = self.root / "temporary installed folder"
        directory.mkdir()
        payload = storage.read_document(self.destination)
        payload["items"][0]["local_path"] = str(directory)
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.sys.platform", "win32"), patch("fab_library_viewer.operations.os.startfile", side_effect=FileNotFoundError, create=True) as opener:
            status, result, _ = self.post("/api/open-folder", {"listing_id": FIRST})
        self.assertEqual(status, 409)
        self.assertEqual(result["code"], "missing_folder")
        opener.assert_called_once_with(str(directory), "explore")

    def test_unicode_title_survives_api_json_response(self):
        title = "Synthetic \u2013 \u2014 Caf\u00e9 \U0001f41f ?"
        payload = storage.read_document(self.destination)
        payload["items"][0]["title"] = title
        storage.persist_document(self.destination, payload)
        status, result, _ = self.request("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(result["items"][0]["title"], title)

    def test_unknown_listing_returns_404_and_server_remains_available(self):
        status, payload, _ = self.post("/api/tags", {"listing_id": UNOWNED, "add": ["Fantasy"]})
        self.assertEqual(status, 404)
        self.assertIn("Listing not found", payload["error"])
        self.assertEqual(self.request("GET", "/api/catalog")[0], 200)

    def test_bad_hosts_and_cross_site_origins_are_rejected(self):
        for host in ("evil.example", f"127.0.0.1:{self.server.server_port + 1}", f"127.0.0.1.evil:{self.server.server_port}"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/api/catalog", headers={"Host": host})[0], 403)
        self.assertEqual(self.request("GET", "/api/catalog", headers={"Host": f"localhost:{self.server.server_port}"})[0], 200)
        original = self.destination.read_bytes()
        for origin in ("https://evil.example", "null", self.origin + ".evil", self.origin.replace("http:", "https:")):
            with self.subTest(origin=origin):
                self.assertEqual(self.post("/api/tags", {"listing_id": FIRST, "add": ["Blocked"]}, {"Origin": origin})[0], 403)
        self.assertEqual(self.destination.read_bytes(), original)

    def test_missing_content_type_and_non_json_body_are_rejected(self):
        self.assertEqual(self.request("POST", "/api/sync", b"{}")[0], 400)
        self.assertEqual(self.request("POST", "/api/sync", b"{}", {"Content-Type": "text/plain"})[0], 400)
        for body in (b"{", b"\xff", b"[]"):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/api/tags", body, {"Content-Type": "application/json"})[0], 400)

    def test_socket_shutdown_sends_fin_before_bounded_discard(self):
        peer = Mock()
        received = 0

        def receive(size):
            nonlocal received
            received += size
            self.assertLessEqual(received, server.CONNECTION_DRAIN_BYTES)
            return b"x" * size

        peer.recv.side_effect = receive
        with patch.object(server, "monotonic", return_value=0):
            self.server.shutdown_request(peer)
        self.assertEqual(peer.method_calls[0], call.shutdown(socket.SHUT_WR))
        self.assertEqual(received, server.CONNECTION_DRAIN_BYTES)
        peer.close.assert_called_once_with()

    def test_socket_shutdown_deadline_does_not_restart_when_bytes_arrive(self):
        peer = Mock()
        peer.recv.return_value = b"x"
        budget = server.CONNECTION_DRAIN_SECONDS
        with patch.object(server, "monotonic", side_effect=(0, 0, budget / 2, budget)):
            self.server.shutdown_request(peer)
        self.assertEqual(peer.settimeout.call_args_list, [call(budget), call(budget / 2)])
        self.assertEqual(peer.recv.call_count, 2)
        peer.close.assert_called_once_with()

    def test_request_size_and_tag_validation_leave_file_unchanged(self):
        original = self.destination.read_bytes()
        self.assertEqual(self.request("POST", "/api/tags", b"", {
            "Content-Type": "application/json", "Content-Length": str(server.MAX_REQUEST_BYTES + 1),
        })[0], 400)
        for headers in ({"Content-Length": "-1"}, {"Content-Length": "invalid"},
                        {"Transfer-Encoding": "chunked"}, {"Content-Encoding": "gzip"}):
            self.assertEqual(self.request("POST", "/api/tags", b"", {"Content-Type": "application/json", **headers})[0], 400)
        for body in ({}, {"listing_id": "invalid"}, {"listing_id": FIRST, "add": "Fantasy"},
                     {"listing_id": FIRST, "add": [" "]}, {"listing_id": FIRST, "remove": [17]},
                     {"listing_id": FIRST, "add": ["x" * (catalog.MAX_TAG_LENGTH + 1)]}):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/tags", body)[0], 400)
        self.assertEqual(self.destination.read_bytes(), original)

    def test_duplicate_security_headers_are_rejected(self):
        for name, values, expected in (
            ("Host", [self.host, self.host], 403),
            ("Origin", [self.origin, self.origin], 403),
            ("Content-Length", ["0", "0"], 400),
            ("Content-Type", ["application/json", "application/json"], 400),
        ):
            with self.subTest(name=name):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
                try:
                    connection.putrequest("POST", "/api/tags", skip_host=True)
                    headers = {"Host": self.host, "Content-Type": "application/json", "Content-Length": "0"}
                    for key, value in headers.items():
                        if key != name:
                            connection.putheader(key, value)
                    for value in values:
                        connection.putheader(name, value)
                    connection.endheaders()
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    self.assertIn("error", json.loads(response.read()))
                finally:
                    connection.close()

    def test_index_only_and_missing_file_error(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Synthetic Viewer", body)
        for path in ("/scripts/catalog.py", "/../catalog.json", "/%2e%2e/catalog.json", "/unknown"):
            self.assertEqual(self.request("GET", path)[0], 404)
        self.index.unlink()
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 404)
        self.assertIn("viewer/index.html", body["error"])

    def test_unsupported_method_returns_json_without_cors(self):
        status, payload, headers = self.request("OPTIONS", "/api/sync")
        self.assertEqual(status, 501)
        self.assertIn("error", payload)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_concurrent_tag_requests_preserve_every_change(self):
        names = [f"Concurrent-{index}" for index in range(8)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda name: self.post("/api/tags", {"listing_id": FIRST, "add": [name]}), names))
        self.assertTrue(all(result[0] == 200 for result in results))
        self.assertEqual(storage.read_document(self.destination)["items"][0]["user_tags"], names)

    def test_manual_import_fills_fields_and_preserves_private_state(self):
        payload = storage.read_document(self.destination)
        seed_collections(payload)
        payload["items"][0].update(user_tags=["Keep"], local_path="C:/Synthetic/Keep", cache_size_bytes=123,
                                   ownership_status="confirmed", enrich_note="Mature content hidden for user",
                                   user_note="Private note")
        storage.persist_document(self.destination, payload)
        listing, formats, groups = manual_sources()
        listing.update(
            isAiGenerated=True, ratings={"averageRating": 4.2, "total": 6},
            medias=[{"images": [{"width": 640, "url": "https://media.fab.com/preview.png"}]}],
            licenses=[{"name": "Personal"}], publishedAt="2026-01-01T00:00:00Z",
        )
        with patch("fab_library_viewer.operations.get_tag_groups", return_value=groups):
            status, result, _ = self.post("/api/enrich-manual", {"listing_id": FIRST,
                                        "listing_json": json.dumps(listing), "formats_json": json.dumps(formats)})
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"item"})
        item = result["item"]
        for field, value in {"publisher": "Manual Studio", "category": "Environment", "engine_versions": ["5.8"],
                             "style_tags": ["Fantasy"], "feature_tags": ["Rigged"], "target_platforms": ["Windows"],
                             "asset_formats": ["unreal-engine"], "listing_type": "3d-model", "distribution_method": "asset_pack"}.items():
            self.assertEqual(item[field], value)
        for field in ("user_tags", "user_note", "collections", "local_path", "cache_size_bytes", "ownership_status"):
            self.assertEqual(item[field], payload["items"][0][field])
        self.assertEqual(item["enrich_note"], "")
        self.assertTrue(item["enriched_at"])
        self.assertEqual(storage.read_document(self.destination)["items"][0], item)
        self.assertEqual(storage.read_document(self.destination)["collections"], ["Projects", "Empty"])
        self.assertNotIn("synthetic-do-not-store", self.destination.read_text(encoding="utf-8"))
        self.assertEqual(item["description"], "Synthetic & useful\nSecond paragraph")
        self.assertEqual(item["media_urls"], ["https://media.fab.com/preview.png"])
        self.assertEqual(item["licenses"], ["Personal"])
        self.assertEqual(item["published_at"], "2026-01-01T00:00:00Z")
        self.assertEqual((item["rating_average"], item["rating_count"], item["is_ai_generated"]), (4.2, 6, True))
        self.assertTrue(item["details_at"])
        self.assertEqual(self.request("GET", "/api/catalog")[1]["items"][0], item)

    def test_manual_without_formats_or_tag_groups_still_fills_other_fields(self):
        payload = storage.read_document(self.destination)
        payload["items"][0].update(engine_versions=["5.4"], target_platforms=["Mac"], distribution_method="complete_project")
        storage.persist_document(self.destination, payload)
        listing, _, _ = manual_sources()
        for blank in (None, ""):
            with self.subTest(formats=blank):
                request = {"listing_id": FIRST, "listing_json": json.dumps(listing)}
                if blank is not None:
                    request["formats_json"] = blank
                with patch("fab_library_viewer.operations.get_tag_groups", return_value=catalog.FabListingError("Synthetic failure")):
                    status, result, _ = self.post("/api/enrich-manual", request)
                self.assertEqual(status, 200)
                self.assertEqual(result["item"]["publisher"], "Manual Studio")
                self.assertEqual(result["item"]["style_tags"], [])
                self.assertEqual(result["item"]["engine_versions"], ["5.4"])
                self.assertEqual(result["item"]["target_platforms"], ["Mac"])
                self.assertEqual(result["item"]["distribution_method"], "complete_project")

    def test_manual_error_codes_and_missing_listing_leave_file_unchanged(self):
        listing, _, _ = manual_sources()
        original = self.destination.read_bytes()
        cases = [
            ("not_json", "<html>not JSON</html>", ""),
            ("wrong_listing", json.dumps(dict(listing, uid=SECOND)), ""),
            ("refused", '{"detail":"Mature content hidden for user"}', ""),
            ("unexpected_shape", "[]", ""),
            ("unexpected_shape", json.dumps({"uid": FIRST}), ""),
            ("unexpected_shape", json.dumps(dict(listing, user=["wrong shape"])), ""),
            ("unexpected_shape", json.dumps(dict(listing, listingType="\ud800")), ""),
            ("too_large", " " * (catalog.MAX_PASTED_JSON_BYTES + 1), ""),
            ("too_large", json.dumps(dict(listing, tags=[{}] * (catalog.MAX_METADATA_LIST + 1))), ""),
            ("too_large", json.dumps(dict(listing, user={"sellerName": "x" * (catalog.MAX_METADATA_STRING + 1)})), ""),
            ("too_large", json.dumps(dict(listing, description="x" * (catalog.MAX_SOURCE_STRING + 1))), ""),
            ("too_large", '{"ignored":' + '[' * 35 + '0' + ']' * 35 + '}', ""),
            ("not_json", json.dumps(listing), "<html>wrong format</html>"),
            ("refused", json.dumps(listing), '{"detail":"Mature content hidden for user"}'),
            ("unexpected_shape", json.dumps(listing), "{}"),
            ("too_large", json.dumps(listing), json.dumps({"assetFormatType": {"code": "unreal-engine"}, "techDetails": {},
              "versions": [{"engineVersions": ["UE_" + "5" * catalog.MAX_METADATA_STRING + ".8"]}]})),
        ]
        for code, source, formats in cases:
            with self.subTest(code=code, length=len(source)):
                status, error, _ = self.post("/api/enrich-manual", {"listing_id": FIRST, "listing_json": source, "formats_json": formats})
                self.assertEqual(status, 400)
                self.assertEqual(error["code"], code)
                self.assertTrue(error["error"])
                self.assertEqual(self.destination.read_bytes(), original)
        status, _, _ = self.post("/api/enrich-manual", {"listing_id": SECOND, "listing_json": json.dumps(manual_sources(SECOND)[0])})
        self.assertEqual(status, 404)
        status, error, _ = self.request("POST", "/api/enrich-manual", b"{", {"Content-Type": "application/json"})
        self.assertEqual((status, error["code"]), (400, "not_json"))

    def test_manual_size_origin_content_type_and_dangerous_urls(self):
        listing, _, _ = manual_sources()
        request = {"listing_id": FIRST, "listing_json": json.dumps(listing)}
        self.assertEqual(self.post("/api/enrich-manual", request, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post("/api/enrich-manual", request, {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.request("POST", "/api/enrich-manual", json.dumps(request))[0], 400)
        status, error, _ = self.request("POST", "/api/enrich-manual", b"", {
            "Content-Type": "application/json", "Content-Length": str(catalog.MAX_MANUAL_REQUEST_BYTES + 1)})
        self.assertEqual((status, error["code"]), (400, "too_large"))
        for url in ("javascript:alert(1)", "data:text/html,x", "http://media.fab.com/x", BAD_THUMBNAIL,
                    "https://evil.example@media.fab.com/x", "https://localhost/x", "https://media.fab.com:444/x",
                    "https://media.fab.com\\@example.invalid/x"):
            with self.subTest(url=url), patch.object(catalog, "get_tag_groups", return_value={}):
                source = dict(listing, thumbnails=[{"mediaUrl": url}])
                status, result, _ = self.post("/api/enrich-manual", {"listing_id": FIRST, "listing_json": json.dumps(source)})
                self.assertEqual(status, 200)
                self.assertEqual(result["item"]["thumbnail_url"], "")
                self.assertEqual(storage.read_document(self.destination)["items"][0]["thumbnail_url"], "")
        source = dict(listing, listing_url="javascript:alert(1)", thumbnail_url="https://evil.example/x")
        with patch("fab_library_viewer.operations.get_tag_groups", return_value={}):
            status, result, _ = self.post("/api/enrich-manual", {"listing_id": FIRST, "listing_json": json.dumps(source)})
        self.assertEqual(status, 200)
        self.assertEqual(result["item"]["listing_url"], f"https://www.fab.com/listings/{FIRST}")
        self.assertEqual(result["item"]["thumbnail_url"], listing["thumbnails"][0]["mediaUrl"])

    def test_manual_group_wait_does_not_block_tags_and_preserves_latest_edits(self):
        listing, _, groups = manual_sources()
        started, resume = threading.Event(), threading.Event()
        def slow_groups():
            started.set()
            self.assertTrue(resume.wait(timeout=5))
            return groups
        with patch("fab_library_viewer.operations.get_tag_groups", side_effect=slow_groups):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.post, "/api/enrich-manual", {"listing_id": FIRST, "listing_json": json.dumps(listing)})
                try:
                    self.assertTrue(started.wait(timeout=5))
                    self.assertEqual(self.post("/api/tags", {"listing_id": FIRST, "add": ["While waiting"]})[0], 200)
                    self.assertEqual(self.post("/api/collections", {"action": "create", "name": "During manual enrichment"})[0], 200)
                    self.assertEqual(self.post("/api/collections/items", {"name": "During manual enrichment", "add": [FIRST]})[0], 200)
                    self.assertEqual(self.request("GET", "/api/catalog")[0], 200)
                finally:
                    resume.set()
                status, result, _ = future.result(timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(result["item"]["user_tags"], ["While waiting"])
        self.assertEqual(result["item"]["collections"], ["During manual enrichment"])
        self.assertEqual(storage.read_document(self.destination)["collections"], ["During manual enrichment"])
        self.assertEqual(storage.read_document(self.destination)["items"][0]["user_tags"], ["While waiting"])

    def test_manual_import_during_sync_survives_a_late_public_refusal(self):
        listing, formats, groups = manual_sources()
        started, resume = threading.Event(), threading.Event()
        def slow_fetch(uid):
            started.set()
            self.assertTrue(resume.wait(timeout=5))
            raise catalog.FabListingError("HTTP 403", rejection="Mature content hidden for user")
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 1}), \
             patch("fab_library_viewer.operations.fetch_listing", side_effect=slow_fetch), patch("fab_library_viewer.operations.get_tag_groups", return_value=groups):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.post, "/api/sync", {})
                try:
                    self.assertTrue(started.wait(timeout=5))
                    self.assertEqual(self.post("/api/tags", {"listing_id": FIRST, "add": ["Keep"]})[0], 200)
                    status, _, _ = self.post("/api/enrich-manual", {"listing_id": FIRST,
                                           "listing_json": json.dumps(listing), "formats_json": json.dumps(formats)})
                    self.assertEqual(status, 200)
                finally:
                    resume.set()
                self.assertEqual(future.result(timeout=5)[0], 200)
        item = storage.read_document(self.destination)["items"][0]
        self.assertEqual(item["enrich_note"], "")
        self.assertEqual(item["engine_versions"], ["5.8"])
        self.assertEqual(item["user_tags"], ["Keep"])

    def test_sync_contract_and_partial_enrichment_failure(self):
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 1}) as imported:
            with patch("fab_library_viewer.operations.enrich_catalog", return_value={"succeeded": 0, "failed": 1,
                      "errors": [{"listing_id": FIRST, "title": "Synthetic Forest", "reason": "Synthetic failure"}],
                      "stopped": "", "remaining": 1}) as enriched:
                status, payload, _ = self.post("/api/sync", {})
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"imported", "enriched", "remaining", "summary", "backup"})
        self.assertEqual(payload["imported"], {"added": 0, "updated": 1})
        self.assertEqual(payload["enriched"]["errors"][0], {"listing_id": FIRST, "title": "Synthetic Forest", "reason": "Synthetic failure"})
        self.assertEqual(payload["enriched"]["failed"], 1)
        self.assertEqual(payload["enriched"]["stopped"], "")
        self.assertEqual(payload["remaining"], 1)
        self.assertNotIn("catalog", payload["summary"])
        imported.assert_called_once_with(self.destination, catalog.DEFAULT_LAUNCHER_DB, catalog.DEFAULT_CATALOG_CACHE)
        self.assertEqual(enriched.call_args.args, (self.destination,))
        self.assertEqual(enriched.call_args.kwargs["limit"], server.DEFAULT_ENRICH_LIMIT)
        self.assertEqual(self.request("GET", "/api/catalog")[0], 200)

    def test_sync_retries_prior_failures_and_records_five_not_found_results(self):
        payload = storage.read_document(self.destination)
        payload["items"] = [dict(payload["items"][0], listing_id=f"{index:08x}-1111-4111-8111-111111111111",
                                 title=f"Synthetic prior failure {index}", enriched_at="", enrich_note="") for index in range(1, 7)]
        payload["total_products"] = payload["indexed_products"] = 6
        storage.persist_document(self.destination, payload)
        not_found = catalog.FabListingError("HTTP 404", rejection="HTTP 404")
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 6}):
            with patch("fab_library_viewer.operations.fetch_listing", side_effect=[not_found] * 5 + [{}]) as fetch:
                status, result, _ = self.post("/api/sync", {})
                self.assertEqual(status, 200)
                self.assertEqual(result["enriched"]["failed"], 5)
                self.assertEqual(result["enriched"]["succeeded"], 1)
                self.assertEqual(result["enriched"]["stopped"], "")
                self.assertEqual(result["remaining"], 0)
                self.assertEqual(fetch.call_count, 6)
                self.post("/api/sync", {})
                self.assertEqual(fetch.call_count, 6)
        self.assertEqual([item["enrich_note"] for item in storage.read_document(self.destination)["items"]], ["HTTP 404"] * 5 + [""])

    def test_sync_product_rejections_do_not_stop_or_leave_remaining_work(self):
        payload = storage.read_document(self.destination)
        payload["items"].append(dict(payload["items"][0], listing_id=SECOND, title="Second Product"))
        payload["indexed_products"] = payload["total_products"] = 2
        storage.persist_document(self.destination, payload)
        detail = "Mature content hidden for user"
        refusal = catalog.FabListingError(f"HTTP 403 Forbidden: {detail}", reason="HTTP 403", rejection=detail)
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 2}):
            with patch("fab_library_viewer.operations.fetch_listing", side_effect=refusal) as fetch:
                status, result, _ = self.post("/api/sync", {})
                self.assertEqual(status, 200)
                self.assertEqual(result["enriched"]["failed"], 2)
                self.assertEqual(result["enriched"]["succeeded"], 0)
                self.assertEqual(result["enriched"]["stopped"], "")
                self.assertEqual(result["remaining"], 0)
                self.assertEqual(result["enriched"]["errors"][0]["title"], "Synthetic Forest")
                self.assertIn(detail, result["enriched"]["errors"][0]["reason"])
                self.assertEqual(fetch.call_count, 2)
                self.post("/api/sync", {})
                self.assertEqual(fetch.call_count, 2)
        self.assertTrue(all(item["enriched_at"] and item["enrich_note"] == detail
                            for item in storage.read_document(self.destination)["items"]))

    def test_sync_missing_database_is_500_without_killing_server(self):
        with patch("fab_library_viewer.operations.enrich_catalog") as enriched:
            status, payload, _ = self.post("/api/sync", {})
        self.assertEqual(status, 500)
        self.assertIn("Launcher database not found", payload["error"])
        self.assertIn("catalog cache not found", payload["error"])
        self.assertIn("At least one source is required", payload["error"])
        enriched.assert_not_called()
        self.assertEqual(self.request("GET", "/api/catalog")[0], 200)

    def test_sync_fetches_new_items_before_old_details_and_counts_both(self):
        payload = storage.read_document(self.destination)
        first = payload["items"][0]
        stamp = "2026-01-01T00:00:00Z"
        first.update(enriched_at=stamp, engine_versions=["5.8"], user_note="Private note")
        payload["items"].extend([
            dict(first, listing_id=SECOND, enriched_at="", user_note=""),
            dict(first, listing_id=UNOWNED, enrich_note="HTTP 404", user_note=""),
        ])
        storage.persist_document(self.destination, payload)
        self.assertEqual(self.request("GET", "/api/catalog")[1]["summary"]["details_pending"], 1)
        with patch.object(catalog, "import_launcher", return_value={}), patch.object(
            catalog, "fetch_listing", return_value={"description": "Details", "is_ai_generated": True},
        ) as fetch:
            status, first_batch, _ = self.post("/api/sync", {"enrich_limit": 1})
            self.assertEqual(status, 200)
            self.assertEqual(first_batch["remaining"], 1)
            self.assertEqual(first_batch["summary"]["details_pending"], 1)
            status, second_batch, _ = self.post("/api/sync", {"enrich_limit": 1})
            self.assertEqual(status, 200)
            self.assertEqual(second_batch["remaining"], 0)
            self.assertEqual(second_batch["summary"]["details_pending"], 0)
        self.assertEqual(fetch.call_args_list, [call(SECOND), call(FIRST)])
        assets = storage.read_document(self.destination)["items"]
        self.assertTrue(all(item["details_at"] and item["is_ai_generated"] for item in assets[:2]))
        self.assertEqual(assets[0]["user_note"], "Private note")
        self.assertEqual(assets[0]["engine_versions"], ["5.8"])
        self.assertEqual(assets[2]["details_at"], "")

    def test_details_backfill_failures_preserve_existing_metadata(self):
        payload = storage.read_document(self.destination)
        prior = payload["items"][0]
        prior.update(enriched_at="2026-01-01T00:00:00Z", engine_versions=["5.8"], user_note="Keep")
        storage.persist_document(self.destination, payload)
        blocked = fab_listing.FabListingError("Blocked", blocked=True)
        refused = fab_listing.FabListingError("Missing", rejection="HTTP 404")
        with patch.object(catalog, "import_launcher", return_value={}), patch.object(
            catalog, "fetch_listing", side_effect=[blocked, refused],
        ) as fetch:
            status, failed, _ = self.post("/api/sync", {})
            self.assertEqual(status, 200)
            self.assertEqual((failed["remaining"], failed["summary"]["details_pending"]), (1, 1))
            self.assertEqual(storage.read_document(self.destination)["items"][0], prior)
            status, failed, _ = self.post("/api/sync", {})
            self.assertEqual(status, 200)
            self.assertEqual((failed["remaining"], failed["summary"]["details_pending"]), (0, 0))
            self.assertEqual(storage.read_document(self.destination)["items"][0], dict(prior, enrich_note="HTTP 404"))
            self.assertEqual(self.post("/api/sync", {})[1]["remaining"], 0)
        self.assertEqual(fetch.call_args_list, [call(FIRST), call(FIRST)])

    def test_sync_backs_up_original_bytes_before_import_once_per_day(self):
        original = self.destination.read_bytes()
        today = date.today()
        daily = self.destination.parent / "backups" / f"{self.destination.stem}-{today:%Y%m%d}.json"

        def replace_catalog(*args):
            self.assertEqual(daily.read_bytes(), original)
            document = storage.read_document(self.destination)
            document["items"][0].update(user_note="Changed after backup", enrich_note="HTTP 404",
                                        enriched_at="2026-01-01T00:00:00Z")
            storage.persist_document(self.destination, document)
            return {}

        with patch.object(catalog, "import_launcher", side_effect=replace_catalog) as imported:
            for created in (True, False):
                status, result, _ = self.post("/api/sync", {})
                self.assertEqual(status, 200, result)
                self.assertEqual(result["backup"], {"created": created, "error": ""})
                self.assertEqual(result["summary"]["backup_count"], 1)
                self.assertEqual(result["summary"]["last_backup"], today.isoformat())
        self.assertEqual(imported.call_count, 2)
        self.assertNotEqual(self.destination.read_bytes(), original)
        self.assertEqual(daily.read_bytes(), original)

    def test_backup_retention_only_prunes_matching_regular_files(self):
        folder = self.root / "backups"
        folder.mkdir()
        today = date.today()

        def filename(days_ago):
            return folder / f"{self.destination.stem}-{today-timedelta(days=days_ago):%Y%m%d}.json"

        for days in range(1, 11):
            filename(days).write_bytes(b"previous backup")
        unrelated = folder / "other-20000101.json"
        invalid_date = folder / f"{self.destination.stem}-20000230.json"
        for file in (unrelated, invalid_date):
            file.write_bytes(b"leave untouched")
        directory = filename(11)
        directory.mkdir()
        linked = filename(12)
        os.link(unrelated, linked)
        status = storage.backup_catalog(self.destination)
        self.assertEqual(status, {"created": True, "error": ""})
        self.assertTrue(all(filename(days).is_file() for days in range(7)))
        self.assertFalse(any(filename(days).exists() for days in range(7, 11)))
        self.assertTrue(directory.is_dir())
        self.assertEqual([path.read_bytes() for path in (unrelated, invalid_date, linked)], [b"leave untouched"] * 3)
        summary = self.request("GET", "/api/catalog")[1]["summary"]
        self.assertEqual((summary["backup_count"], summary["last_backup"]), (7, today.isoformat()))

    def test_backup_does_not_follow_a_link_at_the_backup_directory(self):
        folder = self.root / "backups"
        target = self.root / "outside backups"
        target.mkdir()
        if os.name == "nt":
            fixture_junction(self, target, folder)
        else:
            folder.symlink_to(target, target_is_directory=True)
        result = storage.backup_catalog(self.destination)
        self.assertFalse(result["created"])
        self.assertTrue(result["error"])
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(self.request("GET", "/api/catalog")[1]["summary"]["backup_count"], 0)

    def test_backup_failure_is_private_and_does_not_interrupt_sync(self):
        original = self.destination.read_bytes()
        with patch.object(storage.os, "fsync", side_effect=OSError(f"Cannot write {self.root / 'private'}")), patch.object(
            catalog, "import_launcher", return_value={},
        ) as imported, patch.object(catalog, "enrich_catalog", return_value={
            "succeeded": 0, "failed": 0, "errors": [], "stopped": "", "remaining": 1,
        }) as enriched:
            status, result, _ = self.post("/api/sync", {})
        self.assertEqual(status, 200)
        self.assertEqual(result["backup"], {"created": False, "error": "The operation failed. Local path details are private."})
        self.assertEqual(result["summary"]["backup_count"], 0)
        self.assertEqual(result["summary"]["last_backup"], "")
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(self.destination.read_bytes(), original)
        imported.assert_called_once()
        enriched.assert_called_once()

    def test_backup_download_sends_exact_bytes_and_checks_origin_and_host(self):
        raw = (json.dumps(storage.read_document(self.destination), ensure_ascii=False) + "\r\n  ").encode("utf-8")
        self.destination.write_bytes(raw)
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as connection:
            connection.request("GET", "/api/backup")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "application/json")
            self.assertEqual(response.getheader("Content-Disposition"),
                             f'attachment; filename="fab-library-catalog-{date.today():%Y%m%d}.json"')
            self.assertEqual(response.getheader("Content-Length"), str(len(raw)))
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(response.read(), raw)
        for headers in ({"Host": "foreign.invalid"}, {"Origin": "https://foreign.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request("GET", "/api/backup", headers=headers)[0], 403)

    def test_sync_fully_enriched_catalog_makes_no_fab_call(self):
        payload = storage.read_document(self.destination)
        payload["items"][0]["engine_versions"] = ["5.8"]
        payload["items"][0]["enriched_at"] = "2026-01-01T00:00:00+00:00"
        payload["items"][0]["details_at"] = "2026-01-01T00:00:00+00:00"
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 1}):
            with patch("fab_library_viewer.operations.fetch_listing", side_effect=AssertionError("Already enriched")) as fetch:
                status, payload, _ = self.request("POST", "/api/sync", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["enriched"], {"succeeded": 0, "failed": 0, "errors": [], "stopped": ""})
        self.assertEqual(payload["remaining"], 0)
        fetch.assert_not_called()

    def test_sync_default_batch_size_and_remaining(self):
        payload = storage.read_document(self.destination)
        original = payload["items"][0]
        payload["items"] = [dict(original, listing_id=f"{index:08x}-1111-4111-8111-111111111111") for index in range(11)]
        payload = storage.project_catalog(payload)
        payload["total_products"] = 11
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 11}):
            with patch("fab_library_viewer.operations.fetch_listing", return_value={}) as fetch:
                status, first, _ = self.post("/api/sync", {})
                self.assertEqual(status, 200)
                self.assertEqual(first["enriched"]["succeeded"], 10)
                self.assertEqual(first["remaining"], 1)
                self.assertEqual(fetch.call_count, 10)
                status, second, _ = self.post("/api/sync", {})
                self.assertEqual(second["remaining"], 0)
                self.assertEqual(fetch.call_count, 11)

    def test_sync_defers_failed_items_across_requests_and_stops_retry_loop(self):
        payload = storage.read_document(self.destination)
        payload["items"].append(dict(payload["items"][0], listing_id=SECOND, title="Second Product"))
        payload["indexed_products"] = payload["total_products"] = 2
        storage.persist_document(self.destination, payload)
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 2}):
            with patch("fab_library_viewer.operations.fetch_listing", side_effect=[catalog.FabListingError("HTTP 503", reason="HTTP 503", retryable=True), {}, {}]) as fetch:
                status, first, _ = self.post("/api/sync", {"enrich_limit": 1})
                self.assertEqual(first["remaining"], 2)
                self.assertEqual(first["enriched"]["stopped"], "")
                self.assertEqual(first["enriched"]["errors"][0]["title"], "Synthetic Forest")
                status, second, _ = self.post("/api/sync", {"enrich_limit": 1})
                self.assertEqual(second["remaining"], 1)
                self.assertIn("Only failed products remain", second["enriched"]["stopped"])
                status, third, _ = self.post("/api/sync", {"enrich_limit": 1})
                self.assertEqual(third["remaining"], 0)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [FIRST, SECOND, FIRST])

    def test_sync_rejects_invalid_enrichment_limits_before_import(self):
        with patch("fab_library_viewer.operations.import_launcher") as imported:
            for value in (0, -1, True, "10", None, 1.5):
                with self.subTest(value=value):
                    self.assertEqual(self.post("/api/sync", {"enrich_limit": value})[0], 400)
        imported.assert_not_called()

    def test_slow_enrichment_does_not_block_tags_or_catalog_and_preserves_edits(self):
        started, release = threading.Event(), threading.Event()
        def slow_fetch(uid):
            started.set()
            if not release.wait(timeout=5):
                raise AssertionError("Enrichment test was not released")
            return {"engine_versions": ["5.8"]}
        with patch("fab_library_viewer.operations.import_launcher", return_value={"added": 0, "updated": 1}), patch("fab_library_viewer.operations.fetch_listing", side_effect=slow_fetch):
            with ThreadPoolExecutor(max_workers=3) as executor:
                sync = executor.submit(self.post, "/api/sync", {"enrich_limit": 1})
                try:
                    self.assertTrue(started.wait(timeout=2))
                    tag = executor.submit(self.post, "/api/tags", {"listing_id": FIRST, "add": ["During sync"]})
                    self.assertEqual(tag.result(timeout=1)[0], 200)
                    self.assertEqual(self.post("/api/collections", {"action": "create", "name": "During sync"})[0], 200)
                    self.assertEqual(self.post("/api/collections/items", {"name": "During sync", "add": [FIRST]})[0], 200)
                    self.assertEqual(self.post("/api/note", {"listing_id": FIRST, "note": "During sync"})[0], 200)
                    get = executor.submit(self.request, "GET", "/api/catalog")
                    self.assertEqual(get.result(timeout=1)[0], 200)
                    self.assertFalse(sync.done())
                finally:
                    release.set()
                self.assertEqual(sync.result(timeout=3)[0], 200)
        item = storage.read_document(self.destination)["items"][0]
        self.assertEqual(item["user_tags"], ["During sync"])
        self.assertEqual(item["user_note"], "During sync")
        self.assertEqual(item["collections"], ["During sync"])
        self.assertEqual(storage.read_document(self.destination)["collections"], ["During sync"])
        self.assertEqual(item["engine_versions"], ["5.8"])
        self.assertTrue(item["enriched_at"])

    def test_missing_catalog_init_port_conflict_and_clean_command_exit(self):
        new_path = self.root / "empty.json"
        with server.create_view_server(new_path, 0):
            self.assertEqual(storage.read_document(new_path)["items"], [])
        conflict_path = self.root / "not-created.json"
        with self.assertRaisesRegex(catalog.CatalogError, f"127.0.0.1:{self.server.server_port}"):
            server.create_view_server(conflict_path, self.server.server_port)
        self.assertFalse(conflict_path.exists())
        args = server.argparse.Namespace(catalog=new_path, port=0, no_browser=True)
        with patch.object(server.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt):
            with patch("fab_library_viewer.server.webbrowser.open") as browser, contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(server.cmd_view(args), 0)
        self.assertIn("뷰어를 종료했습니다.", output.getvalue())
        browser.assert_not_called()

    def test_occupied_default_port_uses_fallback_for_browser_host_and_origin(self):
        occupied = self.server.server_port
        serve_forever = server.ThreadingHTTPServer.serve_forever
        urls = []

        def check_fallback(server):
            self.assertEqual(server.server_address[0], "127.0.0.1")
            self.assertNotEqual(server.server_port, occupied)
            host = f"127.0.0.1:{server.server_port}"
            urls.append(f"http://{host}/")
            worker = threading.Thread(target=serve_forever, args=(server, 0.02), daemon=True)
            worker.start()
            try:
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as connection:
                    connection.request("GET", "/api/catalog")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["items"][0]["listing_id"], FIRST)
                    connection.request("GET", "/api/catalog", headers={"Host": self.host})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
                    for origin, status in ((f"http://{host}", 200), (self.origin, 403)):
                        connection.request(
                            "POST", "/api/tags", json.dumps({"listing_id": FIRST}),
                            headers={"Origin": origin, "Content-Type": "application/json"},
                        )
                        response = connection.getresponse()
                        self.assertEqual(response.status, status)
                        response.read()
            finally:
                server.shutdown()
                worker.join(3)
                self.assertFalse(worker.is_alive())

        with patch.object(server, "DEFAULT_VIEW_PORT", occupied):
            with patch("sys.argv", ["catalog.py", "--catalog", str(self.destination), "view"]):
                with patch.object(server.ThreadingHTTPServer, "serve_forever", autospec=True, side_effect=check_fallback):
                    with patch("fab_library_viewer.server.webbrowser.open", return_value=True) as browser, contextlib.redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(cli.main(), 0)
        self.assertIn(f"기본 포트 {occupied}를 사용할 수 없어", output.getvalue())
        self.assertIn(f"Fab 라이브러리 뷰어 주소 {urls[0]}", output.getvalue())
        self.assertIn("종료하려면 Ctrl+C를 누르세요.", output.getvalue())
        browser.assert_called_once_with(urls[0])

    def test_explicitly_occupied_port_keeps_error_even_when_it_is_the_default(self):
        occupied = self.server.server_port
        argv = ["catalog.py", "--catalog", str(self.destination), "view", "--port", str(occupied)]
        with patch.object(server, "DEFAULT_VIEW_PORT", occupied), patch("sys.argv", argv):
            with patch("fab_library_viewer.server.webbrowser.open") as browser, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(), 1)
        self.assertIn(f"127.0.0.1:{occupied}에서 뷰어를 시작하지 못했습니다.", errors.getvalue())
        browser.assert_not_called()


class FabListingTests(unittest.TestCase):
    def setUp(self):
        fab_listing._tag_groups.cache_clear()
        self.addCleanup(fab_listing._tag_groups.cache_clear)
        self.listing = {
            "uid": FIRST, "listingType": "3d-model",
            "tags": [{"uid": "theme", "name": "Fantasy"}, {"uid": "rig", "name": "Rigged"},
                     {"uid": "unclassified", "name": "Fantasy"}],
            "assetFormats": [{"assetFormatType": {"code": "unreal-engine"}}],
        }
        self.formats = {
            "techDetails": {"audio": None, "threeDModel": {"distributionMethod": "asset_pack"}},
            "versions": [
                {"engineVersions": ["UE_5.8", "UE_4.9"], "targetPlatforms": ["Windows", "Mac"]},
                {"engineVersions": ["UE_4.10", "UE_5.8"], "targetPlatforms": ["Linux", "Windows"]},
            ],
        }
        self.groups = {"results": [
            {"category": "style", "tags": [{"uid": "theme", "name": "Fantasy"}]},
            {"category": "technical_features", "tags": [{"uid": "rig", "name": "Rigged"}]},
            {"category": "other", "tags": [{"uid": "unclassified", "name": "Fantasy"}]},
        ]}

    def test_tag_uid_classification_and_all_artifact_platforms(self):
        result = fab_listing.build_listing_metadata(self.listing, self.formats, self.groups)
        self.assertEqual(result["style_tags"], ["Fantasy"])
        self.assertEqual(result["feature_tags"], ["Rigged"])
        self.assertEqual(result["engine_versions"], ["4.9", "4.10", "5.8"])
        self.assertEqual(result["target_platforms"], ["Linux", "Mac", "Windows"])
        self.assertEqual(result["listing_type"], "3d-model")
        self.assertEqual(result["distribution_method"], "asset_pack")
        self.assertTrue(all(value in ("", []) for value in fab_listing.build_listing_metadata({}, None).values()))

    def test_listing_details_strip_markup_pick_gallery_sizes_and_apply_limits(self):
        main = "https://media.fab.com/640.png"
        fallback = "https://cdn1.epicgames.com/480.png"
        listing = dict(
            self.listing, description="<p>One &amp; two</p><p>Next<br>line</p>"
                                      "<script>hidden</script>&lt;b&gt;" + "x" * 4100,
            medias=[
                {"type": "video", "images": [{"url": main, "width": 640}]},
                {"type": "image", "images": [
                    {"url": "https://media.fab.com/big.png", "width": 1280},
                    {"url": "https://bad.invalid/preview.png", "width": 640},
                    {"url": main, "width": 640},
                    {"url": "https://media.fab.com/too-small.png", "width": 500},
                ]},
                {"images": [{"url": "https://media.fab.com/small.png", "width": 320},
                            {"url": fallback, "width": 480}]},
                {"images": [{"url": "https://media.fab.com@foreign.invalid/reject.png", "width": 800}]},
                *[{"images": [{"url": f"https://media.fab.com/{index}.png", "width": 900}]} for index in range(9)],
            ],
            licenses=[{"name": "a" * 120}, *[{"name": str(index)} for index in range(10)]],
            publishedAt="2026-01-02T03:04:05.1Z", ratings={"averageRating": 4.5, "total": 9}, isAiGenerated=True,
        )
        details = fab_listing.build_listing_metadata(listing, None)
        expected_prefix = "One & two\nNext\nline\n"
        self.assertEqual(details["description"], expected_prefix + "x" * (4000 - len(expected_prefix)))
        self.assertEqual(details["media_urls"], [main, fallback, *[f"https://media.fab.com/{index}.png" for index in range(6)]])
        self.assertEqual(details["licenses"], ["a" * 100, *map(str, range(7))])
        self.assertEqual(details["published_at"], listing["publishedAt"])
        self.assertEqual((details["rating_average"], details["rating_count"], details["is_ai_generated"]), (4.5, 9, True))

    def test_invalid_listing_details_use_neutral_values(self):
        for average, count in ((-1, -1), (5.1, 4.0), (float("nan"), "1"), (True, True), ("3", None)):
            with self.subTest(average=average):
                result = fab_listing.build_listing_metadata(dict(
                    self.listing, description=47, medias=[{}, None], licenses=[{"name": 1}, []],
                    publishedAt="2026-02-30T03:04:05Z", ratings={"averageRating": average, "total": count},
                    isAiGenerated="true",
                ), None)
                self.assertEqual({field: result[field] for field in fab_listing.DETAIL_FIELDS},
                                 {field: storage.DETAIL_DEFAULTS[field] for field in fab_listing.DETAIL_FIELDS})

    def test_concurrent_tag_group_requests_are_fetched_once(self):
        with patch("fab_library_viewer.fab_listing._get_json", return_value=self.groups) as get:
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda _: fab_listing.get_tag_groups(), range(8)))
        self.assertEqual(get.call_count, 1)
        self.assertTrue(all(value == self.groups for value in results))

    def test_global_tag_groups_fetched_once_per_process(self):
        def response(url):
            if url.endswith("/tags/groups"):
                return self.groups
            return self.formats if url.endswith("/asset-formats/unreal-engine") else self.listing
        with patch("fab_library_viewer.fab_listing._get_json", side_effect=response) as get:
            self.assertEqual(fab_listing.fetch_listing(FIRST)["style_tags"], ["Fantasy"])
            fab_listing.fetch_listing(FIRST)
        self.assertEqual(sum(call.args[0].endswith("/tags/groups") for call in get.call_args_list), 1)
        self.assertEqual(get.call_count, 5)

    def test_non_unreal_listing_and_malformed_payload(self):
        listing = dict(self.listing, assetFormats=[{"assetFormatType": {"code": "fbx"}}])
        with patch("fab_library_viewer.fab_listing._get_json", side_effect=[listing, self.groups]) as get:
            result = fab_listing.fetch_listing(FIRST)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(result["engine_versions"], [])
        self.assertEqual(result["target_platforms"], [])
        fab_listing._tag_groups.cache_clear()
        with patch("fab_library_viewer.fab_listing._get_json", side_effect=[dict(self.listing, tags=["wrong shape"]), self.formats, self.groups]):
            with self.assertRaises(fab_listing.FabListingError):
                fab_listing.fetch_listing(FIRST)

    def test_global_tag_group_failure_is_not_requested_again(self):
        def response(url):
            if url.endswith("/tags/groups"):
                raise fab_listing.FabListingError("HTTP 503 Service Unavailable", reason="HTTP 503", retryable=True)
            return self.formats if url.endswith("/asset-formats/unreal-engine") else self.listing
        with patch("fab_library_viewer.fab_listing._get_json", side_effect=response) as get:
            for _ in range(2):
                with self.assertRaises(fab_listing.FabListingError):
                    fab_listing.fetch_listing(FIRST)
        self.assertEqual(sum(call.args[0].endswith("/tags/groups") for call in get.call_args_list), 1)
        self.assertEqual(get.call_count, 5)

    def test_http_404_is_a_product_result_but_global_or_challenge_404_is_not(self):
        for url, headers, body, blocked, rejection in (
            (fab_listing.API + FIRST, {}, b"", False, "HTTP 404"),
            ("https://www.fab.com/i/tags/groups", {}, b"", False, ""),
            (fab_listing.API + FIRST, {"cf-mitigated": "challenge"}, b"", True, ""),
            (fab_listing.API + FIRST, {}, b"<html>captcha required</html>", True, ""),
        ):
            with self.subTest(url=url, blocked=blocked):
                error = urllib.error.HTTPError(url, 404, "Not Found", headers, io.BytesIO(body))
                with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
                    with self.assertRaises(fab_listing.FabListingError) as raised:
                        fab_listing._get_json(url)
                self.assertEqual(raised.exception.rejection, rejection)
                self.assertEqual(raised.exception.blocked, blocked)
                self.assertFalse(raised.exception.retryable)

    def test_fab_response_discards_invalid_public_thumbnail_urls(self):
        for url, expected in (
            (BAD_THUMBNAIL, ""), ("http://cdn1.epicgames.com/x.png", ""),
            ("https://cdn1.epicgames.com/x.png", "https://cdn1.epicgames.com/x.png"),
            ("https://media.fab.com:443/x.png", "https://media.fab.com:443/x.png"),
        ):
            with self.subTest(url=url):
                listing = dict(self.listing, thumbnails=[{"mediaUrl": url}])
                self.assertEqual(fab_listing.build_listing_metadata(listing, self.formats)["thumbnail_url"], expected)

    def test_fab_opener_never_dispatches_a_redirect(self):
        from urllib import request, response

        class SyntheticTransport(request.BaseHandler):
            handler_order = 100

            def __init__(self, location, code):
                self.location, self.code, self.calls = location, code, []

            def https_open(self, req):
                self.calls.append(req.full_url)
                headers = Message()
                headers["Location"] = self.location
                result = response.addinfourl(io.BytesIO(b""), headers, req.full_url, self.code)
                result.msg = "Moved"
                return result

            http_open = https_open

        endpoint = fab_listing.API + FIRST
        for destination in ("https://www.fab.com/fixture", "https://example.invalid/fixture", "http://www.fab.com/fixture"):
            for code in (301, 302, 303, 307, 308):
                with self.subTest(destination=destination, code=code):
                    transport = SyntheticTransport(destination, code)
                    opener = request.build_opener(fab_listing.NoRedirects(), request.ProxyHandler({}), transport)
                    with patch.object(fab_listing, "_opener", opener), patch.object(fab_listing.time, "sleep"):
                        with self.assertRaisesRegex(fab_listing.FabListingError, f"HTTP {code}"):
                            fab_listing._get_json(endpoint)
                    self.assertEqual(transport.calls, [endpoint])

    def test_only_network_and_temporary_http_errors_are_retryable(self):
        url = fab_listing.API + FIRST
        for status in (400, 408, 410, 500, 503):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(url, status, "Synthetic error", {}, None)
                with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
                    with self.assertRaises(fab_listing.FabListingError) as raised:
                        fab_listing._get_json(url)
                self.assertEqual(raised.exception.retryable, status == 408 or 500 <= status < 600)
        with patch("fab_library_viewer.fab_listing._opener.open", side_effect=urllib.error.URLError("timed out")), patch("fab_library_viewer.fab_listing.time.sleep"):
            with self.assertRaises(fab_listing.FabListingError) as raised:
                fab_listing._get_json(url)
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(raised.exception.rejection, "")

    def test_json_listing_refusal_preserves_detail_without_marking_site_blocked(self):
        detail = "Mature content hidden for user"
        url = fab_listing.API + FIRST
        error = urllib.error.HTTPError(url, 403, "Forbidden", {"Content-Type": "application/json; charset=utf-8"},
                                       io.BytesIO(json.dumps({"detail": detail}).encode("utf-8")))
        with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
            with self.assertRaises(fab_listing.FabListingError) as raised:
                fab_listing.fetch_listing(FIRST)
        self.assertFalse(raised.exception.blocked)
        self.assertEqual(raised.exception.rejection, detail)
        self.assertIn(detail, str(raised.exception))

    def test_unknown_or_challenge_json_forbidden_does_not_complete_product(self):
        for url, body, extra_headers in (
            (fab_listing.API + FIRST, {"detail": "captcha required"}, {}),
            (fab_listing.API + FIRST, {"detail": "Forbidden"}, {}),
            (fab_listing.API + FIRST, {"detail": ""}, {}),
            (fab_listing.API + FIRST, {"detail": ["not a reason string"]}, {}),
            (fab_listing.API + FIRST, b"invalid JSON", {}),
            (fab_listing.API + FIRST, {"detail": "Mature content hidden for user"}, {"cf-mitigated": "challenge"}),
            ("https://www.fab.com/i/tags/groups", {"detail": "Mature content hidden for user"}, {}),
        ):
            with self.subTest(url=url, body=body, headers=extra_headers):
                error = urllib.error.HTTPError(url, 403, "Forbidden", {"Content-Type": "application/json", **extra_headers},
                                               io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")))
                with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
                    with self.assertRaises(fab_listing.FabListingError) as raised:
                        fab_listing._get_json(url)
                self.assertTrue(raised.exception.blocked)
                self.assertEqual(raised.exception.rejection, "")

    def test_http_and_challenge_responses_are_marked_blocked(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                error = urllib.error.HTTPError("https://example.invalid/", status, "Blocked", {}, None)
                with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
                    with self.assertRaises(fab_listing.FabListingError) as raised:
                        fab_listing._get_json("https://example.invalid/")
                self.assertTrue(raised.exception.blocked)
                self.assertEqual(raised.exception.reason, f"HTTP {status}")
                self.assertEqual(raised.exception.rejection, "")
        url = fab_listing.API + FIRST
        error = urllib.error.HTTPError(url, 429, "Too Many Requests", {"Content-Type": "application/json"},
                                       io.BytesIO(b'{"detail":"Mature content hidden for user"}'))
        with patch("fab_library_viewer.fab_listing._opener.open", side_effect=error), patch("fab_library_viewer.fab_listing.time.sleep"):
            with self.assertRaises(fab_listing.FabListingError) as raised:
                fab_listing._get_json(url)
        self.assertTrue(raised.exception.blocked)
        self.assertEqual(raised.exception.rejection, "")
        for body in (b'<html>captcha</html>', b'{"error":"captcha_required"}'):
            with self.subTest(body=body):
                response = unittest.mock.MagicMock()
                response.__enter__.return_value = response
                response.read.return_value = body
                response.headers = {}
                with patch("fab_library_viewer.fab_listing._opener.open", return_value=response), patch("fab_library_viewer.fab_listing.time.sleep"):
                    with self.assertRaises(fab_listing.FabListingError) as raised:
                        fab_listing._get_json("https://example.invalid/")
                self.assertTrue(raised.exception.blocked)

if __name__ == "__main__":
    unittest.main()
