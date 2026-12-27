"""What the engine promises beside its commands, offline: how it runs catalyst, what it records, which extras it
needs, where its settings come from and in what order it asks a host."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from pydantic_ai.embeddings import TestEmbeddingModel

from catalyst_kb_engine.build import vectors
from catalyst_kb_engine.build.folders import BuildInfo, build_folders
from catalyst_kb_engine.build.vectors import EmbeddingModel, EmbeddingPolicy, build_vectors
from catalyst_kb_engine.catalyst import CatalystCLI, CatalystError
from catalyst_kb_engine.models import Classification, Source, SourceKind, Visibility
from catalyst_kb_engine.record import KbPolicy, read_plan, record_onboarding
from catalyst_kb_engine.search import KEYWORD_WEIGHTS, BuildIndex, Mode
from catalyst_kb_engine.sources import visibility
from catalyst_kb_engine.sources.stage import stage
from catalyst_kb_engine.sources.visibility import Projects
from tests.test_folders import INFO, repo  # noqa: F401 - the knowledge base repository, a fixture
from tests.test_record import PLAN, POLICY, FakeCatalyst
from tests.test_search import axis_embed, build  # noqa: F401 - the hand-made vector build, a fixture
from tests.test_sources import CRITERION, HOSTS, FakeCriterion, _kb

ROOT = Path(__file__).resolve().parent.parent
LOCAL = EmbeddingModel(TestEmbeddingModel(dimensions=8), "local-test", "local")

# FR-000005: catalyst's CLI, `CATALYST_CLI` else `catalyst`, run in the project, `--json`, its own message on failure

FAKE_CATALYST = """
import json, os, sys
if sys.argv[1] == "fail":
    print("catalyst: no such entity KB-9", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:]}))
