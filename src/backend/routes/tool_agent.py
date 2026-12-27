"""Route A: Minimal Tool-Calling Single-Agent (ReAct) over the Reusable Core.

Exposes 6 atomic tools to any OpenAI-compatible LLM:
1. ``list_docs``         — list available scenario documents and page counts
2. ``search_docs``       — hybrid BM25/CJK search returning verifiable citations
3. ``read_doc_page``     — read full text of a specific document page
4. ``inspect_schema``    — dynamically inspect tables, columns, and sample rows
5. ``run_readonly_sql``  — execute safe read-only SQL (supports JOIN/CTE/GROUP BY)
6. ``ask_clarification`` — pause and ask the user when scope/intent is ambiguous

Naturally handles pure Document QA, pure Data Query, and Cross-Source QA
(e.g., reading a business rule from docs and then running SQL against the DB).
"""

from __future__ import annotations

import json
import time
from typing import Any

from ..core.data_store import ReadonlyDataStore, SqlQueryResult, SqlSafetyError
from ..core.doc_store import DocumentStore
from ..core.types import (
    AgentAnswer,
    ChatMessage,
    ClarificationPrompt,
    EvidenceItem,
    LLMClient,
    ToolCallTrace,
    ToolSpec,
)

DEFAULT_SYSTEM_PROMPT = """你是一个面向具体业务场景的严谨智能问答与问数助手。
你只能依据通过工具检索到的文档内容和数据库只读查询结果作答，绝不编造数据或规则。

工作准则：
1. 如果问题涉及业务规则、口径定义或政策条款，先调用 list_docs / search_docs / read_doc_page 查证。
2. 如果问题需要统计、明细或对比数据，先调用 inspect_schema 了解表结构，再调用 run_readonly_sql 执行只读查询。
3. 如果问题同时涉及规则与数据（跨源问答），先查文档确认口径，再写 SQL 查数并综合回答。
4. 如果问题存在明显歧义且缺少关键筛选条件，调用 ask_clarification 向用户澄清。
5. 最终回答必须清晰标注数据结果与文档引用（如 [doc_id p.N]）；若无证据支持，明确拒答。
"""


def build_route_a_tools() -> tuple[ToolSpec, ...]:
    return (
        ToolSpec(
            name="list_docs",
            description="列出当前场景可用的文档列表及页数。",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        ToolSpec(
            name="search_docs",
            description="按关键词在场景文档中检索相关段落，返回带页码的证据。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或短语"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            name="read_doc_page",
            description="读取指定文档的某一页/节完整内容。",
            parameters={
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string"},
                    "page": {"type": "integer", "minimum": 1},
                },
                "required": ["doc_id", "page"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            name="inspect_schema",
            description="查看可用数据表、字段类型、行数和样例行。不传 table 时返回所有表。",
            parameters={
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "可选，指定单个表名"},
                },
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            name="run_readonly_sql",
            description="执行受安全门保护的只读 SQLite 查询（支持 SELECT / JOIN / GROUP BY / WITH）。",
            parameters={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "只读 SELECT 或 WITH 查询语句"},
                },
                "required": ["sql"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            name="ask_clarification",
            description="当用户问题存在歧义或缺少必要条件时，暂停执行并向用户发出澄清提问。",
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "向用户提出的澄清问题"},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选的候选项列表",
                    },
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        ),
    )


