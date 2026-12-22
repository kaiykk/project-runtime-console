"""Local PRC v1 console server (localhost-only, fail-closed, zero passive session scanning)."""

from __future__ import annotations

import json
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from apps.console.v1_api import MAX_UPLOAD_BYTES, PrcV1Api  # noqa: E402
from packages.importers.registry import PrcRegistry, RegistryCorruptError  # noqa: E402

DEFAULT_V1_API = PrcV1Api()


def legacy_diagnostics_enabled() -> bool:
    """Legacy passive Codex scanner has been removed in PRC v1."""
    return False


def legacy_demo_enabled() -> bool:
    """Legacy static demo pack has been removed in PRC v1."""
    return False


class Handler(SimpleHTTPRequestHandler):
    v1_api: PrcV1Api = DEFAULT_V1_API

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(APP_DIR), **kwargs)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path.startswith("/api/v1/"):
            status, payload = self.v1_api.handle_get(
                parsed.path,
                host_header=self.headers.get("Host") if hasattr(self, "headers") and self.headers else None,
                query_string=parsed.query,
            )
            return self._json(payload, status)
        if parsed.path == "/api/health":
            return self._json({
                "status": "ok",
                "source": "registered_only",
                "read_only": True,
                "legacy_diagnostics_enabled": False,
                "legacy_demo_enabled": False,
            })
        if parsed.path == "/api/sources":
            try:
                sources = PrcRegistry().list_sources(include_local_paths=False)
                return self._json({"sources": sources, "count": len(sources), "source": "registered_only"})
            except RegistryCorruptError:
                return self._json(
                    {
                        "error": "registry_corrupt",
                        "message": "PRC registry is corrupt; original database preserved without overwrite.",
                    },
                    503,
                )
            except (TimeoutError, OSError, ValueError):
                return self._json(
                    {
                        "error": "registry_unavailable",
                        "message": "PRC registry is temporarily unavailable.",
                    },
                    503,
                )
        if parsed.path == "/api/sessions":
            # Frozen PRC v1 fail-closed contract: default /api/sessions returns empty list;
            # registered v1 sources are served solely on /api/sources and /api/v1/*.
            return self._json({
                "sessions": [],
                "count": 0,
                "source": "disabled",
                "legacy_scan_disabled": True,
            })
        if parsed.path in ("/api/session", "/api/acceptance/ticket-01", "/api/case"):
            return self._json(
                {
                    "error": "legacy_endpoint_removed",
                    "message": "Legacy passive scan and mock case endpoints are removed in PRC v1. Use /api/v1/* instead.",
                },
                403,
            )
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/v1/"):
            return self._json(
                {"error": "method_not_allowed", "message": "POST is only supported on /api/v1/* endpoints."},
                405,
            )
        if self.headers.get("Transfer-Encoding"):
            return self._json(
                {"error": "transfer_encoding_unsupported", "message": "Chunked transfer encoding is not supported; send Content-Length."},
                411,
            )
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len is not None else 0
        except ValueError:
            return self._json({"error": "invalid_content_length", "message": "Content-Length must be a non-negative integer."}, 400)
        if length < 0:
            return self._json({"error": "invalid_content_length", "message": "Content-Length must be a non-negative integer."}, 400)
        if length > MAX_UPLOAD_BYTES:
            return self._json({"error": "payload_too_large", "message": "Upload exceeds 16 MiB limit."}, 413)
        body = self.rfile.read(length) if length > 0 else b""
        if len(body) != length:
            return self._json(
                {"error": "incomplete_request_body", "message": "Request body was truncated before Content-Length bytes arrived."},
                400,
            )
        status, payload = self.v1_api.handle_post(parsed.path, headers=self.headers, body_bytes=body)
        return self._json(payload, status)

    def _json(self, value: dict, status: int = 200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def create_server(
    port: int = 4173,
    *,
    prc_home: Path | None = None,
    repo_root: Path | None = None,
    csrf_nonce: str | None = None,
    codex_dir: Path | None = None,
    claude_dir: Path | None = None,
    antigravity_dir: Path | None = None,
    dsh_dir: Path | None = None,
    gemini_dir: Path | None = None,
    pi_dir: Path | None = None,
) -> tuple[ThreadingHTTPServer, PrcV1Api]:
    """Create a localhost-only PRC console server bound to an isolated PrcV1Api instance."""
    api = PrcV1Api(
        prc_home=prc_home,
        repo_root=repo_root,
        csrf_nonce=csrf_nonce,
        codex_dir=codex_dir,
        claude_dir=claude_dir,
        antigravity_dir=antigravity_dir,
        dsh_dir=dsh_dir,
        gemini_dir=gemini_dir,
        pi_dir=pi_dir,
    )

    class BoundHandler(Handler):
        v1_api = api

    server = ThreadingHTTPServer(("127.0.0.1", port), BoundHandler)
    return server, api


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4173
    server, _ = create_server(port)
    print(f"PRC v1 local server at http://127.0.0.1:{port} (read_only=True, passive_scan=False)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
