"""Minimal HTTP workbench server for the Reusable Core + Route A / Route B.

Starts in a completely empty state by default (zero preloaded internal data)
unless ``--scenario`` is explicitly provided. Users can import local data
tables (.csv/.sqlite/.db) and documents (.md/.txt/.pdf) directly from the UI.

Usage:
    $env:PYTHONPATH = "src"
    python -m backend.routes.web --port 8080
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
import tempfile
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


def _clean_doc_text(text: str) -> str:
    lines = []
    for raw in text.splitlines():
        line = re.sub(r"^\s*#{1,6}\s+", "", raw).strip()
        line = line.replace("`", "")
        if line:
            lines.append(line)
    return "\n".join(lines)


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

    def _column_labels(self) -> dict[str, str]:
        labels: dict[str, str] = {}
        if self.bundle.semantic_model is not None:
            for m in self.bundle.semantic_model.metrics.values():
                labels[m.name] = f"{m.label}（{m.unit}）" if m.unit else m.label
            for d in self.bundle.semantic_model.dimensions.values():
                labels[d.name] = d.label
        return labels

    def _scenario_payload(self) -> dict[str, Any]:
        with self._lock:
            schema = self.bundle.data_store.inspect_schema(sample_rows=2) if self.bundle.data_store else {}
            docs = self.bundle.doc_store.list_docs()
            semantic = self.bundle.semantic_model.catalog_summary() if self.bundle.semantic_model else None
            tables_summary = {
                name: {
                    "row_count": info["row_count"],
                    "column_count": len(info["columns"]),
                    "columns": info["columns"],
                }
                for name, info in schema.items()
            }
            return {
                "name": self.bundle.name,
                "has_materials": bool(tables_summary or docs),
                "online_configured": self._has_llm(),
                "tables": tables_summary,
                "docs": docs,
                "semantic": semantic,
                "column_labels": self._column_labels(),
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
            return self._json(200, {"status": "ok"})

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
                    "text": _clean_doc_text(chunk.text),
                },
            )

        if method == "POST" and path == "/api/upload":
            return self._handle_upload(body)

        if method == "POST" and path == "/api/ask":
            return self._handle_ask(body)

        return self._json(404, {"error": "not_found"})

    def _handle_ask(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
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
            return self._json(400, {"error": "empty_question", "message": "请输入你想了解的问题。"})
        if route not in {"a", "b"}:
            return self._json(400, {"error": "invalid_route", "message": "不支持的查询模式。"})

        with self._lock:
            has_tables = bool(self.bundle.data_store and self.bundle.data_store.list_tables())
            has_docs = bool(self.bundle.doc_store.list_docs())
            if not has_tables and not has_docs:
                return self._json(
                    200,
                    {
                        "status": "refused",
                        "route": "route_b",
                        "answer": "当前尚未导入任何资料。请先点击右上角「+ 导入本地资料」，添加数据表格或文档后再提问。",
                        "columns": [],
                        "rows": [],
                        "citations": [],
                        "column_labels": {},
                    },
                )

            if route == "a":
                if self.llm is None:
                    return self._json(
                        409,
                        {
                            "error": "llm_not_configured",
                            "message": "自由分析模式需要连接在线大模型服务。当前未配置模型服务，请先切换至「标准查询」模式，或在启动时配置模型接口。",
                        },
                    )
                agent = self.bundle.build_route_a(self.llm)
                payload = agent.ask(question).to_dict()
                payload["column_labels"] = self._column_labels()
                return self._json(200, payload)

            # Route B: semantic model if available; otherwise natural doc search fallback.
            if self.bundle.semantic_model is not None and has_tables:
                agent_b = self.bundle.build_route_b(self.llm if use_llm else None)
                res = agent_b.ask(question)
                payload = res.to_dict()
                labels = self._column_labels()
                payload["column_labels"] = labels
                if res.status == "answered" and res.rows and res.columns:
                    metric_name = res.metadata.get("metric")
                    mdef = self.bundle.semantic_model.metrics.get(str(metric_name))
                    if mdef:
                        dim_labels = [labels.get(c, c) for c in res.columns[:-1]]
                        if dim_labels:
                            payload["answer"] = (
                                f"已按「{'、'.join(dim_labels)}」为你统计「{mdef.label}」（{mdef.description}），"
                                f"共 {len(res.rows)} 项结果，详见下方明细表。"
                            )
                        else:
                            unit = f" {mdef.unit}" if mdef.unit else ""
                            payload["answer"] = (
                                f"「{mdef.label}」的统计结果为 {res.rows[0][0]}{unit}（{mdef.description}）。"
                            )
                for c in payload.get("citations", []):
                    if c.get("source_type") == "doc":
                        c["snippet"] = _clean_doc_text(str(c.get("snippet") or ""))
                return self._json(200, payload)

            # Fallback when user uploaded raw docs/tables without a semantic model.
            doc_hits = self.bundle.doc_store.search(question, top_k=3)
            if doc_hits:
                clean_cites = []
                for h in doc_hits:
                    d = h.to_dict()
                    d["snippet"] = _clean_doc_text(d["snippet"])
                    clean_cites.append(d)
                return self._json(
                    200,
                    {
                        "status": "answered",
                        "route": "route_b",
                        "answer": f"在已导入的文档中找到 {len(clean_cites)} 处相关说明，请查看下方原文依据。",
                        "columns": [],
                        "rows": [],
                        "citations": clean_cites,
                        "column_labels": {},
                    },
                )

            return self._json(
                200,
                {
                    "status": "refused",
                    "route": "route_b",
                    "answer": "暂未在已导入的文档中检索到相关内容。如需对刚导入的原始数据表做自由问答，请配置在线大模型后切换至「自由分析」模式。",
                    "columns": [],
                    "rows": [],
                    "citations": [],
                    "column_labels": {},
                },
            )

    def _handle_upload(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        if len(body) > MAX_UPLOAD_BYTES * 2:
            return self._json(413, {"error": "upload_too_large", "message": "文件过大，单个文件上限 16MB。"})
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
                            "message": f"暂不支持该文件格式（{suffix or raw_name}），请导入表格文件或文档资料。",
                        },
                    )
                try:
                    raw_bytes = base64.b64decode(content_b64, validate=True)
                except ValueError:
                    return self._json(400, {"error": "invalid_base64", "message": f"文件 {raw_name} 读取失败。"})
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


def _prepare_runtime_workspace(source_scenario: Path | None, workspace_dir: Path | None) -> Path:
    if source_scenario is None:
        target = workspace_dir.resolve() if workspace_dir else Path(tempfile.mkdtemp(prefix="auditquery-empty-"))
        (target / "data").mkdir(parents=True, exist_ok=True)
        (target / "docs").mkdir(parents=True, exist_ok=True)
        return target
    if workspace_dir is None:
        return source_scenario.resolve()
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

    print(f"AuditQuery Workbench listening on http://{host}:{port}/")
    with ThreadingHTTPServer((host, port), Handler) as server:
        server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start AuditQuery Workbench web server.")
    parser.add_argument("--scenario", default=None, help="Optional initial scenario directory; empty if omitted")
    parser.add_argument("--workspace", default=None, help="Writable directory for local file uploads")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--online", action="store_true", help="Enable OpenAIToolClient from env vars")
    args = parser.parse_args(argv)

    source = Path(args.scenario).resolve() if args.scenario else None
    active_dir = _prepare_runtime_workspace(source, Path(args.workspace) if args.workspace else None)
    bundle = ScenarioBundle.from_dir(active_dir)
    llm = OpenAIToolClient.from_env() if args.online or os.environ.get("LLM_API_KEY") else None
    app = WorkbenchApp(bundle, llm=llm, upload_dir=active_dir)
    serve_workbench(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
