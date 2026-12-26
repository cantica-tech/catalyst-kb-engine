"""Every command of `catalyst-kb-engine` as a person runs it (`cli.main`), offline: catalyst, the hosts and the
embedding model replaced at their edges, everything between them the engine's own."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from catalyst_kb_engine import cli, search
from catalyst_kb_engine.build import vectors
from catalyst_kb_engine.models import Visibility
from catalyst_kb_engine.search import PER_DOCUMENT, BuildIndex
from catalyst_kb_engine.sources import visibility
from tests.test_folders import repo  # noqa: F401 - the knowledge base repository, a fixture
from tests.test_publish import GUIDE, REFERENCE, _build as public_build
from tests.test_record import FakeCatalyst
from tests.test_search import axis_embed, build  # noqa: F401 - the hand-made vector build, a fixture


def _out(capsys: pytest.CaptureFixture[str]) -> dict:
    """The JSON a command printed last (onboarding prints its questions first)."""
    text = capsys.readouterr().out
    return json.loads(text[text.rindex("\n{") + 1 :] if not text.startswith("{") else text)


@pytest.fixture
def catalyst(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCatalyst:
    """One fake catalyst for every `CatalystCLI` the commands make."""
    fake = FakeCatalyst(tmp_path / "criterion")
    fake.root.mkdir()

    def made(project: Path, *, command_name: str = "/kb-setup") -> FakeCatalyst:
        fake.command_name = command_name  # the slash command its records are journaled for
        return fake

    monkeypatch.setattr(cli, "CatalystCLI", made)
    return fake


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What a build sent to its model; each text's vector is its length and its first letter's code."""
    sent: list[str] = []

    async def fake(model, texts):
        sent.extend(texts)
        return [[float(len(t)), float(ord(t[0]))] for t in texts]

    monkeypatch.setattr(vectors, "_embed", fake)
    return sent


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A person at the terminal who presses Enter at every question."""
    asked: list[str] = []

    def enter(prompt: str = "") -> str:
        asked.append(prompt)
        return ""

    monkeypatch.setattr("builtins.input", enter)
    return asked


# FR-000004: `onboard` and `build-folders` (`build-folders` itself: test_cli.py)


def test_onboard_asks_four_times_at_the_terminal_and_prints_the_decided_plan(answers, capsys):
    code = cli.main(["onboard", "App KB", "--project", "app", "--other-module", "software-engineering"])
    assert code == 0 and len(answers) == 4
    plan = _out(capsys)
    assert (plan["basis"], plan["document_base"]) == ("Criterion", "Dynamic")
    assert plan["sources"][0]["location"] == "criterion:app"


# FR-000010: `onboard --record`, `build-folders --record`, `plan <KB-id>`


def test_onboard_record_writes_the_kb_and_plan_reads_it_back(answers, catalyst, capsys):
    argv = ["onboard", "App KB", "--project", "app", "--other-module", "software-engineering", "--record",
            "--serves", "kr-KNOW-000001-Ab3xR9pQ", "--classification", "Internal", "--curator", "Ada"]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    recorded = json.loads(out[out.rindex('\n{\n  "kb"') + 1 :])
    kb = catalyst.records[recorded["kb"]]
    assert (kb["Serves"], kb["Classification"], kb["Curator"]) == ("kr-KNOW-000001-Ab3xR9pQ", "Internal", "Ada")
    assert [catalyst.records[s]["type"] for s in recorded["sources"]] == ["KSOURCE"]
    decided = out[: out.rindex('\n{\n  "kb"')]
    plan = json.loads(decided[decided.rindex("\n{\n") + 1 :])  # printed after the four questions
    assert cli.main(["plan", recorded["kb"]]) == 0
    assert _out(capsys) == plan


def test_onboard_record_without_its_policy_is_refused(answers, catalyst, capsys):
    assert cli.main(["onboard", "App KB", "--project", "app", "--record"]) == 1
    assert "--record needs --serves and --classification" in capsys.readouterr().err
    assert catalyst.records == {}


def test_build_folders_record_records_the_build_built(repo, tmp_path, catalyst, capsys):  # noqa: F811
    argv = ["build-folders", str(repo), str(tmp_path / "out"), "--kb", "KB-000001-Ab3xR9pQ", "--version", "1.0.0",
            "--floor", "Internal", "--record"]  # fmt: skip
    assert cli.main(argv) == 0
    recorded = _out(capsys)["build"]
    record = catalyst.records[recorded]
    assert (record["Target"], record["Location"]) == ("Folders", str((tmp_path / "out").resolve()))
    assert ["status", "set", recorded, "Built"] == catalyst.calls[-1][:4]


# FR-000016, FR-000027, FR-000028: `build-vectors`, what each chunk is embedded as, and the prefixes


def _vectors_argv(kb: Path, out: Path, *more: str) -> list[str]:
    return ["build-vectors", str(kb), str(out), "--kb", "KB-000001-Ab3xR9pQ", "--version", "1.0.0",
            "--floor", "Internal", "--local-model", "local:test", *more]  # fmt: skip


def test_build_vectors_from_the_command_line(repo, tmp_path, embedded, capsys):  # noqa: F811
    out = tmp_path / "out"
    assert cli.main(_vectors_argv(repo, out, "--max-tokens", "50")) == 0
    summary = _out(capsys)
    assert summary["chunks"] >= summary["documents"] > 0 and summary["embedding"]["model"] == "local:test"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["target"] == "vector-database" and manifest["chunking"]["max_tokens"] == 50
    assert manifest["embedding"]["input"] == "context"  # the default: the title and heading before the text
    assert embedded[0].startswith("Invoices\n")


def test_build_vectors_embeds_as_asked_and_records_it(repo, tmp_path, embedded, capsys):  # noqa: F811
    out = tmp_path / "out"
    argv = _vectors_argv(repo, out, "--embed-input", "text", "--document-prefix", "doc: ", "--query-prefix", "q: ")
    assert cli.main(argv) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    recorded = {k: manifest["embedding"][k] for k in ("input", "document_prefix", "query_prefix")}
    assert recorded == {"input": "text", "document_prefix": "doc: ", "query_prefix": "q: "}
    assert embedded and all(t.startswith("doc: ") for t in embedded)
    assert "doc: Invoices\n" not in embedded  # the text alone, not its title first
    readme = (out / "README.md").read_text()
    assert "`embedding.query_prefix`" in readme and "its `text` alone" in readme  # how to embed alike


def test_build_vectors_record_records_a_vector_build(repo, tmp_path, embedded, catalyst, capsys):  # noqa: F811
    assert cli.main(_vectors_argv(repo, tmp_path / "out", "--record")) == 0
    record = catalyst.records[_out(capsys)["build"]]
    assert (record["Target"], record["Embedding model"]) == ("Vector database", "local:test, local")


def test_a_malformed_search_weight_refuses_the_build_before_anything_is_read(repo, tmp_path, embedded, capsys):  # noqa: F811
    assert cli.main(_vectors_argv(repo, tmp_path / "out", "--search-weights", "FR 2")) == 1
    assert "not from 0 to 1" in capsys.readouterr().err
    assert embedded == [] and not (tmp_path / "out").exists()


# FR-000021, FR-000036, FR-000038, FR-000048, FR-000062: `read-sources`


def _checkout(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "guide.md").write_text("# Guide\n\nRead me.\n")
    (path / "scratch").mkdir()
    (path / "scratch" / "notes.md").write_text("# Scratch\n")
    (path / ".catalystignore").write_text("scratch\n")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=Ada", "-c", "user.email=a@example.com",
                    "commit", "-q", "-m", "Add the guide"], check=True)  # fmt: skip
    return path


def _sources_list(path: Path, *entries: dict) -> Path:
    path.write_text(json.dumps({
        "format": "kbm-sources/1", "knowledge_base": "KB-000001-Ab3xR9pQ", "classification": "Public",
        "default_classification": "Public", "sources": list(entries),
    }))  # fmt: skip
    return path


APP = {"id": "KSOURCE-1", "title": "app", "location": "https://github.com/acme/app", "kind": "Repository",
       "visibility": "Public"}  # fmt: skip
SECRETS = {"id": "KSOURCE-2", "title": "secrets", "location": "https://github.com/acme/secrets", "kind": "Repository",
           "visibility": "Private"}  # fmt: skip


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> dict[str, Visibility]:
    """GitHub's answers, by repository."""
    known = {"acme/app": Visibility.PUBLIC, "acme/secrets": Visibility.PRIVATE}
    monkeypatch.setattr(visibility, "github_visibility", known.get)
    return known


