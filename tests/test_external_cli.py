"""Testes E2E da CLI, roteamento legado e airgap salarial para vagas externas (CA-01..CA-16)."""

from __future__ import annotations

import json
import socket
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.email_client import FetchedRawEmail, FolderFetchBatch
from ff_jobs.external_collector import HTTPExternalJobCollector
from ff_jobs.llm import StructuredHTTPLLMClient
from ff_jobs.rebase import RebaseClient
from ff_jobs.schemas import (
    CVBullet,
    CVContactItem,
    CVData,
    CVEducation,
    CVExperience,
    CVHeader,
    CVProject,
    CVSkillCategory,
    CVSkillItem,
    EvidenceGraph,
)
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH
from ff_jobs.verify import ensure_baseline

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "external_golden"


def _public_resolver(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class StepClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 28, 14, 0, 0, tzinfo=UTC)

    def advance(self, **kwargs: int) -> None:
        self.now += timedelta(**kwargs)

    def __call__(self) -> datetime:
        val = self.now
        self.now += timedelta(seconds=1)
        return val


@pytest.fixture(scope="module")
def ext_baseline_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    baseline_path = tmp_path_factory.mktemp("ext_cli_baseline") / "baseline.json"
    ensure_baseline(template_path=TEMPLATE_PATH, baseline_path=baseline_path)
    return baseline_path


def _sample_meta_payload() -> dict[str, Any]:
    return {
        "data": {
            "skills": [
                {"slug": "python", "label": "Python", "total": 200},
                {"slug": "go", "label": "Go", "synonyms": ["Golang"], "total": 80},
                {"slug": "kubernetes", "label": "Kubernetes", "total": 85},
                {"slug": "postgres", "label": "PostgreSQL", "total": 130},
                {"slug": "docker", "label": "Docker", "total": 95},
                {"slug": "aws", "label": "AWS", "total": 150},
                {"slug": "fastapi", "label": "FastAPI", "total": 60},
                {"slug": "pytest", "label": "pytest", "total": 70},
            ],
            "niveis": [{"slug": "senior", "label": "sênior"}],
            "modelos": [{"slug": "pj", "label": "PJ"}],
            "limites": {"por_pagina_max": 50, "por_pagina_padrao": 20},
        }
    }


def _create_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True, text=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "core"\nversion = "0.1.0"\n'
        'dependencies = ["fastapi>=0.115.0", "psycopg>=3.2.0", "pytest>=8.2.0"]\n',
        encoding="utf-8",
    )
    (repo_dir / "app.py").write_text(
        "from fastapi import FastAPI\nimport psycopg\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (repo_dir / "test_app.py").write_text("import pytest\n", encoding="utf-8")
    (repo_dir / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    (repo_dir / "main.tf").write_text('provider "aws" {}\n', encoding="utf-8")
    env = {
        "GIT_AUTHOR_NAME": "Maria Silva",
        "GIT_AUTHOR_EMAIL": "maria@exemplo.com",
        "GIT_COMMITTER_NAME": "Maria Silva",
        "GIT_COMMITTER_EMAIL": "maria@exemplo.com",
        "HOME": str(repo_dir),
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "."],
        check=True,
        capture_output=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "feat: init"],
        check=True,
        capture_output=True,
        env=env,
    )


