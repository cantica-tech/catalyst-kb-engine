"""Documents ranked by their titles as a third, lighter ranking of a hybrid search (`eng-SEARCH-000005`), from the
title vectors a build carries (KBM `kbm-OUTPUT-000002`), offline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from catalyst_kb_engine.search import TITLE_WEIGHT, BuildIndex, Mode

QUESTION = [1.0, 0.0, 0.0]
OFF = [0.0, 1.0, 0.0]


async def embed(question: str) -> list[float]:
    """Every question points one way: what matches it is what lies along QUESTION."""
    return QUESTION


def make(out: Path, docs: list[tuple[str, str, str, list[float], list[float]]], titles: bool = True) -> Path:
    """A vector build of `docs`, each (name, title, text, its chunk's vector, its title's vector), one chunk each."""
    records = []
    for name, title, text, _, _ in docs:
        path = f"docs/{name}.md"
        (out / "docs").mkdir(parents=True, exist_ok=True)
        (out / path).write_text(f"---\ntitle: {title}\nclassification: Internal\n---\n\n{text}\n")
        records.append({"id": name, "path": path, "title": title, "heading": "", "text": text,
                        "classification": "Internal", "source": None, "url": None})  # fmt: skip
    (out / "chunks.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    vector = pa.list_(pa.float32(), 3)
    pq.write_table(pa.table({"id": [d[0] for d in docs], "vector": pa.array([d[3] for d in docs], vector)}),
                   out / "vectors.parquet")  # fmt: skip
    manifest = {"format": "kbm-build/1", "target": "vector-database", "knowledge_base": "KB-000001-Ab3xR9pQ",
                "version": "0.1.0", "embedding": {"model": "test", "dimensions": 3, "where": "local"}}  # fmt: skip
    if titles:
        paths = [f"docs/{d[0]}.md" for d in docs]
        pq.write_table(pa.table({"path": paths, "vector": pa.array([d[4] for d in docs], vector)}),
                       out / "titles.parquet")  # fmt: skip
        manifest["titles"] = {"input": "title"}
    (out / "manifest.json").write_text(json.dumps(manifest))
    return out


def paths(build: Path, question: str = "approval of invoices") -> list[str]:
    found = asyncio.run(BuildIndex(build).search(question, k=10, mode=Mode.HYBRID, embed=embed))
    return [p.path for p in found]


def test_a_document_whose_title_matches_ranks_above_an_equal_one_whose_title_does_not(tmp_path: Path):
    same = "Every invoice needs approval before it is paid."
    docs = [
        ("design", "Payments design", same, QUESTION, OFF),
        ("rule", "Invoices need approval", same, QUESTION, QUESTION),
    ]
    assert paths(make(tmp_path / "without", docs, titles=False)) == ["docs/design.md", "docs/rule.md"]
    assert paths(make(tmp_path / "with", docs)) == ["docs/rule.md", "docs/design.md"]


def test_a_title_alone_does_not_outrank_a_document_first_in_both_other_rankings(tmp_path: Path):
    docs = [
        ("answer", "Payments", "The approval of invoices takes two people.", QUESTION, OFF),
        ("namesake", "Sign-off", "Nothing here says how.", OFF, QUESTION),  # its title's vector alone matches
    ]
    assert TITLE_WEIGHT < 1
    assert paths(make(tmp_path / "b", docs)) == ["docs/answer.md", "docs/namesake.md"]


def test_a_build_without_title_vectors_searches_as_before(tmp_path: Path):
    docs = [
        ("a", "Payments", "The approval of invoices takes two people.", QUESTION, OFF),
        ("b", "Approval of invoices", "Invoices are paid monthly.", OFF, QUESTION),
        ("c", "Releases", "A release is tagged on main.", OFF, OFF),
    ]
    index = BuildIndex(make(tmp_path / "b", docs, titles=False))
    assert index.title_vectors is None and index.title_ranking(QUESTION) == []
    fused = [(0, 0.5), (1, 0.25)]
    assert index.with_titles(fused, []) == fused


def test_a_title_lifts_its_documents_first_passage(tmp_path: Path):
    docs = [("a", "Approval of invoices", "intro", OFF, QUESTION), ("b", "Other", "text", OFF, OFF)]
    index = BuildIndex(make(tmp_path / "b", docs))
    fused = index.with_titles([(1, 0.0)], index.title_ranking(QUESTION))
    assert [i for i, _ in fused] == [0, 1]  # a, absent from the fused ranking, is lifted all the same


def test_the_evaluation_reports_the_title_ranking_it_searched_with(tmp_path: Path):
    from catalyst_kb_engine.evaluate import evaluate, verification

    docs = [("a", "Approval of invoices", "Two people approve an invoice.", QUESTION, QUESTION)]
    questions = [{"id": "q1", "question": "approval of invoices", "expect": ["docs/a.md"]}]
    score = asyncio.run(evaluate(BuildIndex(make(tmp_path / "b", docs)), questions, k=1, embed=embed))
    assert score["title_ranking"] == {"documents": 1, "weight": TITLE_WEIGHT}
    assert "ranked the build's 1 document titles" in verification(score, "set.yaml")
    plain = asyncio.run(evaluate(BuildIndex(make(tmp_path / "p", docs, titles=False)), questions, k=1, embed=embed))
    assert "title_ranking" not in plain