def test_read_sources_stages_a_listed_repository_and_skips_what_it_opts_out(tmp_path, github, capsys):
    _checkout(tmp_path / "repos" / "app")
    listing = _sources_list(tmp_path / "sources.json", APP)
    out = tmp_path / "staging"
    argv = ["read-sources", "KB-000001-Ab3xR9pQ", str(out), "--sources", str(listing), "--public-only",
            "--projects-dir", str(tmp_path / "repos")]  # fmt: skip
    assert cli.main(argv) == 0
    assert _out(capsys)["documents"] == 1
    staged = out / "docs" / "repositories" / "app"
    assert "repository: acme/app" in (staged / "guide.md").read_text()
    assert not (staged / "scratch").exists()  # .catalystignore (FR-000036)
    assert not (staged / "git-history.md").exists()  # --history defaults to 0: none (FR-000048)
    assert json.loads((out / "read.json").read_text())["knowledge_base"] == "KB-000001-Ab3xR9pQ"


def test_read_sources_finds_a_checkout_named_by_project(tmp_path, github, capsys):
    checkout = _checkout(tmp_path / "elsewhere" / "app-checkout")
    listing = _sources_list(tmp_path / "sources.json", APP)
    argv = ["read-sources", "KB-000001-Ab3xR9pQ", str(tmp_path / "staging"), "--sources", str(listing),
            "--project", f"app={checkout}"]  # fmt: skip
    assert cli.main(argv) == 0
    bad = ["read-sources", "KB-000001-Ab3xR9pQ", str(tmp_path / "s2"), "--sources", str(listing), "--project", "app"]
    assert cli.main(bad) == 1 and "--project takes <name>=<dir>" in capsys.readouterr().err