def _valid_cv_from_graph(graph: EvidenceGraph) -> CVData:
    def _ref(term: str) -> str:
        matches = graph.find_by_term(term)
        assert matches, f"Termo {term!r} ausente"
        return matches[0].id

    return CVData(
        language="pt",
        header=CVHeader(
            full_name="Maria Clara Silva",
            contacts=[
                CVContactItem(label="+55 11 98888-7777"),
                CVContactItem(label="maria@exemplo.com", url="mailto:maria@exemplo.com"),
                CVContactItem(label="GitHub", url="https://github.com/mariaclarasilva"),
            ],
        ),
        summary=(
            "Engenheira de Software Sênior especializada no desenvolvimento e operação de APIs "
            "financeiras de alta disponibilidade em Python e FastAPI com modelagem relacional em "
            "PostgreSQL, empacotamento em containers Docker na AWS e pipelines de testes "
            "automatizados com pytest. Experiência consolidada em otimização de performance com "
            "redução de 40% na latência p99, arquitetura de sistemas distribuídos confiáveis e "
            "entregas contínuas orientadas a impacto de negócio."
        ),
        summary_highlights=["Python", "FastAPI", "PostgreSQL", "Docker", "AWS", "pytest"],
        skills=[
            CVSkillCategory(
                category="Backend & Cloud",
                items=[
                    CVSkillItem(name="Python", evidence_ref=_ref("Python")),
                    CVSkillItem(name="FastAPI", evidence_ref=_ref("FastAPI")),
                    CVSkillItem(name="PostgreSQL", evidence_ref=_ref("PostgreSQL")),
                    CVSkillItem(name="Docker", evidence_ref=_ref("Docker")),
                    CVSkillItem(name="AWS", evidence_ref=_ref("AWS")),
                    CVSkillItem(name="pytest", evidence_ref=_ref("pytest")),
                ],
            )
        ],
        experiences=[
            CVExperience(
                role="Senior Backend Engineer",
                company="FintechBR",
                location="Remoto",
                period="2022 -- Atual",
                bullets=[
                    CVBullet(
                        text=(
                            "Otimizou serviços críticos em Python e FastAPI com PostgreSQL "
                            "obtendo redução de 40% na latência p99."
                        ),
                        evidence_ref="metric:latencia-p99",
                        highlights=["Python", "FastAPI", "PostgreSQL", "40%"],
                        supporting_evidence_refs=[
                            _ref("Python"),
                            _ref("FastAPI"),
                            _ref("PostgreSQL"),
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou containers Docker na AWS e testes com pytest "
                            "para entregas contínuas."
                        ),
                        evidence_ref=_ref("Docker"),
                        highlights=["Docker", "AWS", "pytest"],
                        supporting_evidence_refs=[_ref("AWS"), _ref("pytest")],
                    ),
                ],
            )
        ],
        education=[
            CVEducation(
                degree="Bacharelado em Ciência da Computação",
                institution="USP",
                period="2015 -- 2019",
            )
        ],
        projects=[
            CVProject(
                name="PaymentsCore",
                summary="API transacional em Python e FastAPI com PostgreSQL em Docker.",
                url="https://github.com/mariaclarasilva/payments-core",
                evidence_ref=_ref("FastAPI"),
                highlights=["Python", "FastAPI", "PostgreSQL", "Docker"],
                supporting_evidence_refs=[_ref("Python"), _ref("PostgreSQL"), _ref("Docker")],
            )
        ],
    )


