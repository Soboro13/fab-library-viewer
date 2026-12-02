"""Loopback HTTP API and the packaged viewer page."""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import json
import re
import socket
import threading
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from typing import Any, Optional
from uuid import UUID

from . import operations as ops
from .fab_listing import THUMBNAIL_HOSTS
from .storage import (
    CatalogError, CatalogInputError, ListingNotFoundError, backup_catalog, blank_catalog,
    catalog_summary, ensure_catalog, persist_document, project_catalog, read_document,
)

PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULT_VIEW_PORT = 38765
DEFAULT_ENRICH_LIMIT = 10
MAX_REQUEST_BYTES = 16 * 1024
CONNECTION_DRAIN_BYTES = 64 * 1024
CONNECTION_DRAIN_SECONDS = 0.25
_LOCAL_PATH = re.compile(r"\b[a-z]:[\\/]|\\\\|file://|(?<![:/])//[^/\s]|(?<![\w:/])/(?=[^\s/])", re.IGNORECASE)


def content_security_policy(html: Optional[bytes] = None) -> str:
    page = html.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if html is not None else b""
    sources = {}
    for tag in (b"script", b"style"):
        blocks = re.findall(rb"<" + tag + rb">(.*?)</" + tag + rb">", page, re.DOTALL | re.IGNORECASE)
        sources[tag] = " ".join(
            f"'sha256-{base64.b64encode(hashlib.sha256(block).digest()).decode('ascii')}'"
            for block in blocks
        ) or "'none'"
    images = " ".join(f"https://{host}" for host in THUMBNAIL_HOSTS)
    style_attributes = "'unsafe-inline'" if html is not None else "'none'"
    return (
        f"default-src 'none'; script-src {sources[b'script']}; script-src-attr 'none'; "
        f"style-src {sources[b'style']}; style-src-attr {style_attributes}; img-src {images}; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    )


def public_description(message: str) -> str:
    if not _LOCAL_PATH.search(message):
        return message
    repeated = "Two consecutive failures with the same cause: "
    if message.startswith(repeated):
        return repeated + public_description(message[len(repeated):])
    if message.startswith("Network error"):
        return "Network error"
    status = re.match(r"HTTP \d{3}\b", message)
    if status:
        return status.group() + (" (Cloudflare challenge)" if "Cloudflare" in message else "")
    return "The operation failed. Local path details are private."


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

        def shutdown_request(self, request: socket.socket) -> None:
            # Closing immediately can reset the connection if rejected body bytes arrive late.
            try:
                request.shutdown(socket.SHUT_WR)
                remaining = CONNECTION_DRAIN_BYTES
                deadline = monotonic() + CONNECTION_DRAIN_SECONDS
                while remaining:
                    timeout = deadline - monotonic()
                    if timeout <= 0:
                        break
                    request.settimeout(timeout)
                    data = request.recv(min(remaining, 8192))
                    if not data:
                        break
                    remaining -= len(data)
            except OSError:
                pass
            finally:
                self.close_request(request)

    def snapshot() -> dict[str, Any]:
        catalog = read_document(catalog_path)
        ensure_catalog(catalog)
        catalog = project_catalog(catalog)
        ops.mark_removal_paths(catalog["items"])
        return {"summary": catalog_summary(catalog, catalog_path), "collections": catalog["collections"], "items": catalog["items"]}

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args: Any) -> None:
            pass

        def _reply(self, status: int, body: bytes, content_type: str, *, filename: str = "") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", content_security_policy(body if content_type.startswith("text/html") else None))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(body)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            if "error" in payload:
                payload = {**payload, "error": public_description(payload["error"])}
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
            origins = self.headers.get_all("Origin", [])
            if self.command == "GET":
                allowed_origins = {f"http://{host_headers[0].casefold()}"}
                if any(site.strip().casefold() == "cross-site" for site in self.headers.get_all("Sec-Fetch-Site", [])):
                    self._json(403, {"error": "Origin is not this local viewer."})
                    return
            else:
                allowed_origins = {f"http://{host}" for host in hosts}
            if origins and (len(origins) != 1 or origins[0] not in allowed_origins):
                self._json(403, {"error": "Origin is not this local viewer."})
                return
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
                    elif path == "/api/backup":
                        with catalog_lock:
                            raw_catalog = catalog_path.read_bytes()
                        self._reply(200, raw_catalog, "application/json",
                                    filename=f"fab-library-catalog-{date.today():%Y%m%d}.json")
                    else:
                        self._json(404, {"error": "Route not found."})
                    return
                if not collection_route and path not in (
                    "/api/tags", "/api/note", "/api/sync", "/api/enrich-manual", "/api/open-folder", "/api/uninstall",
                ):
                    self._json(404, {"error": "Route not found."})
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
                elif path == "/api/note":
                    with catalog_lock:
                        payload = {"item": ops.update_user_note(catalog_path, body.get("listing_id"), body.get("note"))}
                elif path == "/api/open-folder":
                    status, payload = ops.open_catalog_folder(catalog_path, body.get("listing_id"), file_lock=catalog_lock)
                    self._json(status, payload)
                    return
                elif path == "/api/uninstall":
                    with ops.installation_slot() as acquired:
                        if not acquired:
                            self._json(409, {"error": "Another cache update is in progress. Try again.", "code": "cache_busy"})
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
                            backup = backup_catalog(catalog_path)
                            imported = ops.import_launcher(catalog_path, ops.DEFAULT_LAUNCHER_DB, ops.DEFAULT_CATALOG_CACHE)
                        enriched = ops.enrich_catalog(catalog_path, limit=enrich_limit, deferred_ids=deferred_enrichment,
                                                      file_lock=catalog_lock, include_details=True)
                        with catalog_lock:
                            summary = snapshot()["summary"]
                        payload = {
                            "imported": imported,
                            "enriched": {
                                "succeeded": enriched["succeeded"], "failed": enriched["failed"],
                                "errors": [{**item, "reason": public_description(item["reason"])} for item in enriched["errors"]],
                                "stopped": public_description(enriched["stopped"]),
                            },
                            "remaining": enriched["remaining"],
                            "summary": summary,
                            "backup": {**backup, "error": public_description(backup["error"])},
                        }
                self._json(200, payload)
            except ops.CollectionError as exc:
                self._json(exc.status, {"error": str(exc), "code": exc.code})
            except CatalogInputError as exc:
                payload = {"error": str(exc)}
                if path == "/api/enrich-manual":
                    payload["code"] = getattr(exc, "code", "unexpected_shape")
                if path == "/api/note":
                    payload["code"] = "invalid_note"
                if collection_route:
                    payload["code"] = getattr(exc, "code", "invalid_request")
                self._json(400, payload)
            except ListingNotFoundError as exc:
                self._json(404, {"error": str(exc)})
            except ops.LauncherSourcesMissing as exc:
                self._json(500, {"error": exc.public_message})
            except (CatalogError, OSError, ValueError):
                self._json(500, {"error": "Could not read or update the viewer's local data."})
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
