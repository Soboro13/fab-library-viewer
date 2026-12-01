"""Loopback HTTP API and the packaged viewer page."""

from __future__ import annotations

import argparse
import errno
import json
import re
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

from . import operations as ops
from .storage import (
    CatalogError, CatalogInputError, ListingNotFoundError, blank_catalog,
    catalog_summary, ensure_catalog, persist_document, project_catalog, read_document,
)

PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULT_VIEW_PORT = 38765
DEFAULT_ENRICH_LIMIT = 10
MAX_REQUEST_BYTES = 16 * 1024


def create_view_server(catalog_path: Path, port: Optional[int]) -> ThreadingHTTPServer:
    if port is not None and not 0 <= port <= 65535:
        raise CatalogInputError("포트는 0부터 65535 사이의 번호여야 합니다.")
    catalog_lock = threading.Lock()
    sync_lock = threading.Lock()
    deferred_enrichment: set[str] = set()
    index_path = PACKAGE_ROOT / "web" / "index.html"

    class LocalHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = False

        def server_bind(self) -> None:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    def snapshot() -> dict[str, Any]:
        catalog = read_document(catalog_path)
        ensure_catalog(catalog)
        catalog = project_catalog(catalog)
        return {"summary": catalog_summary(catalog), "collections": catalog["collections"], "items": catalog["items"]}

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args: Any) -> None:
            pass

        def _reply(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(body)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            self._reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def send_error(self, code: int, message: str = None, explain: str = None) -> None:
            self._json(code, {"error": self.responses.get(code, ("Request failed.",))[0]})

        def _body(self, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, Any]:
            content_types = self.headers.get_all("Content-Type", [])
            if len(content_types) != 1 or self.headers.get_content_type().casefold() != "application/json":
                raise CatalogInputError("Content-Type must be application/json.")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) > 1 or self.headers.get("Transfer-Encoding") or self.headers.get("Content-Encoding"):
                raise CatalogInputError("Duplicate lengths and encoded request bodies are not supported.")
            raw_length = lengths[0] if lengths else "0"
            if not re.fullmatch(r"[0-9]+", raw_length) or len(raw_length) > 10:
                raise CatalogInputError("Content-Length must be a non-negative integer.")
            length = int(raw_length)
            if length > max_bytes:
                raise ops.ManualEnrichmentError(f"Request body exceeds {max_bytes} bytes.", "too_large")
            raw_body = self.rfile.read(length)
            if len(raw_body) != length:
                raise CatalogInputError("Request body is incomplete.")
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except (UnicodeError, ValueError) as exc:
                raise ops.ManualEnrichmentError("Request body must be valid UTF-8 JSON.", "not_json") from exc
            except RecursionError as exc:
                raise ops.ManualEnrichmentError("JSON nesting is too deep.", "too_large") from exc
            if not isinstance(payload, dict):
                raise ops.ManualEnrichmentError("Request body must be a JSON object.", "unexpected_shape")
            return payload

        def _dispatch(self) -> None:
            hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            host_headers = self.headers.get_all("Host", [])
            if len(host_headers) != 1 or host_headers[0].casefold() not in hosts:
                self._json(403, {"error": "Host is not this local viewer."})
                return
            path = self.path.split("?", 1)[0]
            collection_route = path in ("/api/collections", "/api/collections/items")
            try:
                if self.command == "GET":
                    if path == "/":
                        if not index_path.is_file():
                            self._json(404, {"error": "Viewer file is missing: viewer/index.html"})
                        else:
                            self._reply(200, index_path.read_bytes(), "text/html; charset=utf-8")
                    elif path == "/api/catalog":
                        with catalog_lock:
                            payload = snapshot()
                        self._json(200, payload)
                    else:
                        self._json(404, {"error": "Route not found."})
                    return
                if not collection_route and path not in ("/api/tags", "/api/sync", "/api/enrich-manual", "/api/open-folder", "/api/uninstall"):
                    self._json(404, {"error": "Route not found."})
                    return
                origins = self.headers.get_all("Origin", [])
                if origins and (len(origins) != 1 or origins[0] not in {f"http://{host}" for host in hosts}):
                    self._json(403, {"error": "Origin is not this local viewer."})
                    return
                body = self._body(ops.MAX_MANUAL_REQUEST_BYTES if path == "/api/enrich-manual" else MAX_REQUEST_BYTES)
                if collection_route:
                    update = ops.update_collections if path == "/api/collections" else ops.update_collection_items
                    with catalog_lock:
                        payload = update(catalog_path, body)
                elif path == "/api/tags":
                    with catalog_lock:
                        try:
                            uid = str(UUID(body["listing_id"]))
                        except (KeyError, TypeError, ValueError, AttributeError) as exc:
                            raise CatalogInputError("listing_id must be a Fab UUID.") from exc
                        payload = {"item": ops.update_user_tags(catalog_path, uid, body.get("add", []), body.get("remove", []))}
                elif path == "/api/open-folder":
                    status, payload = ops.open_catalog_folder(catalog_path, body.get("listing_id"), file_lock=catalog_lock)
                    self._json(status, payload)
                    return
                elif path == "/api/uninstall":
                    with ops.installation_slot() as acquired:
                        if not acquired:
                            self._json(409, {"error": "Another cache update is in progress. Try again.", "code": "unsafe_path"})
                            return
                        status, payload = ops.uninstall_catalog_item(
                            catalog_path, body.get("listing_id"), body.get("confirm_path"), file_lock=catalog_lock,
                        )
                    self._json(status, payload)
                    return
                elif path == "/api/enrich-manual":
                    payload = {"item": ops.enrich_manual(catalog_path, body.get("listing_id"),
                               body.get("listing_json"), body.get("formats_json", ""), file_lock=catalog_lock)}
                else:
                    enrich_limit = body.get("enrich_limit", DEFAULT_ENRICH_LIMIT)
                    if type(enrich_limit) is not int or enrich_limit < 1:
                        raise CatalogInputError("enrich_limit must be a positive integer.")
                    with sync_lock:
                        with ops.installation_slot(wait=True), catalog_lock:
                            imported = ops.import_launcher(catalog_path, ops.DEFAULT_LAUNCHER_DB, ops.DEFAULT_CATALOG_CACHE)
                        enriched = ops.enrich_catalog(catalog_path, limit=enrich_limit, deferred_ids=deferred_enrichment, file_lock=catalog_lock)
                        with catalog_lock:
                            summary = snapshot()["summary"]
                        payload = {
                            "imported": imported,
                            "enriched": {field: enriched[field] for field in ("succeeded", "failed", "errors", "stopped")},
                            "remaining": enriched["remaining"],
                            "summary": summary,
                        }
                self._json(200, payload)
            except ops.CollectionError as exc:
                self._json(exc.status, {"error": str(exc), "code": exc.code})
            except CatalogInputError as exc:
                payload = {"error": str(exc)}
                if path == "/api/enrich-manual":
                    payload["code"] = getattr(exc, "code", "unexpected_shape")
                if collection_route:
                    payload["code"] = getattr(exc, "code", "invalid_request")
                self._json(400, payload)
            except ListingNotFoundError as exc:
                self._json(404, {"error": str(exc)})
            except (CatalogError, OSError, ValueError) as exc:
                self._json(500, {"error": str(exc)})
            except Exception:
                self._json(500, {"error": "Internal viewer error."})

        do_GET = do_POST = _dispatch

    ports = (DEFAULT_VIEW_PORT, 0) if port is None else (port,)
    for candidate in ports:
        try:
            server = LocalHTTPServer(("127.0.0.1", candidate), Handler)
            break
        except OSError as exc:
            # Winsock can also report an exclusive bind conflict as WSAEACCES.
            unavailable = exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEACCES", errno.EADDRINUSE))
            if port is None and candidate != 0 and unavailable:
                continue
            raise CatalogError(f"127.0.0.1:{candidate}에서 뷰어를 시작하지 못했습니다. {exc}") from exc
    try:
        if not catalog_path.exists():
            persist_document(catalog_path, blank_catalog())
        snapshot()
    except Exception:
        server.server_close()
        raise
    return server


def cmd_view(args: argparse.Namespace) -> int:
    with create_view_server(args.catalog, args.port) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        if args.port is None and server.server_port != DEFAULT_VIEW_PORT:
            print(f"기본 포트 {DEFAULT_VIEW_PORT}를 사용할 수 없어 {server.server_port} 포트로 열었습니다.")
        print(f"Fab 라이브러리 뷰어 주소 {url}\n종료하려면 Ctrl+C를 누르세요.", flush=True)
        try:
            if not args.no_browser and not webbrowser.open(url):
                print("브라우저에서 위 주소를 직접 여세요.", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            print("뷰어를 종료했습니다.", flush=True)
    return 0