def test_ca01_ca02_ca03_ca04_ca05_add_external_lifecycle_and_errors(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    put_calls: list[tuple[str, dict[str, Any]]] = []
    server_store: dict[str, dict[str, Any]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path.startswith("/api/v1/eu/externas/"):
            ext_id = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode("utf-8"))
            put_calls.append((ext_id, body))

            link = body.get("link") or ""
            if "in-catalog" in link:
                return httpx.Response(
                    409,
                    json={
                        "error": {
                            "code": "in_catalog",
                            "message": "Vaga já existe no catálogo: senior-py-cat",
                            "slug": "senior-py-cat",
                        }
                    },
                )
            if "generic.example.com" in link and ("empresa" not in body or "cargo" not in body):
                return httpx.Response(
                    422,
                    json={
                        "error": {
                            "code": "invalid_params",
                            "message": "empresa e cargo obrigatórios",
                        }
                    },
                )

            existing = server_store.get(ext_id, {})
            is_new = ext_id not in server_store
            merged = {
                "id": ext_id,
                "empresa": body.get("empresa") or existing.get("empresa") or "LeverCo",
                "cargo": body.get("cargo") or existing.get("cargo") or "Senior Go Engineer",
                "link": body["link"] if "link" in body else existing.get("link"),
                "etapa": body.get("etapa") or existing.get("etapa") or "guardada",
                "url_da_ficha": f"https://rebasedev.com.br/jobs/minhas/externas/{ext_id}",
            }
            server_store[ext_id] = merged
            return httpx.Response(201 if is_new else 200, json={"data": merged})

        return httpx.Response(404)

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(handler),
        )
    )
    runner = CliRunner()
    env = {"FF_JOBS_DB_PATH": str(db_file)}

    # CA-01: criação mínima ATS (exatamente 1 PUT, 0 externas)
    res_add = runner.invoke(
        cli_app, ["add-external", "https://jobs.lever.co/leverco/1234"], env=env
    )
    assert res_add.exit_code == 0, res_add.output
    assert len(put_calls) == 1
    created_id, created_body = put_calls[0]
    assert created_body == {"link": "https://jobs.lever.co/leverco/1234"}
    repo = JobRepository(db_file)
    job = repo.get_job(f"ext-{created_id}")
    assert job is not None
    assert job.source == "rebase_external"
    assert job.enriched_at is None
    assert job.hiring_models == ("nao-informado",)

    # CA-02: validações pré-voo (exit 2)
    res_bad_id = runner.invoke(
        cli_app, ["add-external", "--id", "not-uuid", "https://a.com"], env=env
    )
    assert res_bad_id.exit_code == 2
    res_fix_no_etapa = runner.invoke(
        cli_app, ["add-external", "--fixada", "https://a.com"], env=env
    )
    assert res_fix_no_etapa.exit_code == 2
    res_conflict_clear = runner.invoke(
        cli_app,
        ["add-external", "--clear-link", "https://a.com"],
        env=env,
    )
    assert res_conflict_clear.exit_code == 2

    # Dry-run não chama HTTP nem escreve DB (exit 0)
    calls_before = len(put_calls)
    res_dry = runner.invoke(
        cli_app,
        ["add-external", "https://jobs.lever.co/other/999", "--dry-run"],
        env=env,
    )
    assert res_dry.exit_code == 0
    assert len(put_calls) == calls_before

    # CA-03: 409 in_catalog não grava no SQLite (exit 1)
    res_cat = runner.invoke(cli_app, ["add-external", "https://in-catalog.test/1"], env=env)
    assert res_cat.exit_code == 1
    assert "senior-py-cat" in res_cat.output
    assert len(repo.list_jobs()) == 1

    # CA-04: 422 fora de ATS suportado pede --empresa e --cargo (exit 1)
    res_422 = runner.invoke(cli_app, ["add-external", "https://generic.example.com/vaga"], env=env)
    assert res_422.exit_code == 1
    assert "--empresa" in res_422.output and "--cargo" in res_422.output
    assert len(repo.list_jobs()) == 1

    # CA-05: edição idempotente com --id preserva enriched_at e DONE na fila
    with repo.immediate_transaction() as conn:
        conn.execute(
            "UPDATE jobs SET enriched_at = '2026-12-28T15:00:00Z' WHERE slug = ?",
            (f"ext-{created_id}",),
        )
        conn.execute(
            "UPDATE external_enrichment_queue SET state = 'DONE', collection_method = 'lever_api' "
            "WHERE job_slug = ?",
            (f"ext-{created_id}",),
        )
    res_edit = runner.invoke(
        cli_app,
        ["add-external", "--id", created_id, "--etapa", "processo", "--nota", "Call marcada"],
        env=env,
    )
    assert res_edit.exit_code == 0, res_edit.output
    _, edit_body = put_calls[-1]
    assert edit_body == {"etapa": "processo", "nota_no_historico": "Call marcada"}
    edited_job = repo.get_job(f"ext-{created_id}")
    assert edited_job is not None
    assert edited_job.status == JobStatus.APPLIED
    assert edited_job.enriched_at == "2026-12-28T15:00:00Z"


def test_post_put_sqlite_failure_prints_reconciliation_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "jobs.db"

    def handler(request: httpx.Request) -> httpx.Response:
        ext_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            201,
            json={
                "data": {
                    "id": ext_id,
                    "empresa": "Acme",
                    "cargo": "Backend",
                    "link": "https://jobs.lever.co/acme/1",
                    "etapa": "guardada",
                }
            },
        )

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("disk I/O error simulado")

    monkeypatch.setattr(JobRepository, "upsert_external_skeleton", boom)
    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(handler),
        )
    )
    res = CliRunner().invoke(
        cli_app,
        ["add-external", "https://jobs.lever.co/acme/1"],
        env={"FF_JOBS_DB_PATH": str(db_file)},
    )
    assert res.exit_code == 1
    normalized_out = " ".join(res.output.split())
    assert "external_id=" in normalized_out
    assert "ff-jobs fetch --include-externals" in normalized_out


