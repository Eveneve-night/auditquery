"""Route B: Semantic Layer Driven Deterministic Metric QA + Doc Grounding.

Core idea (First Principles for zero-hallucination business metrics):
- The LLM NEVER writes arbitrary SQL.
- Business metrics, dimensions, joins, default filters, and doc references are
  declared once in a scenario ``semantic_model.json`` file.
- At query time:
  1. LLM (or deterministic rule fallback) extracts a strict ``MetricQueryIntent``
     JSON: ``{metric, dimensions, filters, order_by, limit, need_doc_context}``.
  2. ``SemanticSqlCompiler`` validates every identifier/operator against the
     ``SemanticModel`` and compiles 100% parameterized SQL (``?`` placeholders).
  3. ``ReadonlyDataStore`` executes the compiled SQL under C-level authorizer.
  4. ``DocumentStore`` attaches policy/definition evidence for the metric.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence

from ..core.data_store import ReadonlyDataStore
from ..core.doc_store import DocumentStore
from ..core.types import (
    AgentAnswer,
    ChatMessage,
    ClarificationPrompt,
    EvidenceItem,
    LLMClient,
    ToolCallTrace,
)

_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ALLOWED_OPS = frozenset({"=", "!=", ">", ">=", "<", "<=", "in", "like"})


class SemanticValidationError(ValueError):
    """Raised when a semantic model or metric query intent is invalid."""


@dataclass(frozen=True)
class JoinDef:
    table: str
    on: str
    join_type: str = "LEFT"


@dataclass(frozen=True)
class MetricDef:
    name: str
    label: str
    description: str
    table: str
    sql_expr: str
    default_filters: tuple[str, ...] = ()
    unit: str = ""
    doc_ref: str | None = None


@dataclass(frozen=True)
class DimensionDef:
    name: str
    label: str
    table: str
    column: str
    description: str = ""
    allowed_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class SemanticModel:
    name: str
    description: str
    base_tables: tuple[str, ...]
    joins: Mapping[tuple[str, str], JoinDef]
    metrics: Mapping[str, MetricDef]
    dimensions: Mapping[str, DimensionDef]
    synonyms: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str | Path) -> "SemanticModel":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SemanticModel":
        joins: dict[tuple[str, str], JoinDef] = {}
        for j in data.get("joins", []):
            jtype = str(j.get("type", "LEFT")).upper()
            if jtype not in {"LEFT", "INNER"}:
                raise SemanticValidationError(f"Unsupported join type: {jtype}")
            src, dst = str(j["from_table"]), str(j["to_table"])
            if not _SAFE_IDENT.fullmatch(src) or not _SAFE_IDENT.fullmatch(dst):
                raise SemanticValidationError("Invalid table identifier in join")
            joins[(src, dst)] = JoinDef(table=dst, on=str(j["on"]), join_type=jtype)

        metrics: dict[str, MetricDef] = {}
        for m in data.get("metrics", []):
            mdef = MetricDef(
                name=str(m["name"]),
                label=str(m.get("label", m["name"])),
                description=str(m.get("description", "")),
                table=str(m["table"]),
                sql_expr=str(m["sql_expr"]),
                default_filters=tuple(str(f) for f in m.get("default_filters", [])),
                unit=str(m.get("unit", "")),
                doc_ref=str(m["doc_ref"]) if m.get("doc_ref") else None,
            )
            if not _SAFE_IDENT.fullmatch(mdef.name) or not _SAFE_IDENT.fullmatch(mdef.table):
                raise SemanticValidationError(f"Invalid metric definition: {mdef.name}")
            metrics[mdef.name] = mdef

        dimensions: dict[str, DimensionDef] = {}
        for d in data.get("dimensions", []):
            ddef = DimensionDef(
                name=str(d["name"]),
                label=str(d.get("label", d["name"])),
                table=str(d["table"]),
                column=str(d["column"]),
                description=str(d.get("description", "")),
                allowed_values=tuple(str(v) for v in d.get("allowed_values", [])),
            )
            if (
                not _SAFE_IDENT.fullmatch(ddef.name)
                or not _SAFE_IDENT.fullmatch(ddef.table)
                or not _SAFE_IDENT.fullmatch(ddef.column)
            ):
                raise SemanticValidationError(f"Invalid dimension definition: {ddef.name}")
            dimensions[ddef.name] = ddef

        return cls(
            name=str(data.get("name", "default")),
            description=str(data.get("description", "")),
            base_tables=tuple(str(t) for t in data.get("tables", [])),
            joins=joins,
            metrics=metrics,
            dimensions=dimensions,
            synonyms={str(k).lower(): str(v) for k, v in (data.get("synonyms") or {}).items()},
        )

    def resolve_metric_name(self, raw: str) -> str:
        key = raw.strip()
        if key in self.metrics:
            return key
        mapped = self.synonyms.get(key.lower())
        if mapped and mapped in self.metrics:
            return mapped
        raise SemanticValidationError(f"Unknown metric: {raw}")

    def catalog_summary(self) -> dict[str, Any]:
        return {
            "model": self.name,
            "description": self.description,
            "metrics": [
                {
                    "name": m.name,
                    "label": m.label,
                    "description": m.description,
                    "unit": m.unit,
                }
                for m in self.metrics.values()
            ],
            "dimensions": [
                {
                    "name": d.name,
                    "label": d.label,
                    "description": d.description,
                    "allowed_values": list(d.allowed_values),
                }
                for d in self.dimensions.values()
            ],
            "synonyms": dict(self.synonyms),
        }


@dataclass(frozen=True)
class FilterClause:
    dimension: str
    op: str
    value: Any


@dataclass(frozen=True)
class MetricQueryIntent:
    metric: str | None = None
    dimensions: tuple[str, ...] = ()
    filters: tuple[FilterClause, ...] = ()
    order_desc: bool = True
    limit: int = 50
    need_doc_context: bool = False
    doc_query: str | None = None
    clarification_question: str | None = None
    clarification_options: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MetricQueryIntent":
        raw_filters = []
        for f in data.get("filters") or []:
            raw_filters.append(
                FilterClause(
                    dimension=str(f["dimension"]),
                    op=str(f.get("op", "=")).lower(),
                    value=f.get("value"),
                )
            )
        return cls(
            metric=str(data["metric"]) if data.get("metric") else None,
            dimensions=tuple(str(d) for d in (data.get("dimensions") or [])),
            filters=tuple(raw_filters),
            order_desc=bool(data.get("order_desc", True)),
            limit=max(1, min(int(data.get("limit", 50)), 200)),
            need_doc_context=bool(data.get("need_doc_context", False)),
            doc_query=str(data["doc_query"]) if data.get("doc_query") else None,
            clarification_question=(
                str(data["clarification_question"]) if data.get("clarification_question") else None
            ),
            clarification_options=tuple(str(o) for o in (data.get("clarification_options") or [])),
        )


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: tuple[Any, ...]
    metric: MetricDef
    dimensions: tuple[DimensionDef, ...]


class SemanticSqlCompiler:
    """Deterministically compiles ``MetricQueryIntent`` to parameterized SQL."""

    def __init__(self, model: SemanticModel) -> None:
        self.model = model

    def compile(self, intent: MetricQueryIntent) -> CompiledQuery:
        if not intent.metric:
            raise SemanticValidationError("Intent must specify a metric")
        metric_name = self.model.resolve_metric_name(intent.metric)
        metric = self.model.metrics[metric_name]

        dims: list[DimensionDef] = []
        for dim_name in intent.dimensions:
            if dim_name not in self.model.dimensions:
                raise SemanticValidationError(f"Unknown dimension: {dim_name}")
            dims.append(self.model.dimensions[dim_name])

        needed_tables: list[str] = [metric.table]
        for d in dims:
            if d.table not in needed_tables:
                needed_tables.append(d.table)
        for flt in intent.filters:
            if flt.dimension not in self.model.dimensions:
                raise SemanticValidationError(f"Unknown filter dimension: {flt.dimension}")
            if flt.op not in _ALLOWED_OPS:
                raise SemanticValidationError(f"Unsupported filter operator: {flt.op}")
            d = self.model.dimensions[flt.dimension]
            if d.table not in needed_tables:
                needed_tables.append(d.table)

        # Build FROM + verified JOIN chain.
        from_parts = [f'"{metric.table}"']
        joined = {metric.table}
        for tbl in needed_tables[1:]:
            join_def = self.model.joins.get((metric.table, tbl))
            if join_def is None:
                raise SemanticValidationError(
                    f"No declared join path from {metric.table} to {tbl}"
                )
            if tbl not in joined:
                from_parts.append(f'{join_def.join_type} JOIN "{tbl}" ON {join_def.on}')
                joined.add(tbl)

        # SELECT clause.
        select_parts = [f'"{d.table}"."{d.column}" AS "{d.name}"' for d in dims]
        select_parts.append(f'{metric.sql_expr} AS "{metric.name}"')

        # WHERE clause (default metric filters + parameterized user filters).
        where_parts: list[str] = list(metric.default_filters)
        params: list[Any] = []
        for flt in intent.filters:
            d = self.model.dimensions[flt.dimension]
            col_ref = f'"{d.table}"."{d.column}"'
            if flt.op == "in":
                if not isinstance(flt.value, (list, tuple)) or not flt.value:
                    raise SemanticValidationError(f"IN filter requires non-empty list for {d.name}")
                placeholders = ", ".join("?" for _ in flt.value)
                where_parts.append(f"{col_ref} IN ({placeholders})")
                params.extend(flt.value)
            elif flt.op == "like":
                where_parts.append(f"{col_ref} LIKE ?")
                params.append(str(flt.value))
            else:
                where_parts.append(f"{col_ref} {flt.op} ?")
                params.append(flt.value)

        sql = f"SELECT {', '.join(select_parts)} FROM {' '.join(from_parts)}"
        if where_parts:
            sql += " WHERE " + " AND ".join(f"({w})" for w in where_parts)
        if dims:
            group_cols = ", ".join(f'"{d.table}"."{d.column}"' for d in dims)
            sql += f" GROUP BY {group_cols}"
            direction = "DESC" if intent.order_desc else "ASC"
            sql += f' ORDER BY "{metric.name}" {direction}'
        sql += f" LIMIT {intent.limit}"

        return CompiledQuery(
            sql=sql,
            params=tuple(params),
            metric=metric,
            dimensions=tuple(dims),
        )


class SemanticRouteAgent:
    """Route B: LLM extracts structured intent -> deterministic compiler -> readonly SQL + docs."""

    def __init__(
        self,
        *,
        model: SemanticModel,
        data_store: ReadonlyDataStore,
        doc_store: DocumentStore | None = None,
        llm: LLMClient | None = None,
    ) -> None:
        self.model = model
        self.compiler = SemanticSqlCompiler(model)
        self.data_store = data_store
        self.doc_store = doc_store
        self.llm = llm

    def ask(self, question: str) -> AgentAnswer:
        traces: list[ToolCallTrace] = []
        t0 = time.perf_counter()
        intent = self._extract_intent(question)
        traces.append(
            ToolCallTrace(
                tool="extract_semantic_intent",
                arguments={"question": question},
                ok=True,
                duration_ms=(time.perf_counter() - t0) * 1000,
                summary=f"metric={intent.metric}, dims={list(intent.dimensions)}",
            )
        )

        if intent.clarification_question:
            return AgentAnswer(
                status="clarification_required",
                route="route_b",
                answer=intent.clarification_question,
                clarification=ClarificationPrompt(
                    question=intent.clarification_question,
                    options=intent.clarification_options,
                ),
                trace=tuple(traces),
            )

        # Pure document question when no metric matched.
        if not intent.metric:
            doc_hits = (
                self.doc_store.search(intent.doc_query or question, top_k=3)
                if self.doc_store
                else []
            )
            if not doc_hits:
                return AgentAnswer(
                    status="refused",
                    route="route_b",
                    answer="未匹配到已定义的业务指标，也未检索到相关制度文档。",
                    trace=tuple(traces),
                )
            lines = [f"[{i}] ({h.source_id} {h.location}) {h.snippet}" for i, h in enumerate(doc_hits, 1)]
            return AgentAnswer(
                status="answered",
                route="route_b",
                answer="\n".join(lines),
                citations=tuple(doc_hits),
                trace=tuple(traces),
            )

        # Compile deterministic parameterized SQL.
        t1 = time.perf_counter()
        try:
            compiled = self.compiler.compile(intent)
        except SemanticValidationError as exc:
            traces.append(
                ToolCallTrace(
                    tool="compile_semantic_sql",
                    arguments={"metric": intent.metric, "dimensions": list(intent.dimensions)},
                    ok=False,
                    duration_ms=(time.perf_counter() - t1) * 1000,
                    summary="compile error",
                    error=str(exc),
                )
            )
            return AgentAnswer(
                status="refused",
                route="route_b",
                answer=f"查询意图未通过语义层校验：{exc}",
                trace=tuple(traces),
            )
        traces.append(
            ToolCallTrace(
                tool="compile_semantic_sql",
                arguments={"metric": compiled.metric.name, "dimensions": [d.name for d in compiled.dimensions]},
                ok=True,
                duration_ms=(time.perf_counter() - t1) * 1000,
                summary=compiled.sql,
            )
        )

        # Execute read-only SQL.
        t2 = time.perf_counter()
        sql_res = self.data_store.execute_readonly(compiled.sql, compiled.params)
        traces.append(
            ToolCallTrace(
                tool="execute_readonly_sql",
                arguments={"sql": compiled.sql, "params": list(compiled.params)},
                ok=True,
                duration_ms=(time.perf_counter() - t2) * 1000,
                summary=f"{len(sql_res.rows)} row(s)",
            )
        )

        citations: list[EvidenceItem] = [
            EvidenceItem(
                source_type="semantic",
                source_id=f"{self.model.name}.{compiled.metric.name}",
                location=compiled.metric.table,
                snippet=f"{compiled.metric.label}: {compiled.metric.sql_expr}",
            )
        ]
        if self.doc_store and (compiled.metric.doc_ref or intent.need_doc_context):
            doc_q = intent.doc_query or compiled.metric.label or question
            doc_hits = self.doc_store.search(doc_q, top_k=2, doc_id=compiled.metric.doc_ref)
            citations.extend(doc_hits)

        answer_text = self._format_answer(compiled, sql_res.columns, sql_res.rows, citations)
        return AgentAnswer(
            status="answered",
            route="route_b",
            answer=answer_text,
            sql=sql_res.executed_sql,
            columns=sql_res.columns,
            rows=sql_res.rows,
            citations=tuple(citations),
            trace=tuple(traces),
            metadata={"metric": compiled.metric.name, "params": list(compiled.params)},
        )

    def _extract_intent(self, question: str) -> MetricQueryIntent:
        if self.llm is not None:
            system = (
                "你是语义层查询意图解析器。请严格根据以下语义模型定义，将用户问题解析为 JSON。\n"
                "严禁输出 SQL。只输出 JSON 对象，字段包括：\n"
                "metric (string|null), dimensions (string[]), filters ([{dimension, op, value}]), "
                "order_desc (bool), limit (int), need_doc_context (bool), doc_query (string|null), "
                "clarification_question (string|null), clarification_options (string[]).\n"
                f"语义模型：\n{json.dumps(self.model.catalog_summary(), ensure_ascii=False)}"
            )
            resp = self.llm.chat(
                [ChatMessage(role="system", content=system), ChatMessage(role="user", content=question)],
                json_mode=True,
                temperature=0.0,
            )
            parsed = json.loads(resp.content)
            return MetricQueryIntent.from_dict(parsed)

        # Deterministic offline fallback: match metric / synonym + dimensions by keyword.
        q_lower = question.lower()
        matched_metric: str | None = None
        for name, mdef in self.model.metrics.items():
            if name.lower() in q_lower or mdef.label.lower() in q_lower:
                matched_metric = name
                break
        if matched_metric is None:
            for alias, target in self.model.synonyms.items():
                if alias in q_lower:
                    matched_metric = target
                    break
        matched_dims: list[str] = []
        matched_filters: list[FilterClause] = []
        for dname, ddef in self.model.dimensions.items():
            if dname.lower() in q_lower or ddef.label.lower() in q_lower:
                matched_dims.append(dname)
            for allowed in ddef.allowed_values:
                if allowed.lower() in q_lower:
                    matched_filters.append(FilterClause(dimension=dname, op="=", value=allowed))
        return MetricQueryIntent(
            metric=matched_metric,
            dimensions=tuple(matched_dims),
            filters=tuple(matched_filters),
            need_doc_context=("口径" in question or "规则" in question or "定义" in question),
        )

    @staticmethod
    def _format_answer(
        compiled: CompiledQuery,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        citations: Sequence[EvidenceItem],
    ) -> str:
        unit = f" {compiled.metric.unit}" if compiled.metric.unit else ""
        header = f"指标「{compiled.metric.label}」（{compiled.metric.description}）："
        if not rows:
            body = "未查询到符合条件的数据。"
        elif len(columns) == 1 and len(rows) == 1:
            body = f"{rows[0][0]}{unit}"
        else:
            lines = [" | ".join(str(c) for c in columns)]
            for r in rows[:20]:
                lines.append(" | ".join(str(v) for v in r))
            body = "\n".join(lines)
        doc_notes = [
            f"- 文档依据 [{c.source_id} {c.location}]：{c.snippet[:160]}"
            for c in citations
            if c.source_type == "doc"
        ]
        if doc_notes:
            return f"{header}\n{body}\n\n口径依据：\n" + "\n".join(doc_notes)
        return f"{header}\n{body}"
