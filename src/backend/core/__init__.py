"""Scenario-agnostic reusable core for grounded QA and Data Query agents.

Four irreducible primitives:
1. ``types``      — shared evidence, audit trace, answer and LLM protocols
2. ``data_store`` — read-only SQLite/CSV data store with C-level SQL safety gate
3. ``doc_store``  — document loader, hybrid BM25/CJK retriever and page reader
4. ``llm_client`` — lightweight OpenAI-compatible chat & tool-calling client
"""

from .data_store import ReadonlyDataStore, SqlQueryResult, SqlSafetyError
from .doc_store import DocChunk, DocumentStore
from .llm_client import OpenAIToolClient
from .types import (
    AgentAnswer,
    ChatMessage,
    EvidenceItem,
    LLMClient,
    LLMToolResponse,
    ToolCallRequest,
    ToolCallTrace,
    ToolSpec,
)

__all__ = [
    "AgentAnswer",
    "ChatMessage",
    "DocChunk",
    "DocumentStore",
    "EvidenceItem",
    "LLMClient",
    "LLMToolResponse",
    "OpenAIToolClient",
    "ReadonlyDataStore",
    "SqlQueryResult",
    "SqlSafetyError",
    "ToolCallRequest",
    "ToolCallTrace",
    "ToolSpec",
]
