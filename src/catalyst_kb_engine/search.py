"""Searching a vector database build (`eng-SEARCH-000001`; design 01 §7): keywords (SQLite FTS5) and vectors (the
question embedded with the build's own model, compared by cosine), merged by reciprocal rank, with documents' titles
as a third, lighter ranking when the build carries them (`eng-SEARCH-000005`). Every passage cites its
source, document, heading and classification, and a criterion's entity. A search reads the build and writes nothing."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from catalyst_kb_engine import weights as search_weights
from catalyst_kb_engine.build.folders import BuildError, _split

RRF_K = 60
"""Reciprocal rank fusion's constant: a passage scores the sum of 1 / (60 + its rank) in each ranking."""
CANDIDATES = 1000
"""How many passages each ranking contributes to the fusion, before each document is cut to its best passages: 50
was 0.3% of catalyst-docs' realm 0.2.2 (17148 chunks), where a few documents' many passages filled it and the answer
never reached the fusion; 1000 raised its hybrid recall at 10 from 0.788 to 0.827, 0.2.1's unchanged
(BUG-000048-7TE7wuaB)."""
PER_DOCUMENT = 1
"""How many passages of one document a search returns: its best only, so k passages are k documents; measured on
catalyst-docs' realm against 2 and every passage, the best hybrid recall (REQ-000016-7TE7wuaB)."""
KEYWORD_WEIGHTS = (5.0, 3.0, 1.0)
"""`bm25`'s weight for a match in a chunk's title, its heading and its text: measured on catalyst-docs' realm against
1/1/1, 3/2/1 and 10/5/1, the best hybrid recall (REQ-000011-7TE7wuaB)."""
TITLE_WEIGHT = 0.5
"""The title ranking's weight in the fusion, the other two weighing 1 (`eng-SEARCH-000005`): measured on catalyst-docs'
realm, 52 questions, with FR, STEP and TEST weighed 0.7, against 0.3, 0.7 and 1.0. At 0.5 hybrid recall at 10 / MRR
went from 0.904 / 0.633 to 0.923 / 0.717 on 0.2.1, from 0.904 / 0.588 to 0.904 / 0.663 on 0.2.2 and to 0.904 / 0.653
on 0.2.3; at 0.7 and 1.0, 0.2.2 lost q46, and at 1.0, 0.2.1's recall reached 0.962 but 0.2.2 lost two kernel documents
(REQ-000138-7TE7wuaB). Below 1, a document first by its title alone never outranks one first in both other
rankings."""
_WORD = re.compile(r"[\w-]{2,}", re.UNICODE)

Embed = Callable[[str], Awaitable[list[float]]]
"""A question to its vector, with the build's embedding model."""


class Mode(StrEnum):
    KEYWORD = "keyword"
    VECTOR = "vector"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class Passage:
    rank: int
    score: float
    text: str
    path: str
    title: str
    heading: str
    classification: str
    source: str | None
    entity: str | None
    """For a criterion document, its entity's or rule's ID."""
    criterion: str | None

    def record(self) -> dict[str, Any]:
        return asdict(self)


def fts_query(question: str) -> str:
    """The question's words, each quoted, joined by OR: FTS5's syntax never sees the question's punctuation."""
    words = dict.fromkeys(w.lower() for w in _WORD.findall(question))
    return " OR ".join('"' + w.replace('"', "") + '"' for w in words)


