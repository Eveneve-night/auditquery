"""Minimal HTTP workbench server for the Reusable Core + Route A / Route B.

Supports:
- Serving the customer-facing minimalist workbench UI
- Querying via Route B (standard metric口径) or Route A (free tool-calling)
- Uploading local data/doc files (.csv, .sqlite, .db, .md, .txt, .pdf) directly
  from the browser into a local workspace directory with live hot-reload.

Usage:
    $env:PYTHONPATH = "src"
    python -m backend.routes.web --scenario examples/sales_audit --port 8080
"""

from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import threading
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
DATA_EXTS = frozenset({".csv", ".sqlite", ".sqlite3", ".db"})
DOC_EXTS = frozenset({".md", ".txt", ".pdf"})
MAX_UPLOAD_BYTES = 16 * 1024 * 1024


def _safe_filename(name: str) -> str:
    base = Path(name).name.strip()
    stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", Path(base).stem).strip("._") or "file"
    suffix = Path(base).suffix.lower()
    return f"{stem}{suffix}"


class WorkbenchApp:
    """Framework-free HTTP dispatcher for the customer-facing workbench UI."""

    def __init__(
        self,
        bundle: ScenarioBundle,
        *,
        llm: LLMClient | None = None,
        static_dir: Path = STATIC_DIR,
        upload_dir: Path | None = None,
    ) -> None:
        self.bundle = bundle
        self.llm = llm
        self.static_dir = static_dir
        self._upload_dir = Path(upload_dir).resolve() if upload_dir else None
        self._lock = threading.RLock()

    def _has_llm(self) -> bool:
        return self.llm is not None

    def _ensure_upload_workspace(self) -> Path:
        if self._upload_dir is None:
            self._upload_dir = self.bundle.root
        (self._upload_dir / "data").mkdir(parents=True, exist_ok=True)
        (self._upload_dir / "docs").mkdir(parents=True, exist_ok=True)
        return self._upload_dir

    def _scenario_payload(self) -> dict[str, Any]:
        with self._lock:
            schema = self.bundle.data_store.inspect_schema(sample_rows=2) if self.bundle.data_store else {}
            docs = self.bundle.doc_store.list_docs()
            semantic = self.bundle.semantic_model.catalog_summary() if self.bundle.semantic_model else None
            return {
                "name": self.bundle.name,
                "online_configured": self._has_llm(),
                "routes": {
                    "a": {"available": self._has_llm(), "label": "自由分析"},
                    "b": {"available": self.bundle.semantic_model is not None, "label": "标准口径"},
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
            with self._lock:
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

        if method == "POST" and path == "/api/upload":
            return self._handle_upload(body)

        if method == "POST" and path == "/api/ask":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._json(400, {"error": "invalid_json", "message": "请求格式无效。"})
            if not isinstance(req, dict):
                return self._json(400, {"error": "invalid_request", "message": "请求格式无效。"})

            question = str(req.get("question") or "").strip()
            route = str(req.get("route") or "b").lower()
            use_llm = bool(req.get("use_llm", self._has_llm()))

            if not question:
                return self._json(400, {"error": "empty_question", "message": "请输入问题。"})
            if route not in {"a", "b"}:
                return self._json(400, {"error": "invalid_route", "message": "不支持的查询模式。"})

            with self._lock:
                if route == "a":
                    if self.llm is None:
                        return self._json(
                            409,
                            {
                                "error": "llm_not_configured",
                                "message": "自由分析模式需要配置在线模型（LLM_BASE_URL / LLM_MODEL / LLM_API_KEY），当前请使用「标准口径」模式。",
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

    def _handle_upload(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        if len(body) > MAX_UPLOAD_BYTES * 2:
            return self._json(413, {"error": "upload_too_large", "message": "文件过大，单次上限 16MB。"})
        try:
            req = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json(400, {"error": "invalid_json", "message": "上传数据格式无效。"})

        files = req.get("files") if isinstance(req, dict) else None
        if not isinstance(files, list) or not files:
            return self._json(400, {"error": "no_files", "message": "请选择至少一个本地文件。"})

        saved: list[dict[str, str]] = []
        with self._lock:
            workspace = self._ensure_upload_workspace()
            for item in files:
                if not isinstance(item, dict):
                    continue
                raw_name = str(item.get("name") or "").strip()
                content_b64 = str(item.get("content_base64") or "")
                safe_name = _safe_filename(raw_name)
                suffix = Path(safe_name).suffix.lower()
                if suffix in DATA_EXTS:
                    dest_dir = workspace / "data"
                    kind = "data"
                elif suffix in DOC_EXTS:
                    dest_dir = workspace / "docs"
                    kind = "doc"
                else:
                    return self._json(
                        400,
                        {
                            "error": "unsupported_file_type",
                            "message": f"暂不支持 {suffix or raw_name}，支持 CSV / SQLite / Markdown / TXT / PDF。",
                        },
                    )
                try:
                    raw_bytes = base64.b64decode(content_b64, validate=True)
                except ValueError:
                    return self._json(400, {"error": "invalid_base64", "message": f"文件 {raw_name} 编码无效。"})
                if len(raw_bytes) > MAX_UPLOAD_BYTES:
                    return self._json(413, {"error": "upload_too_large", "message": f"文件 {raw_name} 超过 16MB 限制。"})
                (dest_dir / safe_name).write_bytes(raw_bytes)
                saved.append({"name": safe_name, "kind": kind})

            self.bundle = ScenarioBundle.from_dir(workspace)

        return self._json(200, {"saved": saved, "scenario": self._scenario_payload()})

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


def _prepare_runtime_workspace(source_scenario: Path, workspace_dir: Path | None) -> Path:
    if workspace_dir is None:
        return source_scenario
    target = workspace_dir.resolve()
    if not target.exists():
        shutil.copytree(source_scenario, target)
    return target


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
    parser.add_argument("--workspace", default=None, help="Writable copy dir for local file uploads")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--online", action="store_true", help="Enable OpenAIToolClient from env vars")
    args = parser.parse_args(argv)

    source = Path(args.scenario).resolve()
    active_dir = _prepare_runtime_workspace(source, Path(args.workspace) if args.workspace else None)
    bundle = ScenarioBundle.from_dir(active_dir)
    llm = OpenAIToolClient.from_env() if args.online or os.environ.get("LLM_API_KEY") else None
    app = WorkbenchApp(bundle, llm=llm, upload_dir=active_dir)
    serve_workbench(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
