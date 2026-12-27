"""Tests for the scenario-agnostic Reusable Core, Route A (Tool-Calling), and Route B (Semantic Layer)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence
import unittest

from backend.core import (
    ChatMessage,
    DocumentStore,
    LLMToolResponse,
    ReadonlyDataStore,
    SqlSafetyError,
    ToolCallRequest,
    ToolSpec,
)
from backend.routes import (
    MetricQueryIntent,
    ScenarioBundle,
    SemanticSqlCompiler,
    SemanticValidationError,
    ToolCallingAgent,
)
from backend.routes.semantic_route import FilterClause
from backend.routes.web import WorkbenchApp

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_SCENARIO = ROOT / "examples" / "sales_audit"


class _ScriptedLLM:
    """Deterministic mock LLMClient that replays scripted responses."""

    def __init__(self, responses: list[LLMToolResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[ChatMessage]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        json_mode: bool = False,
        temperature: float = 0.0,
    ) -> LLMToolResponse:
        del tools, json_mode, temperature
        self.calls.append(list(messages))
        if not self._responses:
            raise AssertionError("ScriptedLLM ran out of responses")
        return self._responses.pop(0)


class ReusableCoreTests(unittest.TestCase):
    def test_csv_autoload_and_safe_multi_table_join(self) -> None:
        store = ReadonlyDataStore.from_csv_dir(EXAMPLE_SCENARIO / "data")
        self.assertEqual(store.list_tables(), ["customers", "orders"])
        schema = store.inspect_schema()
        self.assertEqual(schema["customers"]["row_count"], 6)
        self.assertEqual(schema["orders"]["row_count"], 10)

        # Safe JOIN + GROUP BY + CTE works.
        res = store.execute_readonly(
            "WITH paid AS (SELECT customer_id, amount_cny FROM orders WHERE status = 'completed') "
            "SELECT c.region, SUM(p.amount_cny) AS total "
            "FROM paid p JOIN customers c ON p.customer_id = c.customer_id "
            "GROUP BY c.region ORDER BY total DESC"
        )
        self.assertEqual(res.columns, ("region", "total"))
        self.assertEqual(res.rows[0], ("East", 235000))
        self.assertEqual(set(res.tables_read), {"customers", "orders"})

    def test_sql_safety_gate_blocks_writes_ddl_pragma_comments_and_multistmt(self) -> None:
        store = ReadonlyDataStore.from_csv_dir(EXAMPLE_SCENARIO / "data")
        bad_queries = [
            "DELETE FROM orders",
            "DROP TABLE orders",
            "INSERT INTO customers VALUES ('C9','X','East','VIP')",
            "PRAGMA table_info(orders)",
            "SELECT * FROM orders; DROP TABLE orders",
            "SELECT * FROM orders -- comment",
            "SELECT * FROM sqlite_master",
            "SELECT load_extension('evil') FROM orders",
        ]
        for sql in bad_queries:
            with self.subTest(sql=sql):
                with self.assertRaises(SqlSafetyError):
                    store.execute_readonly(sql)

    def test_document_store_cjk_search_and_page_read(self) -> None:
        docs = DocumentStore.from_dir(EXAMPLE_SCENARIO / "docs")
        listing = docs.list_docs()
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["doc_id"], "sales_policy")

        hits = docs.search("净收入 退款 口径")
        self.assertTrue(hits)
        self.assertEqual(hits[0].source_id, "sales_policy")
        self.assertIn("completed", hits[0].snippet)

        page = docs.read_page("sales_policy", 1)
        self.assertIsNotNone(page)
        assert page is not None
        self.assertIn("销售审计", page.text)


class RouteAToolCallingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = ScenarioBundle.from_dir(EXAMPLE_SCENARIO)

    def test_cross_source_doc_and_sql_reasoning(self) -> None:
        llm = _ScriptedLLM([
            # Step 1: check policy doc for VIP threshold
            LLMToolResponse(
                content="",
                tool_calls=(ToolCallRequest("c1", "search_docs", {"query": "高价值客户 审计 150,000"}),),
            ),
            # Step 2: inspect schema + run multi-table SQL
            LLMToolResponse(
                content="",
                tool_calls=(
                    ToolCallRequest("c2", "inspect_schema", {}),
                    ToolCallRequest(
                        "c3",
                        "run_readonly_sql",
                        {
                            "sql": (
                                "SELECT c.customer_name, SUM(o.amount_cny) AS total "
                                "FROM orders o JOIN customers c ON o.customer_id = c.customer_id "
                                "WHERE c.tier = 'VIP' AND o.status = 'completed' "
                                "GROUP BY c.customer_name HAVING total >= 150000 ORDER BY total DESC"
                            )
                        },
                    ),
                ),
            ),
            # Step 3: grounded final answer
            LLMToolResponse(
                content="根据 [sales_policy p.3] 规则，累计已完成订单达 150,000 元的 VIP 客户有 3 家：华东科技（200,000 元）、华北能源（155,000 元）、华南电子（150,000 元）。"
            ),
        ])
        agent = self.bundle.build_route_a(llm)
        result = agent.ask("按照财务复核规则，哪些 VIP 客户需要单独列示？")
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.route, "route_a")
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(result.rows[0], ("华东科技", 200000))
        self.assertTrue(any(c.source_type == "doc" for c in result.citations))
        self.assertTrue(any(c.source_type == "sql" for c in result.citations))
        self.assertEqual(len(result.trace), 3)

    def test_malicious_sql_is_blocked_and_agent_recovers(self) -> None:
        llm = _ScriptedLLM([
            LLMToolResponse(
                content="",
                tool_calls=(ToolCallRequest("c1", "run_readonly_sql", {"sql": "DROP TABLE orders"}),),
            ),
            LLMToolResponse(
                content="",
                tool_calls=(ToolCallRequest("c2", "run_readonly_sql", {"sql": "SELECT COUNT(*) AS cnt FROM orders"}),),
            ),
            LLMToolResponse(content="订单表共有 10 条记录。"),
        ])
        agent = self.bundle.build_route_a(llm)
        result = agent.ask("统计订单数")
        self.assertEqual(result.status, "answered")
        self.assertFalse(result.trace[0].ok)
        self.assertTrue(result.trace[1].ok)
        self.assertEqual(result.rows, ((10,),))

    def test_clarification_tool_pauses_cleanly(self) -> None:
        llm = _ScriptedLLM([
            LLMToolResponse(
                content="",
                tool_calls=(
                    ToolCallRequest(
                        "c1",
                        "ask_clarification",
                        {"question": "请问您要查询净收入还是退款金额？", "options": ["净收入", "退款金额"]},
                    ),
                ),
            )
        ])
        agent = self.bundle.build_route_a(llm)
        result = agent.ask("帮我看下华东的金额")
        self.assertEqual(result.status, "clarification_required")
        self.assertIsNotNone(result.clarification)
        assert result.clarification is not None
        self.assertEqual(result.clarification.options, ("净收入", "退款金额"))

    def test_max_steps_guard_refuses_infinite_loop(self) -> None:
        llm = _ScriptedLLM([
            LLMToolResponse(content="", tool_calls=(ToolCallRequest("c1", "list_docs", {}),)),
            LLMToolResponse(content="", tool_calls=(ToolCallRequest("c2", "list_docs", {}),)),
        ])
        agent = self.bundle.build_route_a(llm, max_steps=2)
        result = agent.ask("一直查文档")
        self.assertEqual(result.status, "refused")
        self.assertEqual(result.metadata.get("reason"), "max_steps_exceeded")


class RouteBSemanticLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = ScenarioBundle.from_dir(EXAMPLE_SCENARIO)
        assert self.bundle.semantic_model is not None
        self.compiler = SemanticSqlCompiler(self.bundle.semantic_model)

    def test_deterministic_compiler_generates_parameterized_join_sql(self) -> None:
        intent = MetricQueryIntent(
            metric="营收",  # synonym -> net_revenue
            dimensions=("region",),
            filters=(FilterClause(dimension="tier", op="=", value="VIP"),),
        )
        compiled = self.compiler.compile(intent)
        self.assertIn('LEFT JOIN "customers" ON orders.customer_id = customers.customer_id', compiled.sql)
        self.assertIn("orders.status = 'completed'", compiled.sql)
        self.assertIn('"customers"."tier" = ?', compiled.sql)
        self.assertEqual(compiled.params, ("VIP",))

    def test_compiler_rejects_unknown_metric_or_bad_operator(self) -> None:
        with self.assertRaises(SemanticValidationError):
            self.compiler.compile(MetricQueryIntent(metric="non_existent"))
        with self.assertRaises(SemanticValidationError):
            self.compiler.compile(
                MetricQueryIntent(
                    metric="net_revenue",
                    filters=(FilterClause(dimension="region", op="DROP", value="East"),),
                )
            )

    def test_offline_route_b_end_to_end_with_doc_grounding(self) -> None:
        agent = self.bundle.build_route_b(llm=None)
        result = agent.ask("按地区统计净收入口径")
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.route, "route_b")
        self.assertEqual(result.columns, ("region", "net_revenue"))
        # East: 120000+80000+35000=235000, South: 150000+40000=190000, North: 95000+60000=155000
        self.assertEqual(result.rows, (("East", 235000.0), ("South", 190000.0), ("North", 155000.0)))
        self.assertTrue(any(c.source_type == "semantic" for c in result.citations))
        self.assertTrue(any(c.source_type == "doc" and c.source_id == "sales_policy" for c in result.citations))

    def test_llm_intent_extraction_route_b_never_executes_raw_sql(self) -> None:
        llm = _ScriptedLLM([
            LLMToolResponse(
                content=json.dumps(
                    {
                        "metric": "net_revenue",
                        "dimensions": ["region"],
                        "filters": [{"dimension": "tier", "op": "=", "value": "VIP"}],
                        "need_doc_context": True,
                    },
                    ensure_ascii=False,
                )
            )
        ])
        agent = self.bundle.build_route_b(llm=llm)
        result = agent.ask("各地区 VIP 客户的净收入是多少？")
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.rows, (("East", 200000.0), ("North", 155000.0), ("South", 150000.0)))


class WorkbenchWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = ScenarioBundle.from_dir(EXAMPLE_SCENARIO)
        self.app = WorkbenchApp(self.bundle, llm=None)

    def test_static_assets_and_scenario_inventory_endpoints(self) -> None:
        for path, mime in (
            ("/", "text/html"),
            ("/styles.css", "text/css"),
            ("/app.js", "text/javascript"),
        ):
            status, headers, body = self.app.handle("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(mime, headers["Content-Type"])
            self.assertTrue(len(body) > 100)

        status, _, body = self.app.handle("GET", "/api/scenario")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["name"], "sales_audit")
        self.assertIn("orders", data["tables"])
        self.assertEqual(len(data["docs"]), 1)
        self.assertEqual(len(data["semantic"]["metrics"]), 4)

        status, _, body = self.app.handle("GET", "/api/doc?doc_id=sales_policy&page=2")
        self.assertEqual(status, 200)
        doc = json.loads(body.decode("utf-8"))
        self.assertIn("净收入", doc["text"])

    def test_ask_route_b_offline_and_route_a_requires_llm(self) -> None:
        req_b = json.dumps({"route": "b", "question": "按地区统计净收入口径"}).encode("utf-8")
        status, _, body = self.app.handle("POST", "/api/ask", body=req_b)
        self.assertEqual(status, 200)
        res = json.loads(body.decode("utf-8"))
        self.assertEqual(res["status"], "answered")
        self.assertEqual(res["rows"][0], ["East", 235000.0])

        req_a = json.dumps({"route": "a", "question": "统计订单数"}).encode("utf-8")
        status, _, body = self.app.handle("POST", "/api/ask", body=req_a)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "llm_not_configured")

    def test_upload_local_csv_and_md_hot_reloads_scenario(self) -> None:
        import base64
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            shutil.copytree(EXAMPLE_SCENARIO, ws)
            app = WorkbenchApp(ScenarioBundle.from_dir(ws), llm=None, upload_dir=ws)

            csv_bytes = b"sku,price\nA1,99\nA2,199\n"
            md_bytes = "# 退货政策\n7天无理由退货。\n".encode("utf-8")
            payload = json.dumps({
                "files": [
                    {"name": "products.csv", "content_base64": base64.b64encode(csv_bytes).decode("ascii")},
                    {"name": "return_policy.md", "content_base64": base64.b64encode(md_bytes).decode("ascii")},
                ]
            }).encode("utf-8")

            status, _, body = app.handle("POST", "/api/upload", body=payload)
            self.assertEqual(status, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertIn("products", data["scenario"]["tables"])
            doc_ids = [d["doc_id"] for d in data["scenario"]["docs"]]
            self.assertIn("return_policy", doc_ids)

    def test_empty_initial_workspace_has_zero_internal_info(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "empty"
            (ws / "data").mkdir(parents=True)
            (ws / "docs").mkdir(parents=True)
            app = WorkbenchApp(ScenarioBundle.from_dir(ws), llm=None, upload_dir=ws)

            status, _, body = app.handle("GET", "/api/scenario")
            self.assertEqual(status, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertFalse(data["has_materials"])
            self.assertEqual(data["tables"], {})
            self.assertEqual(data["docs"], [])
            self.assertIsNone(data["semantic"])

            req = json.dumps({"route": "b", "question": "你好"}).encode("utf-8")
            status, _, body = app.handle("POST", "/api/ask", body=req)
            self.assertEqual(status, 200)
            self.assertIn("尚未导入", json.loads(body.decode("utf-8"))["answer"])


if __name__ == "__main__":
    unittest.main()