def test_ca06_ca07_ca08_ca09_fetch_externals_preserves_local_enrichment_and_applied(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "jobs.db"
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("target_stack: []\nmin_must_have_score: 0.60\n", encoding="utf-8")

    ext_new_id = str(uuid.uuid4())
    ext_done_id = str(uuid.uuid4())
    ext_closed_applied_id = str(uuid.uuid4())

    repo = JobRepository(db_file)
    # Pre-popula ext_done_id já enriquecida localmente
    from ff_jobs.schemas import ExternalJobRemote

    repo.upsert_external_skeleton(
        remote=ExternalJobRemote.from_api_dict(
            {
                "id": ext_done_id,
                "empresa": "DoneCo",
                "cargo": "Staff Python",
                "link": "https://jobs.lever.co/doneco/1",
                "etapa": "guardada",
            }
        )
    )
    repo.apply_external_enrichment(
        f"ext-{ext_done_id}",
        enriched_payload={
            "slug": f"ext-{ext_done_id}",
            "source": "rebase_external",
            "external_id": ext_done_id,
            "location": "Remote",
            "hiring_models": ["pj"],
            "skills": ["python", "postgres"],
            "description_md": "Custom local description preserved across fetch.",
        },
        collection_method="lever_api",
        salary_info=None,
        hiring_models=["pj"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/eu/externas":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": ext_new_id,
                            "empresa": "NewExtCo",
                            "cargo": "Backend Engineer",
                            "link": "https://boards.greenhouse.io/newext/jobs/1",
                            "etapa": "guardada",
                        },
                        {
                            "id": ext_done_id,
                            "empresa": "DoneCo",
                            "cargo": "Staff Python",
                            "link": "https://jobs.lever.co/doneco/1",
                            "etapa": "guardada",
                            "nota_no_historico": "Atualização remota",
                        },
                        {
                            "id": ext_closed_applied_id,
                            "empresa": "AppliedClosedCo",
                            "cargo": "Principal Engineer",
                            "link": "https://jobs.lever.co/appclosed/1",
                            "etapa": "encerrada",
                            "desfecho": "rejeitada",
                            "historico": [{"etapa": "aplicada"}, {"etapa": "encerrada"}],
                        },
                    ]
                },
            )
        if request.url.path == "/api/v1/eu/vagas":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/v1/agent/jobs":
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "meta": {"pagina": 1, "paginas": 1, "por_pagina": 20, "total": 0},
                },
            )
        return httpx.Response(404)

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(handler),
        )
    )
    res = CliRunner().invoke(
        cli_app,
        ["fetch", "--max-pages", "1"],
        env={"FF_JOBS_DB_PATH": str(db_file), "FF_JOBS_FILTERS_CONFIG": str(filters_file)},
    )
    assert res.exit_code == 0, res.output
    assert "Externas:" in res.output

    # CA-06: esqueleto inédito inserido + CA-09: ignorado por list_pending_for_build
    new_job = repo.get_job(f"ext-{ext_new_id}")
    assert new_job is not None and new_job.enriched_at is None
    pending = repo.list_pending_for_build(limit=10)
    assert [j.slug for j in pending] == [f"ext-{ext_done_id}"]

    # CA-07: enriquecimento local preservado
    done_job = repo.get_job(f"ext-{ext_done_id}")
    assert done_job is not None
    assert done_job.enriched_at is not None
    assert (
        done_job.raw_payload.get("description_md")
        == "Custom local description preserved across fetch."
    )
    assert done_job.hiring_models == ("pj",)

    # CA-08: encerrada com histórico 'aplicada' fica APPLIED sem remote_closed
    closed_app = repo.get_job(f"ext-{ext_closed_applied_id}")
    assert closed_app is not None
    assert closed_app.status == JobStatus.APPLIED
    assert closed_app.dismissed is False


