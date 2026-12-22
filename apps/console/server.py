"""Local PRC console server with fail-closed isolation for legacy Codex session scanning."""

from __future__ import annotations

import json
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
APP_DIR = Path(__file__).resolve().parent
CASE_DIR = ROOT / "PRC_STAGEWISE_CASE_PACK" / "PRC_VERTICAL_SLICE_HANDOFF_v1" / "data" / "aisailing"
WORK_MOCK = ROOT / "PRC_STAGEWISE_CASE_PACK" / "PRC_VERTICAL_SLICE_HANDOFF_v1" / "mock" / "work" / "PRC_AISAILING_WORK_B2.html"
sys.path.insert(0, str(ROOT))

from apps.console.v1_api import MAX_UPLOAD_BYTES, PrcV1Api  # noqa: E402
from packages.importers.registry import PrcRegistry, RegistryCorruptError  # noqa: E402
from packages.session_sources.codex_jsonl import list_sessions, read_session  # noqa: E402
from packages.session_sources.ticket01_acceptance import run_ticket01_acceptance  # noqa: E402

DEFAULT_V1_API = PrcV1Api()


def legacy_diagnostics_enabled() -> bool:
    return os.environ.get("PRC_LOCAL_DIAGNOSTICS") == "1"


def legacy_demo_enabled() -> bool:
    return os.environ.get("PRC_LEGACY_DEMO") == "1"


class Handler(SimpleHTTPRequestHandler):
    v1_api: PrcV1Api = DEFAULT_V1_API

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(APP_DIR), **kwargs)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path.startswith("/api/v1/"):
            status, payload = self.v1_api.handle_get(parsed.path, host_header=self.headers.get("Host") if hasattr(self, "headers") and self.headers else None)
            return self._json(payload, status)
        if parsed.path == "/api/health":
            diag = legacy_diagnostics_enabled()
            return self._json({
                "status": "ok",
                "source": "local_codex_jsonl" if diag else "registered_only",
                "read_only": True,
                "legacy_diagnostics_enabled": diag,
                "legacy_demo_enabled": legacy_demo_enabled(),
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
            if not legacy_diagnostics_enabled():
                # Frozen docs/PRC_V1_SPEC.md §4.2 contract: default /api/sessions returns empty list;
                # explicitly registered v1 sources are served solely on /api/sources.
                return self._json({
                    "sessions": [],
                    "count": 0,
                    "source": "disabled",
                    "legacy_scan_disabled": True,
                })
            project = query.get("project", [None])[0]
            sessions = list_sessions(project=project)
            return self._json({"sessions": sessions, "count": len(sessions), "source": "local_codex_jsonl"})
        if parsed.path == "/api/session":
            if not legacy_diagnostics_enabled():
                return self._json(
                    {
                        "error": "legacy_local_scan_disabled",
                        "message": "Passive local Codex session scanning is disabled by default. Set PRC_LOCAL_DIAGNOSTICS=1 for legacy diagnostics.",
                    },
                    403,
                )
            session_id = query.get("session_id", [None])[0]
            source_path = query.get("path", [None])[0]
            if not session_id:
                return self._json({"error": "session_id_required"}, 400)
            try:
                return self._json(read_session(session_id, path_hint=source_path))
            except FileNotFoundError as exc:
                return self._json({"error": "session_not_found", "message": str(exc)}, 404)
            except PermissionError as exc:
                return self._json({"error": "source_path_rejected", "message": str(exc)}, 403)
            except Exception as exc:  # local diagnostic response; never mutate source
                return self._json({"error": type(exc).__name__, "message": str(exc)}, 500)
        if parsed.path == "/api/acceptance/ticket-01":
            if not legacy_diagnostics_enabled():
                return self._json(
                    {
                        "error": "local_diagnostics_opt_in_required",
                        "message": "Ticket-01 private diagnostic requires PRC_LOCAL_DIAGNOSTICS=1.",
                    },
                    403,
                )
            try:
                return self._json(run_ticket01_acceptance())
            except Exception as exc:  # acceptance page must expose an explicit failure
                return self._json({"error": type(exc).__name__, "message": str(exc)}, 500)
        if parsed.path == "/api/case":
            if not legacy_demo_enabled():
                return self._json(
                    {
                        "error": "legacy_demo_opt_in_required",
                        "message": "Reference B2 case data requires PRC_LEGACY_DEMO=1.",
                    },
                    403,
                )
            try:
                graph = json.loads((CASE_DIR / "AISAILING_EVOLUTION_GRAPH.json").read_text(encoding="utf-8"))
                overview = (CASE_DIR / "AISAILING_EVOLUTION_OVERVIEW.md").read_text(encoding="utf-8")
                ledger = (CASE_DIR / "AISAILING_EVIDENCE_LEDGER.md").read_text(encoding="utf-8")
                mock_text = WORK_MOCK.read_text(encoding="utf-8")
                marker_start = '<script type="application/json" id="caseData">'
                marker_end = "</script>"
                start = mock_text.index(marker_start) + len(marker_start)
                end = mock_text.index(marker_end, start)
                b2 = json.loads(mock_text[start:end])
                return self._json({"graph": graph, "overview": overview, "ledger": ledger, "b2": b2})
            except Exception as exc:
                return self._json({"error": type(exc).__name__, "message": str(exc)}, 503)
        if parsed.path in ("/", "/index.html"):
            return super().do_GET()
        return super().do_GET()

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/v1/"):
            return self._json({"error": "method_not_allowed", "message": "POST is only supported on /api/v1/* endpoints."}, 405)
        if self.headers.get("Transfer-Encoding"):
            return self._json({"error": "transfer_encoding_unsupported", "message": "Chunked transfer encoding is not supported; send Content-Length."}, 411)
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
            return self._json({"error": "incomplete_request_body", "message": "Request body was truncated before Content-Length bytes arrived."}, 400)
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
    print(f"PRC local server at http://127.0.0.1:{port} (legacy_diagnostics={legacy_diagnostics_enabled()})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