def test_read_sources_passes_public_only_to_the_list(tmp_path, github, capsys):
    _checkout(tmp_path / "repos" / "app")
    _checkout(tmp_path / "repos" / "secrets")
    listing = _sources_list(tmp_path / "sources.json", APP, SECRETS)
    common = ["--sources", str(listing), "--projects-dir", str(tmp_path / "repos")]
    assert cli.main(["read-sources", "KB-000001-Ab3xR9pQ", str(tmp_path / "public"), *common, "--public-only"]) == 1
    assert "public sources only" in capsys.readouterr().err and not (tmp_path / "public").exists()
    assert cli.main(["read-sources", "KB-000001-Ab3xR9pQ", str(tmp_path / "private"), *common]) == 0
    assert _out(capsys)["documents"] == 2


def test_read_sources_refuses_the_list_of_another_knowledge_base(tmp_path, github, capsys):
    listing = _sources_list(tmp_path / "sources.json", APP)
    assert cli.main(["read-sources", "KB-000009-Ab3xR9pQ", str(tmp_path / "s"), "--sources", str(listing)]) == 1
    assert "not KB-000009-Ab3xR9pQ" in capsys.readouterr().err


# FR-000037, FR-000039, FR-000062: `export-sources` and `publish-check` (always public only)


def test_export_sources_writes_the_public_sources_only(tmp_path, github, monkeypatch, capsys):
    from tests.test_sources import FakeRecords

    records = {
        "KB-000001-Ab3xR9pQ": {"Classification": "Public", "Default classification": "Public",
                               "Sources": "`KSOURCE-000001-Ab3xR9pQ`, `KSOURCE-000002-Ab3xR9pQ`"},
        "KSOURCE-000001-Ab3xR9pQ": {"title": "app", "Location": APP["location"], "Kind": "Repository",
                                    "Visibility": "Public", "Status": "Active"},
        "KSOURCE-000002-Ab3xR9pQ": {"title": "secrets", "Location": SECRETS["location"], "Kind": "Repository",
                                    "Visibility": "Private", "Status": "Active"},
    }  # fmt: skip
    monkeypatch.setattr(cli, "CatalystCLI", lambda *_, **__: FakeRecords(records))
    out = tmp_path / "sources.json"
    assert cli.main(["export-sources", "KB-000001-Ab3xR9pQ", str(out)]) == 0
    assert _out(capsys)["public_sources"] == 1
    listing = json.loads(out.read_text())
    assert [s["id"] for s in listing["sources"]] == ["KSOURCE-000001-Ab3xR9pQ"] and "secrets" not in out.read_text()