def test_ca10_ca11_ca12_ca13_ca14_enrich_externals_and_env_precedence(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    meta_cache = tmp_path / "meta_cache.json"
    clock = StepClock()
    repo = JobRepository(db_file, clock=clock)

    gh_json = json.loads((FIXTURES_DIR / "greenhouse_job.json").read_text(encoding="utf-8"))
    jsonld_html = (FIXTURES_DIR / "jsonld_graph.html").read_text(encoding="utf-8")

    ext_gh_id = str(uuid.uuid4())
    ext_jl_id = str(uuid.uuid4())
    ext_403_id = str(uuid.uuid4())
    ext_ssrf_id = str(uuid.uuid4())
    ext_nolink_id = str(uuid.uuid4())

    from ff_jobs.schemas import ExternalJobRemote

    for eid, link in (
        (ext_gh_id, "https://boards.greenhouse.io/acme/jobs/4210561007"),
        (ext_jl_id, "https://example.com/jsonld"),
        (ext_403_id, "https://example.com/forbidden"),
        (ext_ssrf_id, "http://169.254.169.254/latest/meta-data/"),
        (ext_nolink_id, None),
    ):
        repo.upsert_external_skeleton(
            ExternalJobRemote.from_api_dict(
                {"id": eid, "empresa": "TestCo", "cargo": "Backend Engineer", "link": link}
            )
        )

    def rebase_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/meta":
            return httpx.Response(200, json=_sample_meta_payload())
        return httpx.Response(404)

    def collector_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=gh_json)
        if request.url.path == "/jsonld":
            return httpx.Response(200, text=jsonld_html)
        if request.url.path == "/forbidden":
            return httpx.Response(403)
        return httpx.Response(404)

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            require_token=False, transport=httpx.MockTransport(rebase_handler)
        ),
        external_collector_factory=lambda: HTTPExternalJobCollector(
            transport=httpx.MockTransport(collector_handler),
            resolver=_public_resolver,
            domain_delay=0.0,
            clock=clock,
        ),
        clock=clock,
    )
    runner = CliRunner()
    env = {"FF_JOBS_DB_PATH": str(db_file), "FF_JOBS_META_CACHE_PATH": str(meta_cache)}

    # Validações pré-voo -> exit 2
    res_no_slug = runner.invoke(cli_app, ["enrich-externals", "--jd-file", "x.md"], env=env)
    assert res_no_slug.exit_code == 2
    res_bad_ext = runner.invoke(
        cli_app,
        ["enrich-externals", "--slug", f"ext-{ext_403_id}", "--jd-file", "vaga.txt"],
        env=env,
    )
    assert res_bad_ext.exit_code == 2
    assert ".md" in res_bad_ext.output
    assert runner.invoke(cli_app, ["enrich-externals", "--re-enrich"], env=env).exit_code == 2

    # Dry-run não grava no banco
    res_dry = runner.invoke(
        cli_app,
        ["enrich-externals", "--slug", f"ext-{ext_gh_id}", "--dry-run"],
        env=env,
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "DRY-RUN" in res_dry.output
    assert repo.get_job(f"ext-{ext_gh_id}").enriched_at is None  # type: ignore[union-attr]

    # Execução real sobre os 4 itens na fila (GH + JSONLD + 403 + SSRF)
    res_run = runner.invoke(cli_app, ["enrich-externals", "--limit", "10"], env=env)
    assert res_run.exit_code == 0, res_run.output
    assert meta_cache.is_file()  # respeitou FF_JOBS_META_CACHE_PATH

    gh_job = repo.get_job(f"ext-{ext_gh_id}")
    assert gh_job is not None and gh_job.enriched_at is not None
    assert "go" in gh_job.raw_payload["skills"]
    assert "postgres" in gh_job.raw_payload["skills"]

    jl_job = repo.get_job(f"ext-{ext_jl_id}")
    assert jl_job is not None and jl_job.salary_source == "announced"
    assert jl_job.raw_payload["collection_method"] == "jsonld"

    from ff_jobs.enrichment import SQLiteEnrichmentQueue

    q = SQLiteEnrichmentQueue(repo, clock=clock)
    assert q.get_item(f"ext-{ext_403_id}").state == "NEEDS_MANUAL"  # type: ignore[union-attr]
    assert q.get_item(f"ext-{ext_ssrf_id}").state == "FAILED"  # type: ignore[union-attr]

    # CA-13: manual via --jd-file Markdown (para vaga sem link e para NEEDS_MANUAL)
    jd_path = tmp_path / "vaga.md"
    jd_path.write_text(
        "# Backend Engineer\n\n- Stack: _Python_ e `PostgreSQL` em Remote Brazil.\n",
        encoding="utf-8",
    )
    res_manual = runner.invoke(
        cli_app,
        [
            "enrich-externals",
            "--slug",
            f"ext-{ext_nolink_id}",
            "--jd-file",
            str(jd_path),
            "--local",
            "Remote",
            "--modelo",
            "pj",
        ],
        env=env,
    )
    assert res_manual.exit_code == 0, res_manual.output
    nolink_job = repo.get_job(f"ext-{ext_nolink_id}")
    assert nolink_job is not None and nolink_job.enriched_at is not None
    assert nolink_job.hiring_models == ("pj",)
    assert "python" in nolink_job.raw_payload["skills"]
    assert "postgres" in nolink_job.raw_payload["skills"]
    nolink_q = q.get_item(f"ext-{ext_nolink_id}")
    assert nolink_q is not None and nolink_q.state == "DONE" and nolink_q.url is None

    # Frontmatter YAML em .markdown + precedência de flag CLI sobre frontmatter
    jd_fm_path = tmp_path / "vaga_403.markdown"
    jd_fm_path.write_text(
        "---\n"
        "local: São Paulo - SP\n"
        "modelo: clt\n"
        "salario: R$ 15.000/mês\n"
        "seniority: sênior\n"
        "---\n\n"
        "## Vaga iFood\n"
        "Atuação com **Kubernetes**, _Go_ e `Docker` em plataforma CI/CD.\n",
        encoding="utf-8",
    )
    res_fm = runner.invoke(
        cli_app,
        [
            "enrich-externals",
            "--slug",
            f"ext-{ext_403_id}",
            "--jd-file",
            str(jd_fm_path),
            "--modelo",
            "pj",
        ],
        env=env,
    )
    assert res_fm.exit_code == 0, res_fm.output
    job_403 = repo.get_job(f"ext-{ext_403_id}")
    assert job_403 is not None and job_403.enriched_at is not None
    assert job_403.hiring_models == ("pj",)
    assert job_403.raw_payload["location"] == "São Paulo - SP"
    assert job_403.salary_monthly_min == pytest.approx(15000.0)
    assert "kubernetes" in job_403.raw_payload["skills"]
    assert "go" in job_403.raw_payload["skills"]
    assert "docker" in job_403.raw_payload["skills"]
    assert q.get_item(f"ext-{ext_403_id}").state == "DONE"  # type: ignore[union-attr]

    # Extensão .MD em maiúsculas também é aceita
    jd_upper_path = tmp_path / "VAGA_UPPER.MD"
    jd_upper_path.write_text(
        "### Platform Engineer\nExperiência com **Python** e **Docker** em produção.\n",
        encoding="utf-8",
    )
    res_upper = runner.invoke(
        cli_app,
        [
            "enrich-externals",
            "--slug",
            f"ext-{ext_403_id}",
            "--jd-file",
            str(jd_upper_path),
            "--dry-run",
        ],
        env=env,
    )
    assert res_upper.exit_code == 0, res_upper.output
    assert "DRY-RUN" in res_upper.output


def test_ca15_routing_mark_applied_dismiss_inbox_sync_and_stats_dedup(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    clock = StepClock()
    repo = JobRepository(db_file, clock=clock)
    ext_id = str(uuid.uuid4())
    ext_slug = f"ext-{ext_id}"

    from ff_jobs.schemas import ExternalJobRemote

    repo.upsert_external_skeleton(
        ExternalJobRemote.from_api_dict(
            {
                "id": ext_id,
                "empresa": "AcmeExt",
                "cargo": "Senior Backend",
                "link": "https://boards.greenhouse.io/acmeext/jobs/1",
                "etapa": "guardada",
            }
        )
    )

    put_calls: list[tuple[str, dict[str, Any]]] = []

    def rebase_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "PUT":
            put_calls.append((request.url.path, body))
            assert "versao_do_cv" not in body
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": ext_id,
                        "empresa": "AcmeExt",
                        "cargo": "Senior Backend",
                        "etapa": body.get("etapa", "aplicada"),
                    }
                },
            )
        if request.method == "GET" and request.url.path == "/api/v1/eu/externas":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": ext_id,
                            "empresa": "AcmeExt",
                            "cargo": "Senior Backend",
                            "link": "https://boards.greenhouse.io/acmeext/jobs/1",
                            "etapa": "aplicada",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    class FakeEmailProvider:
        def fetch_folder(
            self,
            folder: str,
            *,
            uidvalidity: int | None = None,
            last_uid: int = 0,
            since_days: int = 30,
            limit: int | None = None,
        ) -> FolderFetchBatch:
            eml = (
                b"From: AcmeExt Recruiting <no-reply@greenhouse.io>\r\n"
                b"Message-ID: <msg-ext-1@greenhouse.io>\r\n"
                b"Subject: Interview invitation - Senior Backend\r\n"
                b"Date: Mon, 28 Dec 2026 15:00:00 +0000\r\n"
                b"DKIM-Signature: v=1; d=greenhouse.io; s=s1;\r\n"
                b"\r\n"
                b"We would like to invite you to interview for Senior Backend at AcmeExt.\r\n"
            )
            return FolderFetchBatch(
                folder=folder,
                uidvalidity=1,
                highest_uid=1,
                messages=(FetchedRawEmail(uid=1, folder=folder, raw_bytes=eml),),
            )

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(rebase_handler),
        ),
        email_client_factory=lambda _cfg: FakeEmailProvider(),
        clock=clock,
    )
    runner = CliRunner()
    env = {"FF_JOBS_DB_PATH": str(db_file)}

    # dismiss --hide-remote em externa falha fail-fast com exit 1
    res_dismiss_hide = runner.invoke(
        cli_app, ["dismiss", ext_slug, "--hide-remote"], env=env
    )
    assert res_dismiss_hide.exit_code == 1
    assert repo.get_job(ext_slug).dismissed is False  # type: ignore[union-attr]

    # mark-applied --allow-from-new roteia para PUT /api/v1/eu/externas/{uuid}
    res_applied = runner.invoke(
        cli_app, ["mark-applied", ext_slug, "--allow-from-new"], env=env
    )
    assert res_applied.exit_code == 0, res_applied.output
    assert put_calls[-1][0] == f"/api/v1/eu/externas/{ext_id}"
    assert put_calls[-1][1]["etapa"] == "aplicada"

    # inbox-sync --sync-rebase roteia atualização para /eu/externas/{uuid} e deduplica stats
    res_sync = runner.invoke(cli_app, ["inbox-sync", "--sync-rebase"], env=env)
    assert res_sync.exit_code == 0, res_sync.output
    assert any(
        path == f"/api/v1/eu/externas/{ext_id}" and body.get("etapa") == "processo"
        for path, body in put_calls
    )

    res_stats = runner.invoke(cli_app, ["stats", "--json"], env=env)
    assert res_stats.exit_code == 0, res_stats.output
    stats_json = json.loads(res_stats.output)
    assert stats_json["total_applications"] == 1  # ext-<uuid> e <uuid> unificados em ext:<uuid>
    assert stats_json["total_interviews"] == 1


