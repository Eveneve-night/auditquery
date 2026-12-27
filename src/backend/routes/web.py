"""Minimal HTTP workbench server for the Reusable Core + Route A / Route B.

Usage:
    $env:PYTHONPATH = "src"
    python -m backend.routes.web --scenario examples/sales_audit --port 8080
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..core.llm_client import OpenAIToolClient
from ..core.types import LLMClient
from .scenario import ScenarioBundle

ROOT = Path(__file__).resolve().parents[3]
STATIC_DIR = ROOT / "src" / "frontend" / "workbench"
STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}


class WorkbenchApp:
    """Framework-free HTTP dispatcher for the hard-edged workbench UI."""

    def __init__(
        self,
        bundle: ScenarioBundle,
        *,
        llm: LLMClient | None = None,
        static_dir: Path = STATIC_DIR,
    ) -> None:
        self.bundle = bundle
        self.llm = llm
        self.static_dir = static_dir

    def _has_llm(self) -> bool:
        return self.llm is not None

    def _scenario_payload(self) -> dict[str, Any]:
        schema = self.bundle.data_store.inspect_schema(sample_rows=3) if self.bundle.data_store else {}
        docs = self.bundle.doc_store.list_docs()
        semantic = self.bundle.semantic_model.catalog_summary() if self.bundle.semantic_model else None
        return {
            "name": self.bundle.name,
            "online_configured": self._has_llm(),
            "routes": {
                "a": {"available": self._has_llm(), "label": "TOOL-CALLING"},
                "b": {"available": self.bundle.semantic_model is not None, "label": "SEMANTIC LAYER"},
            },
            "tables": schema,
            "docs": docs,
            "semantic": semantic,
        }

    def handle(
        self,
        method: str,
        raw_path: str,
        *,
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(raw_path)
        path = parsed.path

        if method == "GET" and path in {"/", "/index.html", "/styles.css", "/app.js"}:
            filename = "index.html" if path == "/" else path.lstrip("/")
            target = (self.static_dir / filename).resolve()
            if not target.is_file() or self.static_dir.resolve() not in target.parents:
                return self._json(404, {"error": "not_found"})
            mime = STATIC_MIME.get(target.suffix, "application/octet-stream")
            return (
                200,
                {
                    "Content-Type": mime,
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
                target.read_bytes(),
            )

        if method == "GET" and path == "/api/health":
            return self._json(200, {"status": "ok", "scenario": self.bundle.name})

        if method == "GET" and path == "/api/scenario":
            return self._json(200, self._scenario_payload())

        if method == "GET" and path == "/api/doc":
            qs = parse_qs(parsed.query)
            doc_id = (qs.get("doc_id") or [""])[0]
            try:
                page = int((qs.get("page") or ["1"])[0])
            except ValueError:
                return self._json(400, {"error": "invalid_page"})
            chunk = self.bundle.doc_store.read_page(doc_id, page)
            if chunk is None:
                return self._json(404, {"error": "page_not_found"})
            return self._json(
                200,
                {
                    "doc_id": chunk.doc_id,
                    "title": chunk.title,
                    "page": chunk.page,
                    "text": chunk.text,
                },
            )

        if method == "POST" and path == "/api/ask":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._json(400, {"error": "invalid_json"})
            if not isinstance(req, dict):
                return self._json(400, {"error": "invalid_request"})

            question = str(req.get("question") or "").strip()
            route = str(req.get("route") or "b").lower()
            use_llm = bool(req.get("use_llm", self._has_llm()))

            if not question:
                return self._json(400, {"error": "empty_question", "message": "请输入查询问题。"})
            if route not in {"a", "b"}:
                return self._json(400, {"error": "invalid_route", "message": "route 仅支持 a 或 b。"})

            if route == "a":
                if self.llm is None:
                    return self._json(
                        409,
                        {
                            "error": "llm_not_configured",
                            "message": "路线 A 需要在线模型服务。请设置 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY 并加 --online 启动，或切换至路线 B（离线可用）。",
                        },
                    )
                agent = self.bundle.build_route_a(self.llm)
                return self._json(200, agent.ask(question).to_dict())

            try:
                agent_b = self.bundle.build_route_b(self.llm if use_llm else None)
            except ValueError as exc:
                return self._json(400, {"error": "route_b_unavailable", "message": str(exc)})
            return self._json(200, agent_b.ask(question).to_dict())

        return self._json(404, {"error": "not_found"})

    @staticmethod
    def _json(status: int, payload: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        return (
            status,
            {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )


def serve_workbench(app: WorkbenchApp, host: str = "127.0.0.1", port: int = 8080) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            status, headers, payload = app.handle(self.command, self.path, body=body)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _dispatch

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    print(f"AuditQuery Workbench listening on http://{host}:{port}/  (scenario={app.bundle.name})")
    with ThreadingHTTPServer((host, port), Handler) as server:
        server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start AuditQuery Workbench web server.")
    parser.add_argument("--scenario", default=str(ROOT / "examples" / "sales_audit"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--online", action="store_true", help="Enable OpenAIToolClient from env vars")
    args = parser.parse_args(argv)

    bundle = ScenarioBundle.from_dir(args.scenario)
    llm = OpenAIToolClient.from_env() if args.online or os.environ.get("LLM_API_KEY") else None
    app = WorkbenchApp(bundle, llm=llm)
    serve_workbench(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
