"""Drop-in scenario loader for both Route A and Route B.

Expected scenario directory layout:
    <scenario>/
      data/                # *.sqlite / *.db (first file) OR *.csv files
      docs/                # *.md / *.txt / *.pdf reference materials
      semantic_model.json  # optional; required for Route B
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..core.data_store import ReadonlyDataStore
from ..core.doc_store import DocumentStore
from ..core.types import LLMClient
from .semantic_route import SemanticModel, SemanticRouteAgent
from .tool_agent import ToolCallingAgent


@dataclass(frozen=True)
class ScenarioBundle:
    name: str
    root: Path
    data_store: ReadonlyDataStore | None
    doc_store: DocumentStore
    semantic_model: SemanticModel | None

    @classmethod
    def from_dir(cls, directory: str | Path) -> "ScenarioBundle":
        root = Path(directory).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Scenario directory not found: {root}")

        data_dir = root / "data"
        data_store: ReadonlyDataStore | None = None
        if data_dir.is_dir():
            sqlite_files = sorted(
                p for p in data_dir.iterdir() if p.is_file() and p.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
            )
            if sqlite_files:
                data_store = ReadonlyDataStore.from_sqlite(sqlite_files[0])
            elif any(data_dir.glob("*.csv")):
                data_store = ReadonlyDataStore.from_csv_dir(data_dir)

        doc_store = DocumentStore.from_dir(root / "docs")

        semantic_path = root / "semantic_model.json"
        semantic_model = SemanticModel.from_file(semantic_path) if semantic_path.is_file() else None

        return cls(
            name=root.name,
            root=root,
            data_store=data_store,
            doc_store=doc_store,
            semantic_model=semantic_model,
        )

    def build_route_a(self, llm: LLMClient, *, max_steps: int = 6) -> ToolCallingAgent:
        return ToolCallingAgent(
            llm=llm,
            data_store=self.data_store,
            doc_store=self.doc_store,
            max_steps=max_steps,
        )

    def build_route_b(self, llm: LLMClient | None = None) -> SemanticRouteAgent:
        if self.semantic_model is None:
            raise ValueError(f"Scenario '{self.name}' has no semantic_model.json for Route B")
        if self.data_store is None:
            raise ValueError(f"Scenario '{self.name}' has no data store for Route B")
        return SemanticRouteAgent(
            model=self.semantic_model,
            data_store=self.data_store,
            doc_store=self.doc_store,
            llm=llm,
        )