def test_ca16_salary_airgap_sentinel_e2e_build_and_queue_indicators(
    tmp_path: Path,
    ext_baseline_file: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    _create_repo(repo_dir)
    metrics_file = tmp_path / "metrics.yaml"
    metrics_file.write_text(
        'metrics:\n  - id: "metric:latencia-p99"\n    term: "Redução de 40% na latência p99"\n',
        encoding="utf-8",
    )
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("min_must_have_score: 0.60\n", encoding="utf-8")
    sources_file = tmp_path / "sources.yaml"
    sources_file.write_text(
        f'git_author: "maria@exemplo.com"\n'
        f'repos:\n  - "{repo_dir.as_posix()}"\n'
        f'business_metrics_path: "{metrics_file.as_posix()}"\n'
        f'template_path: "{TEMPLATE_PATH.as_posix()}"\n',
        encoding="utf-8",
    )

    db_file = tmp_path / "jobs.db"
    evidence_file = tmp_path / "evidence.json"
    output_dir = tmp_path / "output"
    meta_cache = tmp_path / "meta_cache.json"
    clock = StepClock()

    ext_id = str(uuid.uuid4())
    ext_slug = f"ext-{ext_id}"
    repo = JobRepository(db_file, clock=clock)
    from ff_jobs.schemas import ExternalJobRemote

    repo.upsert_external_skeleton(
        ExternalJobRemote.from_api_dict(
            {
                "id": ext_id,
                "empresa": "SentinelCo",
                "cargo": "Senior Python Engineer",
                "link": "https://jobs.lever.co/sentinelco/1",
                "etapa": "guardada",
                "salario_do_processo": "SENTINEL_SAL_991 USD 12,345/month",
            }
        )
    )

    jd_file = tmp_path / "jd.md"
    jd_file.write_text(
        "# Senior Python Engineer\n\n"
        "Building FastAPI services with **PostgreSQL**, `Docker` and AWS.\n",
        encoding="utf-8",
    )

    captured_llm_requests: list[tuple[str, str]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        raw_req = request.content.decode("utf-8")
        req_json = json.loads(raw_req)
        schema_name = (
            req_json.get("response_format", {}).get("json_schema", {}).get("name", "")
        )
        captured_llm_requests.append((schema_name, raw_req))
        if schema_name == "job_spec":
            content = json.dumps(
                {
                    "hard_blockers": [],
                    "must_haves": ["Python", "PostgreSQL", "Docker"],
                    "nice_to_haves": ["AWS"],
                    "detected_language": "pt",
                }
            )
        else:
            ev_graph = EvidenceGraph.model_validate_json(evidence_file.read_text(encoding="utf-8"))
            content = _valid_cv_from_graph(ev_graph).model_dump_json()

        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "model": "gpt-6.3-astra",
            },
        )

    def rebase_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/meta":
            return httpx.Response(200, json=_sample_meta_payload())
        return httpx.Response(404)

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            require_token=False, transport=httpx.MockTransport(rebase_handler)
        ),
        llm_factory=lambda: StructuredHTTPLLMClient(
            provider="openai",
            api_key="sk-test-key",
            transport=httpx.MockTransport(llm_handler),
        ),
        clock=clock,
    )
    runner = CliRunner()
    env = {
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(ext_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
        "FF_JOBS_META_CACHE_PATH": str(meta_cache),
    }

    assert runner.invoke(cli_app, ["index"], env=env).exit_code == 0

    res_enrich = runner.invoke(
        cli_app,
        [
            "enrich-externals",
            "--slug",
            ext_slug,
            "--jd-file",
            str(jd_file),
            "--salario",
            "USD 12,345/month (SENTINEL_SAL_991)",
            "--modelo",
            "pj",
        ],
        env=env,
    )
    assert res_enrich.exit_code == 0, res_enrich.output

    res_build = runner.invoke(cli_app, ["build", "--limit", "5"], env=env)
    assert res_build.exit_code == 0, res_build.output

    # Airgap sentinela: salary_info está no DB e job_spec.json,
    # mas NUNCA no prompt de synthesize_cv, cv_data.json ou .tex
    built_job = repo.get_job(ext_slug)
    assert built_job is not None
    assert built_job.status == JobStatus.READY_TO_APPLY, (
        f"last_error={built_job.last_error!r} | dismissed={built_job.dismissed} | "
        f"build_out={res_build.output}"
    )
    assert built_job.salary_monthly_min == pytest.approx(12345.0)
    assert "SENTINEL_SAL_991" in (built_job.salary or "")

    job_dir = output_dir / ext_slug
    job_spec_text = (job_dir / "job_spec.json").read_text(encoding="utf-8")
    assert "12345" in job_spec_text

    synth_prompts = [raw for name, raw in captured_llm_requests if name == "cv_data"]
    assert len(synth_prompts) == 1
    assert "SENTINEL_SAL_991" not in synth_prompts[0]
    assert "12,345" not in synth_prompts[0]
    assert "12345" not in synth_prompts[0]

    cv_data_text = (job_dir / "cv_data.json").read_text(encoding="utf-8")
    tex_text = (job_dir / f"cv_{ext_slug}.tex").read_text(encoding="utf-8")
    assert "SENTINEL_SAL_991" not in cv_data_text
    assert "12,345" not in cv_data_text
    assert "SENTINEL_SAL_991" not in tex_text
    assert "12,345" not in tex_text

    # Verifica indicador 'external' em queue
    res_queue = runner.invoke(cli_app, ["queue"], env=env)
    assert res_queue.exit_code == 0, res_queue.output
    assert "external" in res_queue.output
