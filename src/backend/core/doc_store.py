"""Scenario-agnostic document store with hybrid BM25/CJK retrieval & page reading.

Zero external vector-DB dependency. Loads ``.md``, ``.txt``, and ``.pdf`` files
into page/section chunks so both Route A (agentic search + page read) and
Route B (policy/definition grounding) can retrieve verifiable citations.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any

from .types import EvidenceItem

_LATIN_TOKEN = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def _tokenize(text: str) -> list[str]:
    """Tokenize mixed Chinese/English text using words + CJK character bigrams."""
    lowered = text.lower()
    tokens: list[str] = _LATIN_TOKEN.findall(lowered)
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
            tokens.extend(list(run))
    return tokens


@dataclass(frozen=True)
class DocChunk:
    doc_id: str
    title: str
    page: int
    text: str


class DocumentStore:
    """In-memory indexed document store supporting search + deterministic page read."""

    def __init__(self, chunks: list[DocChunk] | None = None) -> None:
        self._chunks: list[DocChunk] = []
        self._tokens: list[Counter[str]] = []
        self._doc_freq: Counter[str] = Counter()
        self._avg_len: float = 0.0
        if chunks:
            for c in chunks:
                self.add_chunk(c)
            self._rebuild_stats()

    def add_chunk(self, chunk: DocChunk) -> None:
        self._chunks.append(chunk)
        tf = Counter(_tokenize(f"{chunk.title}\n{chunk.text}"))
        self._tokens.append(tf)
        for term in tf:
            self._doc_freq[term] += 1
        self._rebuild_stats()

    def _rebuild_stats(self) -> None:
        if not self._tokens:
            self._avg_len = 0.0
            return
        self._avg_len = sum(sum(tf.values()) for tf in self._tokens) / len(self._tokens)

    @classmethod
    def from_dir(cls, directory: str | Path) -> "DocumentStore":
        """Load ``.md``, ``.txt``, and ``.pdf`` files from ``directory``."""
        folder = Path(directory).resolve()
        store = cls()
        if not folder.is_dir():
            return store
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            doc_id = path.stem
            if suffix in {".md", ".txt"}:
                text = path.read_text(encoding="utf-8").strip()
                sections = _split_markdown_sections(text)
                for idx, sec in enumerate(sections, start=1):
                    store.add_chunk(DocChunk(doc_id=doc_id, title=path.name, page=idx, text=sec))
            elif suffix == ".pdf":
                for page_no, page_text in _extract_pdf_pages(path):
                    if page_text.strip():
                        store.add_chunk(
                            DocChunk(doc_id=doc_id, title=path.name, page=page_no, text=page_text.strip())
                        )
        return store

    def list_docs(self) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for chunk in self._chunks:
            info = grouped.setdefault(
                chunk.doc_id, {"doc_id": chunk.doc_id, "title": chunk.title, "pages": 0}
            )
            info["pages"] += 1
        return list(grouped.values())

    def read_page(self, doc_id: str, page: int) -> DocChunk | None:
        for chunk in self._chunks:
            if chunk.doc_id == doc_id and chunk.page == page:
                return chunk
        return None

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        min_score: float = 0.1,
        doc_id: str | None = None,
    ) -> list[EvidenceItem]:
        """Hybrid BM25 + exact-phrase boost search returning verifiable citations."""
        q_tokens = _tokenize(query)
        if not q_tokens or not self._chunks:
            return []
        n_docs = len(self._chunks)
        avg_len = max(self._avg_len, 1.0)
        k1, b = 1.5, 0.75
        q_lower = query.strip().lower()

        scored: list[tuple[float, DocChunk]] = []
        for chunk, tf in zip(self._chunks, self._tokens):
            if doc_id is not None and chunk.doc_id != doc_id:
                continue
            dl = max(sum(tf.values()), 1)
            score = 0.0
            for term in set(q_tokens):
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                df = self._doc_freq.get(term, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                score += idf * (freq * (k1 + 1.0)) / (freq + k1 * (1.0 - b + b * dl / avg_len))
            if q_lower and q_lower in chunk.text.lower():
                score += 2.0
            if score >= min_score:
                scored.append((score, chunk))

        scored.sort(key=lambda item: (-item[0], item[1].doc_id, item[1].page))
        results: list[EvidenceItem] = []
        for score, chunk in scored[:top_k]:
            snippet = chunk.text[:400].strip()
            results.append(
                EvidenceItem(
                    source_type="doc",
                    source_id=chunk.doc_id,
                    location=f"p.{chunk.page}",
                    snippet=snippet,
                    score=round(score, 4),
                )
            )
        return results


def _split_markdown_sections(text: str, max_chars: int = 1200) -> list[str]:
    if not text:
        return []
    parts = re.split(r"\n(?=#{1,3}\s+)", text)
    sections: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chars:
            sections.append(part)
        else:
            for start in range(0, len(part), max_chars):
                sections.append(part[start : start + max_chars].strip())
    return sections


def _extract_pdf_pages(path: Path) -> list[tuple[int, str]]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        return [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    except Exception:
        return []