def test_publish_check_passes_a_public_build_and_refuses_a_private_list(tmp_path, capsys):
    built = public_build(tmp_path, GUIDE, REFERENCE)
    listing = _sources_list(tmp_path / "sources.json", APP)
    assert cli.main(["publish-check", str(built), "--sources", str(listing)]) == 0
    assert _out(capsys) == {"build": str(built), "documents": 2, "publishable": True}
    private = _sources_list(tmp_path / "private.json", APP, SECRETS)
    assert cli.main(["publish-check", str(built), "--sources", str(private)]) == 1  # no --public-only to drop
    assert "public sources only" in capsys.readouterr().err


# FR-000022, FR-000023, FR-000064: `search`


def test_search_answers_with_every_passage_field_as_json(build, capsys):  # noqa: F811
    argv = ["search", "who approves an invoice", "--build", str(build), "--mode", "keyword", "-k", "3", "--json"]
    assert cli.main(argv) == 0
    passages = json.loads(capsys.readouterr().out)
    top = passages[0]
    assert set(top) >= {"rank", "score", "text", "path", "title", "heading", "classification", "source", "entity"}
    assert (top["rank"], top["entity"], top["heading"]) == (1, "REQ-000001-Ab3xR9pQ", "Summary")
    assert cli.main(argv[:-1]) == 0 and "REQ-000001-Ab3xR9pQ" in capsys.readouterr().out  # rendered for a person


def test_search_embeds_the_question_with_the_builds_own_model(build, monkeypatch, capsys):  # noqa: F811
    models: list[str] = []

    def by_model(model: str):
        models.append(model)
        return axis_embed

    monkeypatch.setattr(search, "query_embedder", by_model)
    assert cli.main(["search", "keycloak login", "--build", str(build), "--mode", "vector", "--json"]) == 0
    assert models == ["test"] and json.loads(capsys.readouterr().out)[0]["entity"] == "app-IAM-000001-Ab3xR9pQ"


def _two_passages_of_one_document(tmp_path: Path) -> Path:
    out = tmp_path / "b"
    rows = [
        ("c1", "docs/a.md", "Invoices", "Approval", "Invoices are approved twice."),
        ("c2", "docs/a.md", "Invoices", "Payment", "Invoices are paid once approved."),
        ("c3", "docs/b.md", "Ledger", "", "The ledger lists every invoice."),
    ]
    (out / "docs").mkdir(parents=True)
    for path, title in {(p, t) for _, p, t, _, _ in rows}:
        (out / path).write_text(f"---\ntitle: {title}\nclassification: Public\n---\n\ninvoices\n")
    (out / "chunks.jsonl").write_text("".join(json.dumps({"id": i, "path": p, "title": t, "heading": h, "text": x,
        "classification": "Public", "source": None, "url": None}) + "\n" for i, p, t, h, x in rows))  # fmt: skip
    vectors_ = pa.array([[1.0], [1.0], [1.0]], pa.list_(pa.float32(), 1))
    pq.write_table(pa.table({"id": ["c1", "c2", "c3"], "vector": vectors_}), out / "vectors.parquet")
    (out / "manifest.json").write_text(json.dumps({"target": "vector-database", "embedding": {"dimensions": 1}}))
    return out


def test_search_per_document_defaults_to_one(tmp_path, capsys):
    out = _two_passages_of_one_document(tmp_path)
    base = ["search", "invoices", "--build", str(out), "--mode", "keyword", "--json"]
    assert cli.main(base) == 0
    assert [p["path"] for p in json.loads(capsys.readouterr().out)] == ["docs/a.md", "docs/b.md"]
    assert cli.main([*base, "--per-document", "0"]) == 0
    assert sorted(p["path"] for p in json.loads(capsys.readouterr().out)) == ["docs/a.md", "docs/a.md", "docs/b.md"]
    assert cli.main([*base, "--per-document", "2"]) == 0 and len(json.loads(capsys.readouterr().out)) == 3


