"""Core data contracts for reusable QA + Data Query routes."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class EvidenceItem:
    """Verifiable evidence from a document page, SQL query, or semantic metric."""

    source_type: str  # "doc" | "sql" | "semantic"
    source_id: str
    location: str
    snippet: str
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolCallTrace:
    """Audit record of a single tool or compiler step."""

    tool: str
    arguments: Mapping[str, Any]
    ok: bool
    duration_ms: float
    summary: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": dict(self.arguments),
            "ok": self.ok,
            "duration_ms": round(self.duration_ms, 2),
            "summary": self.summary,
            "error": self.error,
        }


@dataclass(frozen=True)
class ClarificationPrompt:
    """Structured clarification request when user intent or scope is ambiguous."""

    question: str
    options: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"question": self.question, "options": list(self.options)}


@dataclass(frozen=True)
class AgentAnswer:
    """Unified auditable answer returned by any route (Route A / Route B)."""

    status: str  # "answered" | "clarification_required" | "refused"
    route: str  # "route_a" | "route_b"
    answer: str
    sql: str | None = None
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Any, ...], ...] = ()
    citations: tuple[EvidenceItem, ...] = ()
    clarification: ClarificationPrompt | None = None
    trace: tuple[ToolCallTrace, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "route": self.route,
            "answer": self.answer,
            "sql": self.sql,
            "columns": list(self.columns),
            "rows": [list(r) for r in self.rows],
            "citations": [c.to_dict() for c in self.citations],
            "clarification": self.clarification.to_dict() if self.clarification else None,
            "trace": [t.to_dict() for t in self.trace],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ToolSpec:
    """OpenAI-compatible function tool specification."""

    name: str
    description: str
    parameters: Mapping[str, Any]

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


@dataclass(frozen=True)
class ToolCallRequest:
    """One tool invocation requested by the LLM."""

    call_id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True)
class ChatMessage:
    """Minimal chat message supporting tool calls and tool outputs."""

    role: str  # "system" | "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: tuple[ToolCallRequest, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None

    def to_openai_dict(self) -> dict[str, Any]:
        import json

        msg: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.call_id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(dict(tc.arguments), ensure_ascii=False),
                    },
                }
                for tc in self.tool_calls
            ]
        if self.tool_call_id is not None:
            msg["tool_call_id"] = self.tool_call_id
        if self.name is not None:
            msg["name"] = self.name
        return msg


@dataclass(frozen=True)
class LLMToolResponse:
    """Normalized LLM completion response."""

    content: str
    tool_calls: tuple[ToolCallRequest, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0


class LLMClient(Protocol):
    """Minimal protocol implemented by real HTTP clients and offline mocks."""

    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec] = (),
        json_mode: bool = False,
        temperature: float = 0.0,
    ) -> LLMToolResponse: ...