class BuildIndex:
    """A vector database build, loaded for searching: its chunks, its vectors, and each document's front matter."""

    def __init__(self, build: Path) -> None:
        manifest_file = build / "manifest.json"
        if not manifest_file.is_file():
            raise BuildError(f"{build} is not a build: it has no manifest.json")
        self.manifest: dict[str, Any] = json.loads(manifest_file.read_text(encoding="utf-8"))
        if self.manifest.get("target") != "vector-database":
            raise BuildError(f"{build} is a {self.manifest.get('target')} build; search needs a vector database")
        self.build = build
        self.weights = search_weights.from_manifest(self.manifest)
        """The entity types the knowledge base weighs down, as the build records them (`eng-SEARCH-000004`)."""
        self.chunks = [json.loads(line) for line in (build / "chunks.jsonl").read_text(encoding="utf-8").splitlines()]
        self.meta = {c["path"]: self._front(build / c["path"]) for c in self.chunks}
        self.vectors = self._vectors(build / "vectors.parquet")
        self.first: dict[str, int] = {}
        """Each document's first passage, by its path."""
        for index, chunk in enumerate(self.chunks):
            self.first.setdefault(chunk["path"], index)
        self.titles, self.title_vectors = self._titles(build)
        """Each document's path and its title's vector, when the build carries them (`kbm-OUTPUT-000002`)."""
        self.fts = sqlite3.connect(":memory:", check_same_thread=False)
        self.fts.execute("CREATE VIRTUAL TABLE chunks USING fts5(title, heading, text, tokenize='porter unicode61')")
        self.fts.executemany(
            "INSERT INTO chunks(rowid, title, heading, text) VALUES (?, ?, ?, ?)",
            ((i, c["title"], c["heading"], c["text"]) for i, c in enumerate(self.chunks)),
        )

    @staticmethod
    def _front(document: Path) -> dict[str, Any]:
        return _split(document.read_text(encoding="utf-8"), document)[0] if document.is_file() else {}

    def _vectors(self, parquet: Path) -> Any:
        try:
            import numpy as np
            import pyarrow.parquet as pq
        except ImportError as err:  # pragma: no cover - the `search` extra
            raise BuildError("search needs numpy and pyarrow: install catalyst-kb-engine[search]") from err
        table = pq.read_table(parquet)
        if table.column("id").to_pylist() != [c["id"] for c in self.chunks]:
            raise BuildError(f"{parquet} is not in chunks.jsonl's order")
        dimensions = int(self.manifest.get("embedding", {}).get("dimensions") or 0)
        flat = table.column("vector").combine_chunks().flatten().to_numpy(zero_copy_only=False)
        return np.asarray(flat, dtype=np.float32).reshape(len(self.chunks), dimensions)

    def _titles(self, build: Path) -> tuple[list[str], Any]:
        """`titles.parquet`'s paths and vectors, when the manifest names them; none for a build without them."""
        import numpy as np
        import pyarrow.parquet as pq

        if not self.manifest.get("titles") or not (build / "titles.parquet").is_file():
            return [], None
        table = pq.read_table(build / "titles.parquet")
        paths = [str(p) for p in table.column("path").to_pylist()]
        flat = table.column("vector").combine_chunks().flatten().to_numpy(zero_copy_only=False)
        vectors = np.asarray(flat, dtype=np.float32).reshape(len(paths), self.vectors.shape[1])
        return paths, vectors

    @property
    def model(self) -> str:
        return str(self.manifest.get("embedding", {}).get("model") or "")

    @property
    def query_prefix(self) -> str:
        """What the build's model expects before a question (`eng-OUTPUT-000003`); none for an older build."""
        return str(self.manifest.get("embedding", {}).get("query_prefix") or "")

    def keyword(self, question: str, n: int = CANDIDATES) -> list[tuple[int, float]]:
        query = fts_query(question)
        if not query:
            return []
        bm25 = "bm25(chunks, {}, {}, {})".format(*KEYWORD_WEIGHTS)
        rows = self.fts.execute(
            f"SELECT rowid, {bm25} FROM chunks WHERE chunks MATCH ? ORDER BY {bm25} LIMIT ?",  # noqa: S608 - constants
            (query, n),
        ).fetchall()
        return [(int(rowid), -float(score)) for rowid, score in rows]

    async def vector(self, question: str, embed: Embed, n: int = CANDIDATES) -> list[tuple[int, float]]:
        scores = self.vectors @ await self._query(question, embed)
        return self._top(scores, n)

    async def _query(self, question: str, embed: Embed) -> Any:
        """The question's unit vector, with the build's model and query prefix."""
        import numpy as np

        query = np.asarray(await embed(self.query_prefix + question), dtype=np.float32)
        if query.shape != (self.vectors.shape[1],):
            raise BuildError(
                f"the question's vector has {query.shape[0]} dimensions, the build's {self.vectors.shape[1]}"
            )
        norm = float(np.linalg.norm(query))
        return query / norm if norm else query

    @staticmethod
    def _top(scores: Any, n: int) -> list[tuple[int, float]]:
        import numpy as np

        top = np.argsort(-scores)[:n]
        return [(int(i), float(scores[i])) for i in top]

    def title_ranking(self, query: Any, n: int = CANDIDATES) -> list[tuple[str, float]]:
        """Documents by their title's cosine with the question's vector, best first; none without title vectors."""
        if self.title_vectors is None:
            return []
        return [(self.titles[i], score) for i, score in self._top(self.title_vectors @ query, n)]

    def passage(self, index: int, rank: int, score: float) -> Passage:
        chunk, meta = self.chunks[index], self.meta.get(self.chunks[index]["path"], {})
        return Passage(
            rank=rank,
            score=round(score, 6),
            text=chunk["text"],
            path=chunk["path"],
            title=chunk["title"],
            heading=chunk["heading"],
            classification=chunk["classification"],
            source=chunk.get("source"),
            entity=meta.get("entity"),
            criterion=meta.get("criterion"),
        )

    async def search(
        self,
        question: str,
        *,
        k: int = 8,
        mode: Mode = Mode.HYBRID,
        embed: Embed | None = None,
        per_document: int = PER_DOCUMENT,
    ) -> list[Passage]:
        """The k best passages, at most `per_document` of any one document (0: no limit)."""
        if mode is Mode.KEYWORD:
            ranked = self.keyword(question)
        else:
            if embed is None:
                embed = query_embedder(self.model)
            query = await self._query(question, embed)
            vectors = self._top(self.vectors @ query, CANDIDATES)
            if mode is Mode.VECTOR:
                ranked = vectors
            else:
                fused = self.with_titles(fuse(self.keyword(question), vectors), self.title_ranking(query))
                ranked = self.weigh(fused)
        if per_document:
            ranked = self._per_document(ranked, per_document)
        return [self.passage(i, rank, score) for rank, (i, score) in enumerate(ranked[:k], start=1)]

    def with_titles(self, fused: list[tuple[int, float]], titles: list[tuple[str, float]]) -> list[tuple[int, float]]:
        """A fused ranking with the title ranking added (`eng-SEARCH-000005`): a document's rank r adds
        TITLE_WEIGHT / (RRF_K + r) to its first passage, the one that opens it under its title. Measured on
        catalyst-docs' realm against crediting its best passage in `fused`, which lost q46 on 0.2.2 and 0.2.3 at 0.5
        and raised MRR less (0.611 against 0.663 on 0.2.2)."""
        if not titles:
            return fused
        scores = dict(fused)
        for rank, (path, _) in enumerate(titles, start=1):
            index = self.first.get(path)
            if index is not None:
                scores[index] = scores.get(index, 0.0) + TITLE_WEIGHT / (RRF_K + rank)
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))

    def weigh(self, ranked: list[tuple[int, float]]) -> list[tuple[int, float]]:
        """A fused ranking with each passage's score multiplied by its entity type's weight, ranked again; unchanged
        when the build records none. Only the fused scores are weighed: a cosine or a keyword score may be negative
        or unbounded, where a factor below 1 would not rank a passage lower."""
        if not self.weights:
            return ranked
        weighed = [(index, score * self._weight(index)) for index, score in ranked]
        return sorted(weighed, key=lambda item: (-item[1], item[0]))

    def _weight(self, index: int) -> float:
        entity = self.meta.get(self.chunks[index]["path"], {}).get("entity")
        return self.weights.get(search_weights.entity_type(str(entity) if entity else None) or "", 1.0)

    def _per_document(self, ranked: list[tuple[int, float]], n: int) -> list[tuple[int, float]]:
        """`ranked`, keeping each document's first `n` passages."""
        seen: dict[str, int] = {}
        kept = []
        for index, score in ranked:
            path = self.chunks[index]["path"]
            if seen.get(path, 0) < n:
                seen[path] = seen.get(path, 0) + 1
                kept.append((index, score))
        return kept