# FR-000025, FR-000029: `evaluate`, its `--record`, and the build's query prefix


QUESTIONS = (
    "questions:\n"
    "  - {id: q1, question: who approves an invoice, expect: [REQ-000001-Ab3xR9pQ]}\n"
    "  - {id: q2, question: keycloak login, expect: [app-IAM-000001-Ab3xR9pQ]}\n"
)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the build's model was asked to embed."""
    questions: list[str] = []

    async def embed(question: str) -> list[float]:
        questions.append(question)
        return await axis_embed(question.removeprefix("search_query: "))

    from catalyst_kb_engine import evaluate

    for module in (search, evaluate):
        monkeypatch.setattr(module, "query_embedder", lambda model: embed)
    return questions


def test_evaluate_scores_every_mode_with_the_builds_query_prefix(build, tmp_path, asked, capsys):  # noqa: F811
    manifest = json.loads((build / "manifest.json").read_text())
    manifest["embedding"]["query_prefix"] = "search_query: "
    (build / "manifest.json").write_text(json.dumps(manifest))
    questions = tmp_path / "q.yaml"
    questions.write_text(QUESTIONS)
    assert cli.main(["evaluate", str(questions), "--build", str(build), "-k", "2"]) == 0
    score = _out(capsys)
    assert set(score["modes"]) == {"keyword", "vector", "hybrid"} and score["k"] == 2
    assert set(score["modes"]["vector"]) == {"recall_at_k", "mrr", "misses"}
    assert score["modes"]["vector"]["recall_at_k"] == 1.0
    assert asked and all(q.startswith("search_query: ") for q in asked)


def test_evaluate_record_writes_the_score_into_the_builds_verification(build, tmp_path, asked, catalyst, capsys):  # noqa: F811
    record = catalyst.new("KBUILD", "KB 0.1.0", {}, intent="a build", tier="build")["id"]
    path = catalyst.root / catalyst.records[record]["file"]
    path.write_text(path.read_text() + "\n## Verification\n\nNot evaluated yet.\n\n## Related\n\nNone.\n")
    questions = tmp_path / "q.yaml"
    questions.write_text(QUESTIONS)
    assert cli.main(["evaluate", str(questions), "--build", str(build), "--record", record]) == 0
    text = path.read_text()
    assert "| keyword |" in text and "Not evaluated yet" not in text and "## Related\n\nNone." in text
    assert "who approves" not in text  # only scores and question IDs leave the evaluation
    assert catalyst.calls[-1][:2] == ["journal", "append"] and "/kb-build" in catalyst.calls[-1]


# FR-000065: `mcp`, `serve` and `evaluate` search with the default passages per document


def test_mcp_serve_and_evaluate_keep_the_default_per_document(build, tmp_path, monkeypatch):  # noqa: F811
    from catalyst_kb_engine.evaluate import evaluate
    from catalyst_kb_engine.mcp_server import server
    from catalyst_kb_engine.search import load_questions

    used: list[int] = []
    searched = BuildIndex.search

    async def spy(self, question, **kwargs):
        used.append(kwargs.get("per_document", PER_DOCUMENT))
        return await searched(self, question, **kwargs)

    monkeypatch.setattr(BuildIndex, "search", spy)
    asyncio.run(server(build).call_tool("search", {"question": "invoice", "mode": "keyword"}))
    questions = tmp_path / "q.yaml"
    questions.write_text(QUESTIONS)
    asyncio.run(evaluate(BuildIndex(build), load_questions(questions), embed=axis_embed))
    from catalyst_users.fastapi_auth import KeycloakAuth
    from fastapi.testclient import TestClient

    from catalyst_kb_engine.serve import app
    from tests.test_serve import ANSWERS, Introspected, bearer

    service = TestClient(app(build, auth=KeycloakAuth(oidc=Introspected(ANSWERS)), embed=axis_embed))
    assert service.get("/search", params={"q": "invoice"}, headers=bearer("realm")).status_code == 200
    calls = 1 + 2 * 3 + 1  # the tool, two questions in three modes, the service
    assert len(used) == calls and set(used) == {PER_DOCUMENT} == {1}