"""


def test_catalyst_is_run_as_catalyst_cli_says_in_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "fake-catalyst.py"
    script.write_text(FAKE_CATALYST)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("CATALYST_CLI", f"{sys.executable} {script}")
    told = CatalystCLI(project).json("view", "KB-1")
    assert Path(told["cwd"]).resolve() == project.resolve() and told["argv"] == ["view", "KB-1", "--json"]
    with pytest.raises(CatalystError, match=r"^catalyst: no such entity KB-9$"):
        CatalystCLI(project).run("fail")
    monkeypatch.delenv("CATALYST_CLI")
    assert CatalystCLI(project).command == ["catalyst"]


# FR-000006, FR-000017: the policy `/kb-setup` asks for, and each source's kind and visibility, recorded and read back


def test_every_policy_answer_is_recorded_on_the_kb(tmp_path: Path):
    cli = FakeCatalyst(tmp_path)
    policy = KbPolicy(
        title="App KB", serves=["kr-KNOW-000001-Ab3xR9pQ", "kr-KNOW-000002-Ab3xR9pQ"], kind="Reflective",
        classification=Classification.INTERNAL, default_classification=Classification.CONFIDENTIAL,
        hosted_embedding_up_to=Classification.PUBLIC, freshness="7 days", curator="Ada",
    )  # fmt: skip
    kb = cli.records[record_onboarding(cli, policy, PLAN).kb]
    expected = {
        "Serves": "kr-KNOW-000001-Ab3xR9pQ,kr-KNOW-000002-Ab3xR9pQ", "Kind": "Reflective",
        "Classification": "Internal", "Default classification": "Confidential",
        "Hosted embedding up to": "Public", "Freshness": "7 days", "Curator": "Ada",
    }  # fmt: skip
    assert {k: kb[k] for k in expected} == expected


def test_a_sources_kind_and_visibility_are_recorded_and_read_back(tmp_path: Path):
    cli = FakeCatalyst(tmp_path)
    repository = Source(title="app", location="https://github.com/acme/app", kind=SourceKind.REPOSITORY,
                        visibility=Visibility.PUBLIC)  # fmt: skip
    plan = PLAN.model_copy(update={"sources": [PLAN.sources[0], repository]})
    recorded = record_onboarding(cli, POLICY, plan)
    source = cli.records[recorded.sources[1]]
    assert (source["Kind"], source["Visibility"]) == ("Repository", "Public")
    assert read_plan(cli, recorded.kb).sources[1] == repository
    assert cli.records[recorded.sources[0]]["Kind"] == "Criterion"  # a `criterion:` location's own kind


# FR-000011, FR-000014, FR-000035: the vector build selects and writes documents as the folders build does


def test_the_vector_build_writes_the_documents_the_folders_build_writes(repo, tmp_path: Path):  # noqa: F811
    folders = tmp_path / "folders"
    build_folders(repo, folders, INFO)
    vector = tmp_path / "vectors"
    asyncio.run(build_vectors(repo, vector, INFO, EmbeddingPolicy("Local only", local=LOCAL)))

    def documents(out: Path) -> dict[str, str]:
        return {p.relative_to(out).as_posix(): p.read_text() for p in sorted((out / "docs").rglob("*.md"))}

    assert documents(vector) == documents(folders) and documents(folders)
    assert "## Loading it" in (vector / "README.md").read_text()  # how to load it (FR-000014)


def test_the_vector_build_never_reads_what_is_opted_out(tmp_path: Path):
    kb = tmp_path / "kb"
    (kb / "docs" / "guide").mkdir(parents=True)
    (kb / "docs" / "user-generated").mkdir(parents=True)
    (kb / "docs" / "guide" / "page.md").write_text("---\ntitle: Page\nclassification: Public\n---\n\nKept.\n")
    (kb / "docs" / "user-generated" / "map.md").write_text("# Unmarked, and not the project's\n")
    (kb / ".catalystignore").write_text("docs/user-generated\n")
    info = BuildInfo("KB-000001-Ab3xR9pQ", "1.0.0", Classification.PUBLIC, Classification.PUBLIC)
    result = asyncio.run(build_vectors(kb, tmp_path / "out", info, EmbeddingPolicy("Local only", local=LOCAL)))
    chunks = (tmp_path / "out" / "chunks.jsonl").read_text()
    assert result.documents == 1 and "user-generated" not in chunks


# FR-000029: a build without the embedding fields is searched as `text`, with no prefix


def test_a_build_without_a_query_prefix_embeds_the_question_as_it_is(build: Path):  # noqa: F811
    asked: list[str] = []

    async def record(question: str) -> list[float]:
        asked.append(question)
        return await axis_embed(question)

    assert BuildIndex(build).query_prefix == ""
    asyncio.run(BuildIndex(build).search("invoice", mode=Mode.VECTOR, embed=record))
    assert asked == ["invoice"]


def test_a_previous_build_without_an_input_field_is_reused_as_text_only(tmp_path: Path, monkeypatch):
    sent: list[str] = []

    async def fake(model, texts):
        sent.extend(texts)
        return [[float(len(t)), 1.0] for t in texts]

    monkeypatch.setattr(vectors, "_embed", fake)
    kb = tmp_path / "kb"
    (kb / "docs").mkdir(parents=True)
    (kb / "docs" / "a.md").write_text("---\ntitle: A\nclassification: Public\n---\n\nText.\n")
    info = BuildInfo("KB-000001-Ab3xR9pQ", "1.0.0", Classification.PUBLIC, Classification.PUBLIC)
    policy = EmbeddingPolicy("Local only", local=EmbeddingModel(TestEmbeddingModel(dimensions=2), "m", "local"))
    asyncio.run(build_vectors(kb, tmp_path / "old", info, policy, embedding_input="text"))
    manifest = json.loads((tmp_path / "old" / "manifest.json").read_text())
    for field in ("input", "document_prefix", "query_prefix"):
        del manifest["embedding"][field]  # as a build made before they were recorded
    (tmp_path / "old" / "manifest.json").write_text(json.dumps(manifest))
    sent.clear()
    asyncio.run(build_vectors(kb, tmp_path / "text", info, policy, embedding_input="text", previous=tmp_path / "old"))
    assert "Text." not in sent  # read as `text`, so its vectors are reused
    asyncio.run(build_vectors(kb, tmp_path / "ctx", info, policy, previous=tmp_path / "old"))
    assert "A\n\nText." in sent  # not as `context`


# FR-000031, FR-000033: an incremental read re-reads repositories; without `--previous`, all is read and embedded


def _repository(path: Path, text: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "guide.md").write_text(f"# Guide\n\n{text}\n")
    if not (path / ".git").exists():
        subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)


def test_an_incremental_read_always_re_reads_a_repository(tmp_path: Path):
    _repository(tmp_path / "repos" / "app", "First.")
    source = Source(title="app", location="https://github.com/acme/app", kind=SourceKind.REPOSITORY,
                    visibility=Visibility.PUBLIC, classification=Classification.PUBLIC)  # fmt: skip
    kb, hosts = _kb(("KSOURCE-1", source)), {"acme/app": Visibility.PUBLIC}.get
    projects = Projects(tmp_path / "repos")
    stage(kb, tmp_path / "1", projects, host=hosts)
    _repository(tmp_path / "repos" / "app", "Second.")
    stage(kb, tmp_path / "2", projects, host=hosts, previous=tmp_path / "1")
    assert "Second." in (tmp_path / "2" / "docs" / "repositories" / "app" / "guide.md").read_text()


def test_without_previous_every_entity_is_viewed_and_the_journal_never_asked(tmp_path: Path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "catalyst.toml").write_text(
        '[project]\nname = "app"\n[criterion]\nurl = "git@github.com:acme/app-criterion.git"\n'
    )
    projects = Projects(tmp_path)
    first = FakeCriterion(tmp_path)
    stage(_kb(("KSOURCE-2", CRITERION)), tmp_path / "1", projects, catalyst=lambda _: first, host=HOSTS)
    again = FakeCriterion(tmp_path)
    stage(_kb(("KSOURCE-2", CRITERION)), tmp_path / "2", projects, catalyst=lambda _: again, host=HOSTS)
    assert again.viewed == first.viewed and not any(c[0] == "journal" for c in again.calls)


def test_without_previous_every_chunk_is_embedded_again(tmp_path: Path, monkeypatch):
    sent: list[str] = []

    async def fake(model, texts):
        sent.extend(texts)
        return [[1.0, float(len(t))] for t in texts]

    monkeypatch.setattr(vectors, "_embed", fake)
    kb = tmp_path / "kb"
    (kb / "docs").mkdir(parents=True)
    (kb / "docs" / "a.md").write_text("---\ntitle: A\nclassification: Public\n---\n\nText.\n")
    info = BuildInfo("KB-000001-Ab3xR9pQ", "1.0.0", Classification.PUBLIC, Classification.PUBLIC)
    policy = EmbeddingPolicy("Local only", local=EmbeddingModel(TestEmbeddingModel(dimensions=2), "m", "local"))
    asyncio.run(build_vectors(kb, tmp_path / "1", info, policy))
    first = list(sent)
    sent.clear()
    result = asyncio.run(build_vectors(kb, tmp_path / "2", info, policy))
    assert sent == first and result.incremental is None
    assert "incremental" not in json.loads((tmp_path / "2" / "manifest.json").read_text())


# FR-000046: the keyword ranking's weights


def test_the_keyword_ranking_weighs_title_heading_and_text_five_three_one():
    assert KEYWORD_WEIGHTS == (5.0, 3.0, 1.0)


# FR-000016, FR-000024, FR-000045: what each optional extra brings


def test_each_optional_extra_brings_what_its_part_needs():
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]

    def names(extra: str) -> list[str]:
        return [d.split(">")[0].split("=")[0].split(" @")[0].strip() for d in extras[extra]]

    assert "pyarrow" in names("vectors")
    assert "mcp" in names("mcp")
    serve = extras["serve"]
    assert "uvicorn" in names("serve")
    assert any(
        d.startswith("catalyst-users[fastapi] @ git+https://github.com/cantica-tech/catalyst-users@") for d in serve
    )
    base = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    assert not any(d.startswith(("pyarrow", "mcp", "uvicorn", "catalyst-users")) for d in base)


# FR-000044: the service's settings from `CATALYST_USERS_*` only, its secret never returned


def test_the_service_reads_its_settings_from_catalyst_users_environment(build: Path, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    from catalyst_kb_engine.serve import app
    from catalyst_kb_engine.serve_auth import realm_auth

    monkeypatch.setenv("CATALYST_USERS_SERVER", "http://kc.test")
    monkeypatch.setenv("CATALYST_USERS_REALM", "catalyst")
    monkeypatch.setenv("CATALYST_USERS_API_CLIENT_SECRET", "s3cret-never-shown")
    monkeypatch.setenv("KEYCLOAK_URL", "http://not-read.test")
    auth = realm_auth()
    settings = auth.oidc.settings
    assert (settings.server_url, settings.realm) == ("http://kc.test", "catalyst")
    service = TestClient(app(build, auth=auth, embed=axis_embed), raise_server_exceptions=False)
    for path in ("/me", "/search?q=invoice", "/nowhere"):
        answer = service.get(path, headers={"Authorization": "Bearer t"})
        assert "s3cret-never-shown" not in answer.text and "s3cret-never-shown" not in str(answer.headers)


# FR-000058: GitHub's and Azure DevOps' own answers first; the anonymous read only when they cannot answer


@pytest.mark.parametrize(
    ("url", "asked"),
    [
        ("https://github.com/acme/app", "github_visibility"),
        ("https://dev.azure.com/acme/P/_git/app", "azure_visibility"),
    ],
)
def test_the_hosts_own_answer_comes_before_an_anonymous_read(url: str, asked: str, monkeypatch):
    anonymous: list[tuple[str, ...]] = []

    def anonymous_read(*urls: str) -> Visibility:
        anonymous.append(urls)
        return Visibility.PUBLIC

    monkeypatch.setattr(visibility, "anonymous_visibility", anonymous_read)
    found = visibility.repository(url)
    assert found is not None
    path = found.path
    monkeypatch.setattr(visibility, asked, lambda _: Visibility.PRIVATE)
    assert visibility.hosted_visibility(path) is Visibility.PRIVATE and anonymous == []
    monkeypatch.setattr(visibility, asked, lambda _: None)  # the host cannot say
    assert visibility.hosted_visibility(path) is Visibility.PUBLIC and len(anonymous) == 1
