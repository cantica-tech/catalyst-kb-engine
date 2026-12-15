"""A knowledge base's search weights (`eng-SEARCH-000004`, `REQ-000136-7TE7wuaB`): parsed and refused when malformed,
recorded in a vector build's manifest, and used by its hybrid search to rank the named entity types lower."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from catalyst_kb_engine import weights
from catalyst_kb_engine.build.folders import BuildError
from catalyst_kb_engine.build.vectors import EmbeddingPolicy, build_vectors
from catalyst_kb_engine.evaluate import evaluate, verification
from catalyst_kb_engine.search import BuildIndex, Mode
from tests.test_folders import INFO, repo  # noqa: F401 - the fixture
from tests.test_vectors import LOCAL

FR = "docs/criteria/app/fr/FR-000001-Ab3xR9pQ.md"
RULE = "docs/criteria/app/rule/app-APPROVAL-000001-Ab3xR9pQ.md"


async def flat(question: str) -> list[float]:
    """A test embedder: every question on the first axis, where the functional requirement's passage lies."""
    return [1.0, 0.0]


def _build(out: Path, recorded: dict[str, float] | None) -> Path:
    """Two documents about approval: a functional requirement that repeats the question's words, first in both
    rankings, and the rule it derives from, second in both."""
    docs = [
        ("f", FR, "FR-000001-Ab3xR9pQ An invoice needs approval", "Which approval an invoice needs: approval twice."),
        ("r", RULE, "app-APPROVAL-000001-Ab3xR9pQ Two people sign off", "Each invoice is signed off twice."),
    ]
    records = []
    for id_, path, title, text in docs:
        doc = out / path
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text(f"---\ntitle: {title}\nclassification: Internal\nentity: {Path(path).stem}\n---\n\n{text}\n")
        records.append({"id": id_, "path": path, "title": title, "heading": "", "text": text,
                        "classification": "Internal", "source": None, "url": None})  # fmt: skip
    (out / "chunks.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    table = pa.table(
        {"id": [r["id"] for r in records], "vector": pa.array([[1.0, 0.0], [0.9, 0.436]], pa.list_(pa.float32(), 2))}
    )
    pq.write_table(table, out / "vectors.parquet")
    manifest = {"format": "kbm-build/1", "target": "vector-database", "version": "0.1.0",
                "embedding": {"model": "test", "dimensions": 2, "where": "local"},
                **({"search": {"weights": recorded}} if recorded is not None else {})}  # fmt: skip
    (out / "manifest.json").write_text(json.dumps(manifest))
    return out


def _top(build: Path, mode: Mode = Mode.HYBRID) -> str:
    return asyncio.run(BuildIndex(build).search("which approval does an invoice need", k=2, mode=mode, embed=flat))[
        0
    ].path


def test_the_field_reads_as_types_and_weights():
    assert weights.parse("FR 0.7, STEP 0.7,TEST 0") == {"FR": 0.7, "STEP": 0.7, "TEST": 0.0}
    assert weights.parse("") == {} and weights.parse(None) == {} and weights.parse(" , ") == {}


@pytest.mark.parametrize(
    "value, says",
    [("FR 1.5", "not from 0 to 1"), ("FR -0.1", "not from 0 to 1"), ("FR", "is not `<PREFIX> <weight>`"),
     ("FR x", "is not a number"), ("fr 0.5", "is not `<PREFIX> <weight>`"), ("FR 0.5, FR 0.6", "named twice"),
     ("FR nan", "not from 0 to 1"), ("FR 0.5 STEP", "is not `<PREFIX> <weight>`")],
)  # fmt: skip
def test_a_malformed_value_is_refused_naming_the_pair(value: str, says: str):
    with pytest.raises(BuildError, match=says):
        weights.parse(value)


def test_an_entity_id_names_its_type_and_a_rule_none():
    assert weights.entity_type("FR-000001-Ab3xR9pQ") == "FR"
    assert weights.entity_type("KSOURCE-000002-Ab3xR9pQ") == "KSOURCE"
    assert weights.entity_type("app-APPROVAL-000001-Ab3xR9pQ") is None
    assert weights.entity_type(None) is None


def test_a_vector_build_records_the_weights_it_was_given(repo, tmp_path):  # noqa: F811
    out = tmp_path / "out"
    result = asyncio.run(
        build_vectors(repo, out, INFO, EmbeddingPolicy("Local only", local=LOCAL), search_weights={"FR": 0.7})
    )
    assert result.search_weights == {"FR": 0.7}
    assert json.loads((out / "manifest.json").read_text())["search"] == {"weights": {"FR": 0.7}}


def test_a_build_without_weights_records_none(repo, tmp_path):  # noqa: F811
    asyncio.run(build_vectors(repo, tmp_path / "out", INFO, EmbeddingPolicy("Local only", local=LOCAL)))
    assert "search" not in json.loads((tmp_path / "out" / "manifest.json").read_text())


def test_without_weights_the_derived_record_that_repeats_the_words_ranks_first(tmp_path):
    assert _top(_build(tmp_path / "b", None)) == FR
    assert _top(_build(tmp_path / "e", {})) == FR


def test_a_weighed_type_ranks_below_the_rule_it_derives_from(tmp_path):
    build = _build(tmp_path / "b", {"FR": 0.5})
    assert _top(build) == RULE
    assert _top(build, Mode.KEYWORD) == FR  # only the fused hybrid scores are weighed


def test_the_evaluation_reports_the_weights_it_searched_with(tmp_path):
    build = _build(tmp_path / "b", {"FR": 0.5})
    questions = [
        {"id": "q1", "question": "which approval does an invoice need", "expect": ["app-APPROVAL-000001-Ab3xR9pQ"]}
    ]
    score = asyncio.run(evaluate(BuildIndex(build), questions, k=1, embed=flat))
    assert score["search_weights"] == {"FR": 0.5}
    assert score["modes"]["hybrid"]["recall_at_k"] == 1.0
    assert "weighed `FR` 0.5" in verification(score, "set.yaml")


def test_a_manifest_with_a_weight_out_of_range_is_refused(tmp_path):
    with pytest.raises(BuildError, match="not from 0 to 1"):
        BuildIndex(_build(tmp_path / "b", {"FR": 2}))