def fuse(*rankings: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """Reciprocal rank fusion: each ranking adds 1 / (RRF_K + rank) to a passage's score."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, (index, _) in enumerate(ranking, start=1):
            scores[index] = scores.get(index, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def query_embedder(model: str) -> Embed:
    """The build's own embedding model (its manifest's `embedding.model`), as a Pydantic AI `Embedder` for queries."""
    from catalyst_kb_engine.build.vectors import embedder as make_embedder

    embedder = make_embedder(model)

    async def embed(question: str) -> list[float]:
        result = await embedder.embed_query(question)
        return [float(x) for x in result.embeddings[0]]

    return embed


def render(passages: list[Passage]) -> str:
    """Passages as plain text for a person or a model: each with what it cites."""
    out = []
    for p in passages:
        cites = ", ".join(x for x in (p.entity, p.criterion and f"criterion {p.criterion}", p.source) if x)
        where = f"{p.path}{' > ' + p.heading if p.heading else ''}"
        out.append(f"[{p.rank}] {p.title} ({p.classification}; {cites})\n    {where}\n\n{p.text.strip()}\n")
    return "\n".join(out) if out else "(no passage)"


def load_questions(path: Path) -> list[dict[str, Any]]:
    """An evaluation set: `questions`, each an `id`, a `question` and `expect` (entity IDs or document paths)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    questions = data.get("questions") or []
    for q in questions:
        if not (q.get("id") and q.get("question") and q.get("expect")):
            raise BuildError(f"{path}: each question has an id, a question and what it expects: {q!r}")
    return questions