class ToolCallingAgent:
    """Route A: bounded ReAct tool-calling agent over Reusable Core."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        data_store: ReadonlyDataStore | None = None,
        doc_store: DocumentStore | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        max_steps: int = 6,
    ) -> None:
        self.llm = llm
        self.data_store = data_store
        self.doc_store = doc_store
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.tools = build_route_a_tools()

    def ask(self, question: str) -> AgentAnswer:
        messages: list[ChatMessage] = [
            ChatMessage(role="system", content=self.system_prompt),
            ChatMessage(role="user", content=question.strip()),
        ]
        traces: list[ToolCallTrace] = []
        citations: list[EvidenceItem] = []
        last_sql: SqlQueryResult | None = None

        for _step in range(self.max_steps):
            response = self.llm.chat(messages, tools=self.tools, temperature=0.0)
            if not response.tool_calls:
                text = response.content.strip()
                if not text:
                    return AgentAnswer(
                        status="refused",
                        route="route_a",
                        answer="未能基于当前资料生成有效回答。",
                        citations=tuple(citations),
                        trace=tuple(traces),
                    )
                return AgentAnswer(
                    status="answered",
                    route="route_a",
                    answer=text,
                    sql=last_sql.executed_sql if last_sql else None,
                    columns=last_sql.columns if last_sql else (),
                    rows=last_sql.rows if last_sql else (),
                    citations=tuple(citations),
                    trace=tuple(traces),
                )

            messages.append(
                ChatMessage(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls,
                )
            )
            for call in response.tool_calls:
                if call.name == "ask_clarification":
                    clar_q = str(call.arguments.get("question") or "请补充更具体的查询条件。")
                    raw_opts = call.arguments.get("options") or []
                    opts = tuple(str(o) for o in raw_opts if str(o).strip())
                    traces.append(
                        ToolCallTrace(
                            tool=call.name,
                            arguments=call.arguments,
                            ok=True,
                            duration_ms=0.0,
                            summary=f"clarification: {clar_q}",
                        )
                    )
                    return AgentAnswer(
                        status="clarification_required",
                        route="route_a",
                        answer=clar_q,
                        clarification=ClarificationPrompt(question=clar_q, options=opts),
                        citations=tuple(citations),
                        trace=tuple(traces),
                    )

                tool_output, sql_res, new_cites, trace = self._execute_tool(call.name, call.arguments)
                traces.append(trace)
                if sql_res is not None:
                    last_sql = sql_res
                citations.extend(new_cites)
                messages.append(
                    ChatMessage(
                        role="tool",
                        name=call.name,
                        tool_call_id=call.call_id,
                        content=json.dumps(tool_output, ensure_ascii=False),
                    )
                )

        return AgentAnswer(
            status="refused",
            route="route_a",
            answer=f"已达到最大推理步数上限（{self.max_steps} 步），未能完成回答，请缩小问题范围。",
            sql=last_sql.executed_sql if last_sql else None,
            columns=last_sql.columns if last_sql else (),
            rows=last_sql.rows if last_sql else (),
            citations=tuple(citations),
            trace=tuple(traces),
            metadata={"reason": "max_steps_exceeded"},
        )

    def _execute_tool(
        self, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], SqlQueryResult | None, list[EvidenceItem], ToolCallTrace]:
        t0 = time.perf_counter()
        try:
            if name == "list_docs":
                docs = self.doc_store.list_docs() if self.doc_store else []
                ms = (time.perf_counter() - t0) * 1000
                return (
                    {"docs": docs},
                    None,
                    [],
                    ToolCallTrace(name, args, True, ms, f"{len(docs)} doc(s)"),
                )

            if name == "search_docs":
                if self.doc_store is None:
                    raise RuntimeError("No document store configured")
                query = str(args.get("query") or "")
                top_k = int(args.get("top_k") or 5)
                hits = self.doc_store.search(query, top_k=top_k)
                ms = (time.perf_counter() - t0) * 1000
                return (
                    {"hits": [h.to_dict() for h in hits]},
                    None,
                    hits,
                    ToolCallTrace(name, args, True, ms, f"{len(hits)} hit(s)"),
                )

            if name == "read_doc_page":
                if self.doc_store is None:
                    raise RuntimeError("No document store configured")
                doc_id = str(args.get("doc_id") or "")
                page = int(args.get("page") or 1)
                chunk = self.doc_store.read_page(doc_id, page)
                ms = (time.perf_counter() - t0) * 1000
                if chunk is None:
                    return (
                        {"error": f"Page not found: {doc_id} p.{page}"},
                        None,
                        [],
                        ToolCallTrace(name, args, False, ms, "not found", "page_not_found"),
                    )
                ev = EvidenceItem("doc", chunk.doc_id, f"p.{chunk.page}", chunk.text[:400])
                return (
                    {"doc_id": chunk.doc_id, "page": chunk.page, "text": chunk.text},
                    None,
                    [ev],
                    ToolCallTrace(name, args, True, ms, f"read {doc_id} p.{page}"),
                )

            if name == "inspect_schema":
                if self.data_store is None:
                    raise RuntimeError("No data store configured")
                table = args.get("table")
                schema = self.data_store.inspect_schema(str(table) if table else None)
                ms = (time.perf_counter() - t0) * 1000
                return (
                    {"schema": schema},
                    None,
                    [],
                    ToolCallTrace(name, args, True, ms, f"{len(schema)} table(s)"),
                )

            if name == "run_readonly_sql":
                if self.data_store is None:
                    raise RuntimeError("No data store configured")
                sql = str(args.get("sql") or "")
                res = self.data_store.execute_readonly(sql)
                ms = (time.perf_counter() - t0) * 1000
                ev = EvidenceItem(
                    source_type="sql",
                    source_id=",".join(res.tables_read) or "sql",
                    location=f"{len(res.rows)} rows",
                    snippet=res.executed_sql,
                )
                return (
                    {
                        "columns": list(res.columns),
                        "rows": [list(r) for r in res.rows[:50]],
                        "row_count": len(res.rows),
                        "truncated": res.truncated,
                    },
                    res,
                    [ev],
                    ToolCallTrace(name, args, True, ms, f"{len(res.rows)} row(s)"),
                )

            raise RuntimeError(f"Unknown tool: {name}")
        except (SqlSafetyError, RuntimeError, ValueError, TypeError) as exc:
            ms = (time.perf_counter() - t0) * 1000
            return (
                {"error": str(exc)},
                None,
                [],
                ToolCallTrace(name, args, False, ms, "tool error", str(exc)),
            )
