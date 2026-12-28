"""Testes E2E da CLI, pipeline fail-closed e cliente LLM estruturado (Etapa 6)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.llm import (
    DEFAULT_CLAUDE_FALLBACK_MODELS,
    DEFAULT_GEMINI_FALLBACK_MODELS,
    DEFAULT_OPENAI_FALLBACK_MODELS,
    LLMConfigurationError,
    LLMQuotaExceededError,
    StructuredHTTPLLMClient,
    create_llm_client_from_env,
    fetch_ollama_models,
    list_supported_models,
    normalize_ollama_base_url,
)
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
    EvidenceItem,
    JobSpec,
)
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH
from ff_jobs.verify import ensure_baseline

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH


def _git(repo: Path, *args: str, author_name: str, author_email: str) -> None:
    env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "HOME": str(repo),
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def _create_candidate_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True, text=True)
    (repo_dir / "pyproject.toml").write_text(
        """
[project]
name = "payments-core"
version = "0.1.0"
dependencies = [
    "fastapi>=0.115.0",
    "psycopg>=3.2.0",
    "pytest>=8.2.0",
]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (repo_dir / "app.py").write_text(
        "from fastapi import FastAPI\nimport psycopg\n\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (repo_dir / "test_app.py").write_text("import pytest\n", encoding="utf-8")
    (repo_dir / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    (repo_dir / "main.tf").write_text(
        'provider "aws" {\n  region = "us-east-1"\n}\n',
        encoding="utf-8",
    )

    _git(repo_dir, "add", ".", author_name="Maria Silva", author_email="maria@exemplo.com")
    _git(
        repo_dir,
        "commit",
        "-m",
        "feat: core payments service",
        author_name="Maria Silva",
        author_email="maria@exemplo.com",
    )


@pytest.fixture(scope="module")
def shared_baseline_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    baseline_path = tmp_path_factory.mktemp("cli_baseline") / "baseline.json"
    ensure_baseline(template_path=TEMPLATE_PATH, baseline_path=baseline_path)
    return baseline_path


def _make_valid_cv_from_graph(graph: EvidenceGraph) -> CVData:
    def _ref(term: str) -> str:
        matches = graph.find_by_term(term)
        assert matches, f"Termo {term!r} não encontrado no grafo de teste"
        return matches[0].id

    metric_ref = "metric:latencia-p99"
    assert graph.has_id(metric_ref)

    return CVData(
        language="pt",
        header=CVHeader(
            full_name="Maria Clara Silva",
            contacts=[
                CVContactItem(label="+55 11 98888-7777"),
                CVContactItem(
                    label="maria@exemplo.com",
                    url="mailto:maria@exemplo.com",
                ),
                CVContactItem(
                    label="GitHub",
                    url="https://github.com/mariaclarasilva",
                ),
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
                            "Otimizou serviços críticos em Python e FastAPI com PostgreSQL, "
                            "obtendo redução de 40% na latência p99."
                        ),
                        evidence_ref=metric_ref,
                        highlights=["Python", "FastAPI", "PostgreSQL", "40%"],
                        supporting_evidence_refs=[
                            _ref("Python"),
                            _ref("FastAPI"),
                            _ref("PostgreSQL"),
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou containers Docker na AWS e cobertura automatizada com "
                            "pytest para acelerar entregas contínuas."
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
                summary=(
                    "API transacional em Python e FastAPI com PostgreSQL empacotada em Docker."
                ),
                url="https://github.com/mariaclarasilva/payments-core",
                evidence_ref=_ref("FastAPI"),
                highlights=["Python", "FastAPI", "PostgreSQL", "Docker"],
                supporting_evidence_refs=[
                    _ref("Python"),
                    _ref("PostgreSQL"),
                    _ref("Docker"),
                ],
            )
        ],
    )


class FakeLLMClient:
    """Mock determinístico de `LLMClient` para testes do pipeline e CLI."""

    def __init__(self, *, fail_first_cycle: bool = False, always_fail: bool = False) -> None:
        self.fail_first_cycle = fail_first_cycle
        self.always_fail = always_fail
        self.synthesize_calls: list[tuple[str, tuple[str, ...]]] = []

    def extract_job_spec(
        self,
        *,
        job_payload: Mapping[str, Any],
        evidence_graph: EvidenceGraph,
    ) -> JobSpec:
        slug = str(job_payload.get("slug", ""))
        if "blocked" in slug:
            return JobSpec(
                hard_blockers=["US citizenship required"],
                must_haves=["Python"],
                detected_language="en",
            )
        return JobSpec(
            hard_blockers=[],
            must_haves=["Python", "PostgreSQL", "Docker"],
            nice_to_haves=["AWS"],
            detected_language="pt",
        )

    def synthesize_cv(
        self,
        *,
        job_payload: Mapping[str, Any],
        job_spec: JobSpec,
        evidence_graph: EvidenceGraph,
        candidate_context: Mapping[str, Any] | None = None,
        gate_errors: Sequence[str] = (),
        previous_cv_data: CVData | None = None,
    ) -> CVData:
        slug = str(job_payload.get("slug", ""))
        self.synthesize_calls.append((slug, tuple(gate_errors)))
        base_cv = _make_valid_cv_from_graph(evidence_graph)

        if self.always_fail:
            bad_skill = CVSkillItem(name="Python", evidence_ref="code:inexistente:id")
            return base_cv.model_copy(
                update={"skills": [CVSkillCategory(category="X", items=[bad_skill])]}
            )

        if self.fail_first_cycle and not gate_errors:
            # 1º ciclo injeta Kubernetes (ausente do grafo) para acionar retry fail-closed
            bad_bullet = CVBullet(
                text="Operou clusters Kubernetes globais em produção.",
                evidence_ref=base_cv.skills[0].items[0].evidence_ref,
            )
            bad_exp = base_cv.experiences[0].model_copy(update={"bullets": [bad_bullet]})
            return base_cv.model_copy(update={"experiences": [bad_exp]})

        return base_cv


def test_full_cli_lifecycle_fetch_index_build_queue_mark_applied_and_dismiss(
    tmp_path: Path,
    shared_baseline_file: Path,
) -> None:
    repo_dir = tmp_path / "payments-core"
    _create_candidate_repo(repo_dir)

    metrics_file = tmp_path / "business_metrics.yaml"
    metrics_file.write_text(
        """
metrics:
  - id: "metric:latencia-p99"
    term: "Redução de 40% na latência p99"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text(
        """
target_stack:
  - python
  - postgres
  - docker
  - aws
skills_modo: "ou"
nivel:
  - senior
modelo:
  - pj
q: ""
hard_exclusions:
  - wordpress
min_must_have_score: 0.60
""".strip()
        + "\n",
        encoding="utf-8",
    )

    sources_file = tmp_path / "sources.yaml"
    sources_file.write_text(
        f"""
git_author: "maria@exemplo.com"
repos:
  - "{repo_dir.as_posix()}"
business_metrics_path: "{metrics_file.as_posix()}"
template_path: "{TEMPLATE_PATH.as_posix()}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    db_file = tmp_path / "data" / "jobs.db"
    evidence_file = tmp_path / "data" / "evidence_graph.json"
    output_dir = tmp_path / "output"
    queue_md_file = output_dir / "fila.md"

    put_requests: list[tuple[str, dict[str, Any] | None]] = []

    def rebase_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/meta":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "catalogo": {"vagas": 10, "empresas": 5},
                        "recorte": [],
                        "skills": [
                            {"slug": s, "total": 10, "label": s, "categoria": "x"}
                            for s in ("python", "postgres", "docker", "aws")
                        ],
                        "categorias": [],
                        "niveis": [{"slug": "senior", "label": "sênior", "total": 5}],
                        "modelos": [{"slug": "pj", "label": "PJ", "total": 5}],
                        "limites": {"por_pagina_max": 50, "por_pagina_padrao": 20},
                    }
                },
            )
        if request.url.path == "/api/v1/eu/vagas" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "vaga-ja-em-processo",
                            "etapa": "processo",
                            "externa": False,
                            "oculta": False,
                            "fechada": False,
                            "url_da_ficha": "https://rebasedev.com.br/jobs/eu/vagas/1",
                            "vaga": {
                                "slug": "vaga-ja-em-processo",
                                "title": "Staff Python Engineer",
                                "company": {"name": "GlobalTech", "slug": "globaltech"},
                                "apply_url": "https://jobs.globaltech.io/1",
                                "url": "https://rebasedev.com.br/jobs/vaga-ja-em-processo",
                            },
                        }
                    ],
                    "meta": {
                        "total": 1,
                        "por_etapa": {
                            "guardada": 0,
                            "aplicada": 0,
                            "processo": 1,
                            "oferta": 0,
                            "encerrada": 0,
                        },
                    },
                },
            )
        if request.url.path == "/api/v1/eu/externas":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/v1/agent/jobs":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "senior-python-payments",
                            "title": "Senior Python Backend Engineer",
                            "company": {"name": "PayCo", "slug": "payco"},
                            "apply_url": "https://boards.greenhouse.io/payco/jobs/101",
                            "url": "https://rebasedev.com.br/jobs/senior-python-payments",
                            "salary": "USD 7,000/mo",
                            "hiring_models": ["pj"],
                            "published_at": "2026-12-22",
                            "description": "Python, FastAPI, PostgreSQL, Docker, AWS.",
                        },
                        {
                            "slug": "blocked-visa-role",
                            "title": "Onsite US Engineer",
                            "company": {"name": "USOnly", "slug": "usonly"},
                            "apply_url": "https://usonly.example.com/jobs/2",
                            "url": "https://rebasedev.com.br/jobs/blocked-visa-role",
                            "published_at": "2026-12-21",
                            "description": "US citizenship required.",
                        },
                        {
                            "slug": "manual-dismiss-role",
                            "title": "Backend Engineer",
                            "company": {"name": "OtherCo", "slug": "otherco"},
                            "apply_url": "https://otherco.example.com/jobs/3",
                            "url": "https://rebasedev.com.br/jobs/manual-dismiss-role",
                            "published_at": "2026-12-20",
                            "description": "Python backend.",
                        },
                    ],
                    "meta": {"total": 3, "pagina": 1, "paginas": 1, "por_pagina": 20},
                },
            )
        if request.url.path == "/api/v1/eu/externas" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if request.method == "PUT":
            body = json.loads(request.content.decode("utf-8")) if request.content else None
            put_requests.append((request.url.path, body))
            return httpx.Response(200, json={"data": {"ok": True}})

        return httpx.Response(404, json={"error": {"code": "not_found", "message": "404"}})

    def make_rebase() -> RebaseClient:
        return RebaseClient(
            api_token="rbj_mock_token",
            transport=httpx.MockTransport(rebase_handler),
        )

    fake_llm = FakeLLMClient(fail_first_cycle=True)
    cli_app = create_app(
        rebase_factory=make_rebase,
        llm_factory=lambda: fake_llm,
    )
    runner = CliRunner()
    env = {
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(shared_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    # 1. ff-jobs fetch
    res_fetch = runner.invoke(cli_app, ["fetch", "--max-pages", "1"], env=env)
    assert res_fetch.exit_code == 0, res_fetch.output

    repository = JobRepository(db_file)
    synced_job = repository.get_job("vaga-ja-em-processo")
    assert synced_job is not None and synced_job.status == JobStatus.APPLIED

    # 2. ff-jobs dismiss --hide-remote em uma das vagas antes do build
    res_dismiss = runner.invoke(
        cli_app,
        ["dismiss", "manual-dismiss-role", "--hide-remote", "--reason", "Sem interesse"],
        env=env,
    )
    assert res_dismiss.exit_code == 0, res_dismiss.output
    dismissed_rec = repository.get_job("manual-dismiss-role")
    assert dismissed_rec is not None and dismissed_rec.dismissed is True
    assert dismissed_rec.dismiss_source == "manual"
    assert dismissed_rec.dismiss_reason_code == "manual"
    assert ("/api/v1/eu/ocultas/manual-dismiss-role", None) in put_requests

    # 3. ff-jobs index
    res_index = runner.invoke(cli_app, ["index"], env=env)
    assert res_index.exit_code == 0, res_index.output
    assert evidence_file.is_file()

    # 4. ff-jobs build (testa Hard-Blocker Gate em blocked-visa-role + retry 2 ciclos + 5/5 PASS)
    res_build = runner.invoke(cli_app, ["build", "--limit", "5"], env=env)
    assert res_build.exit_code == 0, res_build.output

    blocked_rec = repository.get_job("blocked-visa-role")
    assert blocked_rec is not None
    assert blocked_rec.dismissed is True
    assert blocked_rec.status == JobStatus.NEW
    assert blocked_rec.dismiss_source == "cutoff"
    assert blocked_rec.dismiss_reason_code == "hard_blocker"
    blocked_spec = blocked_rec.parse_job_spec()
    blocked_details = blocked_rec.parse_cutoff_details()
    assert blocked_spec is not None
    assert blocked_details is not None
    assert blocked_details.approved is False
    assert blocked_details.reason_code == "hard_blocker"
    assert blocked_details.triggered_hard_blockers
    # Hard-Blocker Gate nunca chama synthesize_cv para vagas bloqueadas
    assert all(call_slug != "blocked-visa-role" for call_slug, _ in fake_llm.synthesize_calls)

    ready_rec = repository.get_job("senior-python-payments")
    assert ready_rec is not None
    assert ready_rec.status == JobStatus.READY_TO_APPLY
    assert ready_rec.cv_sha256 is not None and len(ready_rec.cv_sha256) == 64
    assert ready_rec.parse_job_spec() is not None
    ready_details = ready_rec.parse_cutoff_details()
    assert ready_details is not None and ready_details.approved is True

    # Verifica todos os 6 artefatos obrigatórios em output/<slug>/
    slug_dir = output_dir / "senior-python-payments"
    for artifact_name in (
        "vaga.json",
        "job_spec.json",
        "cv_data.json",
        "cv_senior-python-payments.tex",
        "cv_senior-python-payments.pdf",
        "verification_report.json",
    ):
        assert (slug_dir / artifact_name).is_file(), f"Artefato ausente: {artifact_name}"

    # Confirma que houve retry no ciclo 2 recebendo gate_errors do ciclo 1
    payments_calls = [
        errs for s, errs in fake_llm.synthesize_calls if s == "senior-python-payments"
    ]
    assert len(payments_calls) == 2
    assert payments_calls[0] == ()
    assert any("Kubernetes" in e for e in payments_calls[1])

    # 5. ff-jobs queue --export output/fila.md
    res_queue = runner.invoke(
        cli_app,
        ["queue", "--export", str(queue_md_file)],
        env=env,
    )
    assert res_queue.exit_code == 0, res_queue.output
    assert queue_md_file.is_file()
    md_text = queue_md_file.read_text(encoding="utf-8")
    assert "- [ ] **PayCo — Senior Python Backend Engineer**" in md_text
    assert "https://boards.greenhouse.io/payco/jobs/101" in md_text

    # 6. ff-jobs mark-applied <slug>
    res_applied = runner.invoke(cli_app, ["mark-applied", "senior-python-payments"], env=env)
    assert res_applied.exit_code == 0, res_applied.output

    final_rec = repository.get_job("senior-python-payments")
    assert final_rec is not None and final_rec.status == JobStatus.APPLIED

    applied_puts = [
        body for path, body in put_requests if path == "/api/v1/eu/vagas/senior-python-payments"
    ]
    assert len(applied_puts) == 1
    applied_payload = applied_puts[0]
    assert applied_payload is not None
    assert applied_payload["etapa"] == "aplicada"
    assert applied_payload["vez"] == "empresa"
    assert ready_rec.cv_sha256 in applied_payload["nota"]
    assert "versao_do_cv" not in applied_payload


def test_build_records_failure_after_3_failed_cycles_and_preserves_logs(
    tmp_path: Path,
    shared_baseline_file: Path,
) -> None:
    repo_dir = tmp_path / "fail-repo"
    _create_candidate_repo(repo_dir)
    metrics_file = tmp_path / "metrics.yaml"
    metrics_file.write_text(
        'metrics:\n  - id: "metric:latencia-p99"\n    term: "40%"\n',
        encoding="utf-8",
    )
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("min_must_have_score: 0.5\n", encoding="utf-8")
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

    repository = JobRepository(db_file)
    repository.upsert_new_job(
        slug="failing-cv-job",
        company="FailCorp",
        title="Backend Dev",
        apply_url="https://failcorp.test/1",
        raw_payload={"description": "Python, PostgreSQL, Docker"},
    )

    always_bad_llm = FakeLLMClient(always_fail=True)
    cli_app = create_app(llm_factory=lambda: always_bad_llm)
    runner = CliRunner()
    env = {
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(shared_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    assert runner.invoke(cli_app, ["index"], env=env).exit_code == 0
    res_build = runner.invoke(cli_app, ["build", "--slug", "failing-cv-job"], env=env)
    assert res_build.exit_code == 0, res_build.output

    failed_rec = repository.get_job("failing-cv-job")
    assert failed_rec is not None
    assert failed_rec.status == JobStatus.NEW
    assert failed_rec.attempts == 1
    assert failed_rec.last_error is not None
    assert "code:inexistente:id" in failed_rec.last_error
    assert (output_dir / "failing-cv-job" / "build_failure.log").is_file()
    assert len(always_bad_llm.synthesize_calls) == 3


def test_cli_fetch_marks_remote_closed_without_touching_manual_or_applied(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "jobs.db"
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("target_stack: []\nmin_must_have_score: 0.60\n", encoding="utf-8")

    repo = JobRepository(db_file)
    repo.upsert_new_job("new-will-close", "Acme", "Backend", "https://acme.test/1")
    repo.upsert_new_job("manual-stays-manual", "Beta", "Backend", "https://beta.test/2")
    repo.mark_dismissed(
        "manual-stays-manual",
        reason="Sem interesse",
        dismiss_source="manual",
        dismiss_reason_code="manual",
    )
    repo.upsert_new_job("applied-stays-applied", "Gamma", "Backend", "https://gamma.test/3")
    repo.mark_applied("applied-stays-applied", allow_from_new=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/eu/vagas":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "new-will-close",
                            "etapa": "encerrada",
                            "oculta": False,
                            "fechada": True,
                            "vaga": {"slug": "new-will-close"},
                        },
                        {
                            "slug": "manual-stays-manual",
                            "etapa": "encerrada",
                            "oculta": True,
                            "fechada": True,
                            "vaga": {"slug": "manual-stays-manual"},
                        },
                        {
                            "slug": "applied-stays-applied",
                            "etapa": "encerrada",
                            "oculta": True,
                            "fechada": True,
                            "vaga": {"slug": "applied-stays-applied"},
                        },
                    ]
                },
            )
        if request.url.path == "/api/v1/eu/externas":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/v1/agent/jobs":
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "meta": {"pagina": 1, "paginas": 1, "por_pagina": 20, "total": 0},
                },
            )
        raise AssertionError(f"Rota inesperada: {request.url.path}")

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(handler),
        )
    )
    res = CliRunner().invoke(
        cli_app,
        ["fetch", "--max-pages", "1"],
        env={
            "FF_JOBS_DB_PATH": str(db_file),
            "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        },
    )
    assert res.exit_code == 0, res.output

    closed = repo.get_job("new-will-close")
    assert closed is not None
    assert closed.dismissed is True
    assert closed.dismiss_source == "remote"
    assert closed.dismiss_reason_code == "remote_closed"

    manual = repo.get_job("manual-stays-manual")
    assert manual is not None
    assert manual.dismissed is True
    assert manual.dismiss_source == "manual"
    assert manual.dismiss_reason_code == "manual"

    applied = repo.get_job("applied-stays-applied")
    assert applied is not None
    assert applied.status == JobStatus.APPLIED
    assert applied.dismissed is False
    assert applied.dismiss_source is None


def test_structured_http_llm_client_openai_and_gemini_transports() -> None:
    sample_spec_json = json.dumps(
        {
            "hard_blockers": [],
            "must_haves": ["Python"],
            "nice_to_haves": ["Docker"],
            "detected_language": "en",
        }
    )

    def openai_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer sk-test"
        body = json.loads(request.content.decode("utf-8"))
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": sample_spec_json}}]},
        )

    with StructuredHTTPLLMClient(
        provider="openai",
        api_key="sk-test",
        transport=httpx.MockTransport(openai_handler),
    ) as openai_client:
        spec = openai_client.extract_job_spec(
            job_payload={"title": "Python Eng"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec.must_haves == ["Python"]
        assert spec.detected_language == "en"

    assert DEFAULT_GEMINI_FALLBACK_MODELS == (
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    )

    seen_gemini_paths: list[str] = []
    recorded_sleeps: list[float] = []
    flash_38_calls = 0

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        nonlocal flash_38_calls
        seen_gemini_paths.append(request.url.path)
        assert request.headers["x-goog-api-key"] == "gem-test"
        body = json.loads(request.content.decode("utf-8"))
        assert "$defs" not in json.dumps(body["generationConfig"]["responseJsonSchema"])

        # Verifica compactação do prompt (metadados inúteis omitidos)
        user_text = body["contents"][0]["parts"][0]["text"]
        assert "campo_inutil_do_catalogo" not in user_text
        if "gemma" not in request.url.path:
            assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
        else:
            assert "thinkingConfig" not in body["generationConfig"]

        if request.url.path in (
            "/v1beta/models/gemini-helium:generateContent",
            "/v1beta/models/gemini-4-hydrogen:generateContent",
        ):
            # Simula 429 Free Tier com limit: 0 (avança sem sleep para o próximo da cadeia)
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "message": "Quota exceeded for metric: free_tier_input_token, limit: 0",
                    }
                },
            )
        if request.url.path == "/v1beta/models/gemini-3.8-flash:generateContent":
            flash_38_calls += 1
            if flash_38_calls == 1:
                # Simula 429 transitório com retryDelay explícito de 3.5s
                return httpx.Response(
                    429,
                    json={
                        "error": {
                            "code": 429,
                            "message": "Rate limit reached. Please retry in 3.5s.",
                            "details": [{"retryDelay": "3.5s"}],
                        }
                    },
                )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "raciocínio interno..."},
                                {"text": sample_spec_json},
                            ]
                        }
                    }
                ]
            },
        )

    # Alias curto 'gemma-4' e legado 'gemini-gemma-4' resolvem para 'gemma-4-31b-it'
    with create_llm_client_from_env(
        environ={
            "FF_JOBS_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "gem-test",
            "FF_JOBS_LLM_MODEL": "gemma-4",
        },
        transport=httpx.MockTransport(gemini_handler),
        sleep_fn=recorded_sleeps.append,
    ) as gemma_client:
        assert gemma_client.model == "gemma-4-31b-it"
        spec2 = gemma_client.extract_job_spec(
            job_payload={"title": "Python Eng", "campo_inutil_do_catalogo": "lixo"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec2.nice_to_haves == ["Docker"]
        assert seen_gemini_paths[-1] == "/v1beta/models/gemma-4-31b-it:generateContent"

    with create_llm_client_from_env(
        environ={
            "FF_JOBS_LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "gem-test",
            "FF_JOBS_LLM_MODEL": "gemini-gemma-4",
        },
        transport=httpx.MockTransport(gemini_handler),
        sleep_fn=recorded_sleeps.append,
    ) as legacy_gemma_client:
        assert legacy_gemma_client.model == "gemma-4-31b-it"

    # Sem FF_JOBS_LLM_MODEL:
    # helium (429 limit:0 -> 0 sleep) -> hydrogen (429 limit:0 -> 0 sleep)
    # -> 3.8-flash (429 transitório -> sleep 3.5s -> 200 OK e fixa modelo em gemini-3.8-flash)
    seen_gemini_paths.clear()
    recorded_sleeps.clear()
    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        transport=httpx.MockTransport(gemini_handler),
        sleep_fn=recorded_sleeps.append,
    ) as default_gemini:
        assert default_gemini.model == "gemini-helium"
        spec3 = default_gemini.extract_job_spec(
            job_payload={"title": "Python Eng", "campo_inutil_do_catalogo": "lixo"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec3.must_haves == ["Python"]
        assert default_gemini.model == "gemini-3.8-flash"
        assert recorded_sleeps == [pytest.approx(3.5)]
        assert seen_gemini_paths == [
            "/v1beta/models/gemini-helium:generateContent",
            "/v1beta/models/gemini-4-hydrogen:generateContent",
            "/v1beta/models/gemini-3.8-flash:generateContent",
            "/v1beta/models/gemini-3.8-flash:generateContent",
        ]

    # Quando todos os modelos da cadeia estão com cota esgotada -> LLMQuotaExceededError
    def all_exhausted_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"code": 429, "message": "Quota exceeded, limit: 0"}},
        )

    exhausted_paths: list[str] = []

    def tracking_exhausted(request: httpx.Request) -> httpx.Response:
        exhausted_paths.append(request.url.path)
        return all_exhausted_handler(request)

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        transport=httpx.MockTransport(tracking_exhausted),
        sleep_fn=lambda _: None,
    ) as exhausted_client:
        with pytest.raises(LLMQuotaExceededError, match="gemma-4-26b-a4b-it \\(HTTP 429\\)"):
            exhausted_client.extract_job_spec(
                job_payload={"title": "Python Eng"},
                evidence_graph=EvidenceGraph(),
            )
    assert exhausted_paths == [
        "/v1beta/models/gemini-helium:generateContent",
        "/v1beta/models/gemini-4-hydrogen:generateContent",
        "/v1beta/models/gemini-3.8-flash:generateContent",
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
        "/v1beta/models/gemma-4-31b-it:generateContent",
        "/v1beta/models/gemma-4-26b-a4b-it:generateContent",
    ]

    # Se modelos anteriores derem 429 e apenas o último der 404, não mascara como 404
    def mixed_429_and_trailing_404(request: httpx.Request) -> httpx.Response:
        if "gemma-4-26b-a4b-it" in request.url.path:
            return httpx.Response(404, json={"error": {"code": 404, "message": "not found"}})
        if "gemini-3.8-flash" in request.url.path:
            return httpx.Response(503, json={"error": {"code": 503, "message": "high demand"}})
        return httpx.Response(429, json={"error": {"code": 429, "message": "limit: 0"}})

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        transport=httpx.MockTransport(mixed_429_and_trailing_404),
        sleep_fn=lambda _: None,
    ) as mixed_client:
        with pytest.raises(LLMQuotaExceededError) as exc_info:
            mixed_client.extract_job_spec(
                job_payload={"title": "Python Eng"},
                evidence_graph=EvidenceGraph(),
            )
        err_text = str(exc_info.value)
        assert "gemini-helium (HTTP 429)" in err_text
        assert "gemini-3.8-flash (HTTP 503)" in err_text
        assert "gemma-4-26b-a4b-it (HTTP 404)" in err_text

    # Modelos com cota irrecuperável (limit: 0) não são reconsultados na chamada seguinte
    session_paths: list[str] = []
    hydrogen_ok_once = False

    def multi_call_session_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hydrogen_ok_once
        session_paths.append(request.url.path)
        if "gemini-helium" in request.url.path:
            return httpx.Response(429, json={"error": {"code": 429, "message": "limit: 0"}})
        if "gemini-4-hydrogen" in request.url.path:
            if not hydrogen_ok_once:
                hydrogen_ok_once = True
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": sample_spec_json}]}}]},
                )
            return httpx.Response(503, json={"error": {"code": 503, "message": "high demand"}})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": sample_spec_json}]}}]},
        )

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        transport=httpx.MockTransport(multi_call_session_handler),
        sleep_fn=lambda _: None,
    ) as session_client:
        session_client.extract_job_spec(
            job_payload={"title": "Job 1"},
            evidence_graph=EvidenceGraph(),
        )
        assert session_client.model == "gemini-4-hydrogen"
        session_paths.clear()
        session_client.extract_job_spec(
            job_payload={"title": "Job 2"},
            evidence_graph=EvidenceGraph(),
        )
        assert session_client.model == "gemini-3.8-flash"
        assert session_paths == [
            "/v1beta/models/gemini-4-hydrogen:generateContent",
            "/v1beta/models/gemini-3.8-flash:generateContent",
        ]

    with pytest.raises(LLMConfigurationError):
        create_llm_client_from_env(environ={})


def test_quota_exceeded_429_aborts_build_without_incrementing_sqlite_attempts(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "jobs.db"
    repository = JobRepository(db_file)
    repository.upsert_new_job("job-a", "Acme", "Eng A", "https://acme.test/a")
    repository.upsert_new_job("job-b", "Acme", "Eng B", "https://acme.test/b")

    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("min_must_have_score: 0.6\n", encoding="utf-8")
    sources_file = tmp_path / "sources.yaml"
    sources_file.write_text(
        f'git_author: "dev@test.com"\nrepos: []\ntemplate_path: "{TEMPLATE_PATH.as_posix()}"\n',
        encoding="utf-8",
    )
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text(EvidenceGraph().model_dump_json(), encoding="utf-8")

    class QuotaExhaustedLLM:
        def extract_job_spec(
            self,
            *,
            job_payload: Mapping[str, Any],
            evidence_graph: EvidenceGraph,
        ) -> JobSpec:
            raise LLMQuotaExceededError(
                "Cota 429 esgotada (modelos tentados: [gemini-helium (HTTP 429), "
                "gemma-4-31b-it (HTTP 429)])"
            )

        def synthesize_cv(self, **kwargs: Any) -> CVData:
            raise AssertionError("Não deveria sintetizar CV após 429")

    cli_app = create_app(llm_factory=lambda: QuotaExhaustedLLM())
    res = CliRunner().invoke(
        cli_app,
        ["build", "--limit", "5"],
        env={
            "FF_JOBS_DB_PATH": str(db_file),
            "FF_JOBS_FILTERS_CONFIG": str(filters_file),
            "FF_JOBS_SOURCES_CONFIG": str(sources_file),
            "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
            "FF_JOBS_OUTPUT_DIR": str(tmp_path / "output"),
        },
    )
    assert res.exit_code == 1
    assert "429" in res.output
    # Garante que Rich não engole `[...]` como tag de markup na saída de erro da CLI
    normalized_output = " ".join(res.output.split())
    assert "[gemini-helium (HTTP 429), gemma-4-31b-it (HTTP 429)]" in normalized_output

    # Nenhuma vaga teve attempts incrementado por erro global de cota
    for slug in ("job-a", "job-b"):
        rec = repository.get_job(slug)
        assert rec is not None
        assert rec.attempts == 0
        assert rec.last_error is None


def test_ollama_local_and_private_cloud_structured_outputs_and_model_discovery() -> None:
    assert normalize_ollama_base_url(None) == "http://localhost:11434"
    assert normalize_ollama_base_url("0.0.0.0:11434") == "http://127.0.0.1:11434"
    assert (
        normalize_ollama_base_url("https://ollama.minha-cloud.internal/api/")
        == "https://ollama.minha-cloud.internal"
    )

    sample_spec_json = json.dumps(
        {
            "hard_blockers": [],
            "must_haves": ["Go", "PostgreSQL"],
            "nice_to_haves": ["Docker"],
            "detected_language": "pt",
        }
    )

    captured_auth: list[str | None] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append(request.headers.get("Authorization"))
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen3:14b",
                            "size": 9_000_000_000,
                            "details": {
                                "family": "qwen3",
                                "parameter_size": "14B",
                                "quantization_level": "Q4_K_M",
                            },
                        },
                        {"name": "gemma4:12b", "size": 7_500_000_000, "details": {}},
                    ]
                },
            )
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            assert body["stream"] is False
            assert body["model"] == "qwen3:14b"
            assert isinstance(body["format"], dict)
            assert body["format"]["type"] == "object"
            # Simula modelo de raciocínio local emitindo <think> antes do JSON
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "content": f"<think>analisando vaga...</think>\n{sample_spec_json}",
                    },
                    "done": True,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    mock_transport = httpx.MockTransport(ollama_handler)

    # 1. Descoberta de modelos via GET /api/tags
    discovered = fetch_ollama_models(
        base_url="https://ollama.minha-cloud.internal",
        api_key="cloud-secret-token",
        transport=mock_transport,
    )
    assert [m["name"] for m in discovered] == ["qwen3:14b", "gemma4:12b"]
    assert captured_auth[-1] == "Bearer cloud-secret-token"

    # 2. Ollama local sem API key (não exige token)
    with create_llm_client_from_env(
        environ={"OLLAMA_HOST": "127.0.0.1:11434"},
        provider_override="ollama",
        model_override="qwen3:14b",
        transport=mock_transport,
    ) as local_ollama:
        assert local_ollama.provider == "ollama"
        assert local_ollama.base_url == "http://127.0.0.1:11434"
        spec = local_ollama.extract_job_spec(
            job_payload={"title": "Engenheiro Go"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec.must_haves == ["Go", "PostgreSQL"]
        assert captured_auth[-1] is None

    # 3. Ollama em cloud particular com OLLAMA_API_KEY + OLLAMA_HOST
    with create_llm_client_from_env(
        environ={
            "FF_JOBS_LLM_PROVIDER": "ollama",
            "FF_JOBS_LLM_MODEL": "qwen3:14b",
            "OLLAMA_HOST": "https://ollama.minha-cloud.internal/api",
            "OLLAMA_API_KEY": "private-cloud-token",
        },
        transport=mock_transport,
    ) as cloud_ollama:
        assert cloud_ollama.base_url == "https://ollama.minha-cloud.internal"
        spec_cloud = cloud_ollama.extract_job_spec(
            job_payload={"title": "Engenheiro Go"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec_cloud.detected_language == "pt"
        assert captured_auth[-1] == "Bearer private-cloud-token"

    # Sem --model lista os modelos disponíveis no servidor Ollama na mensagem de erro
    with pytest.raises(LLMConfigurationError, match="qwen3:14b, gemma4:12b"):
        create_llm_client_from_env(
            environ={"FF_JOBS_LLM_PROVIDER": "ollama"},
            transport=mock_transport,
        )


def test_gemini_read_timeout_retries_and_falls_back_to_next_model_in_chain() -> None:
    sample_spec_json = json.dumps(
        {
            "hard_blockers": [],
            "must_haves": ["Python"],
            "nice_to_haves": [],
            "detected_language": "pt",
        }
    )
    called_paths: list[str] = []
    sleeps: list[float] = []

    def timeout_on_hydrogen_handler(request: httpx.Request) -> httpx.Response:
        called_paths.append(request.url.path)
        if "gemini-helium" in request.url.path:
            return httpx.Response(429, json={"error": {"message": "limit: 0"}})
        if "gemini-4-hydrogen" in request.url.path:
            raise httpx.ReadTimeout("The read operation timed out")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": sample_spec_json}]}}]},
        )

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        transport=httpx.MockTransport(timeout_on_hydrogen_handler),
        sleep_fn=sleeps.append,
    ) as client:
        spec = client.extract_job_spec(
            job_payload={"title": "Senior Python"},
            evidence_graph=EvidenceGraph(),
        )

    assert spec.must_haves == ["Python"]
    # Após 1 retry de timeout em hydrogen, avança para gemini-3.8-flash e fixa nele
    assert client.model == "gemini-3.8-flash"
    assert sleeps == [pytest.approx(2.0)]
    assert called_paths == [
        "/v1beta/models/gemini-helium:generateContent",
        "/v1beta/models/gemini-4-hydrogen:generateContent",
        "/v1beta/models/gemini-4-hydrogen:generateContent",
        "/v1beta/models/gemini-3.8-flash:generateContent",
    ]


def test_claude_provider_sonnet_haiku_fallback_and_openai_supported_models() -> None:
    sample_spec_json = json.dumps(
        {
            "hard_blockers": [],
            "must_haves": ["Python", "PostgreSQL"],
            "nice_to_haves": ["Docker"],
            "detected_language": "en",
        }
    )

    assert DEFAULT_CLAUDE_FALLBACK_MODELS == (
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
    )
    assert DEFAULT_OPENAI_FALLBACK_MODELS == (
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
    )

    claude_models_called: list[str] = []

    def claude_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "sk-ant-test"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content.decode("utf-8"))
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
        claude_models_called.append(body["model"])
        if body["model"] == "claude-sonnet-5-6":
            return httpx.Response(529, json={"error": {"type": "overloaded_error"}})
        return httpx.Response(
            200,
            json={
                "id": "msg_123",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "analisando..."},
                    {"type": "text", "text": sample_spec_json},
                ],
            },
        )

    # 1. Auto-detecção por ANTHROPIC_API_KEY + fallback sonnet -> haiku em 529
    with create_llm_client_from_env(
        environ={"ANTHROPIC_API_KEY": "sk-ant-test"},
        transport=httpx.MockTransport(claude_handler),
        sleep_fn=lambda _: None,
    ) as claude_client:
        assert claude_client.provider == "claude"
        assert claude_client.model == "claude-sonnet-5-6"
        spec = claude_client.extract_job_spec(
            job_payload={"title": "Senior Backend"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec.must_haves == ["Python", "PostgreSQL"]
        assert claude_client.model == "claude-haiku-5-5"
        assert claude_models_called == ["claude-sonnet-5-6", "claude-haiku-5-5"]

    # 2. Aliases explícitos ('haiku' e 'sonnet') + alias de provedor 'anthropic'
    with create_llm_client_from_env(
        environ={"CLAUDE_API_KEY": "sk-ant-test"},
        provider_override="anthropic",
        model_override="haiku",
        transport=httpx.MockTransport(claude_handler),
    ) as haiku_client:
        assert haiku_client.provider == "claude"
        assert haiku_client.model == "claude-haiku-5-5"
        spec_h = haiku_client.extract_job_spec(
            job_payload={"title": "Senior Backend"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec_h.detected_language == "en"

    # 3. OpenAI: fallback sol -> terra e retry sem temperature em HTTP 400
    openai_calls: list[tuple[str, bool]] = []

    def openai_fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        openai_calls.append((body["model"], "temperature" in body))
        if body["model"] == "gpt-6.2-sol":
            return httpx.Response(404, json={"error": {"message": "model not found"}})
        if body["model"] == "gpt-6.1-terra" and "temperature" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unsupported parameter: temperature"}},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": sample_spec_json}}]},
        )

    with create_llm_client_from_env(
        environ={"OPENAI_API_KEY": "sk-openai-test"},
        transport=httpx.MockTransport(openai_fallback_handler),
        sleep_fn=lambda _: None,
    ) as openai_client:
        assert openai_client.model == "gpt-6.2-sol"
        spec_o = openai_client.extract_job_spec(
            job_payload={"title": "Senior Backend"},
            evidence_graph=EvidenceGraph(),
        )
        assert spec_o.must_haves == ["Python", "PostgreSQL"]
        assert openai_client.model == "gpt-6.1-terra"
        assert openai_calls == [
            ("gpt-6.2-sol", True),
            ("gpt-6.1-terra", True),
            ("gpt-6.1-terra", False),
        ]

    # Alias 'gpt-6' resolve para gpt-6.2-sol e '3.8-flash' para gemini-3.8-flash
    with create_llm_client_from_env(
        environ={"OPENAI_API_KEY": "sk-openai-test"},
        model_override="gpt-6",
        transport=httpx.MockTransport(openai_fallback_handler),
    ) as gpt6_alias_client:
        assert gpt6_alias_client.model == "gpt-6.2-sol"

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        model_override="3.8-flash",
    ) as gemini38_client:
        assert gemini38_client.model == "gemini-3.8-flash"

    # 4. Catálogo + subcomando CLI `ff-jobs models` lista apenas modelos mais simples/enxutos
    all_ids = {m.model_id for m in list_supported_models()}
    assert {
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
    } <= all_ids
    assert {"gemini-4-neon", "gemini-4-carbon", "claude-opus-5-6", "gpt-6.3-astra"}.isdisjoint(
        all_ids
    )

    res_models = CliRunner().invoke(create_app(), ["models"])
    assert res_models.exit_code == 0, res_models.output
    assert "gemini-helium" in res_models.output
    assert "gemini-4-hydrogen" in res_models.output
    assert "gemini-3.8-flash" in res_models.output
    assert "claude-sonnet-5-6" in res_models.output
    assert "claude-haiku-5-5" in res_models.output
    assert "gpt-6.2-sol" in res_models.output
    assert "gpt-6.1-terra" in res_models.output
    assert "gpt-6-luna" in res_models.output
    assert "gemini-4-neon" not in res_models.output
    assert "claude-opus-5-6" not in res_models.output
    assert "gpt-6.3-astra" not in res_models.output


def test_extract_job_spec_sends_candidate_profile_to_avoid_false_hard_blockers() -> None:
    captured_payload: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_json = body["contents"][0]["parts"][0]["text"]
        captured_payload.update(json.loads(user_json))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "hard_blockers": [],
                                            "must_haves": ["Java", "Spring Boot"],
                                            "nice_to_haves": ["AWS"],
                                            "detected_language": "en",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    graph = EvidenceGraph(
        items=[
            EvidenceItem(
                id="code:repo:java",
                term="Java",
                source_type="code_authored",
                pointer="commit:abc|file:App.java",
                repo="repo",
                verified_import=True,
            ),
            EvidenceItem(
                id="metric:en",
                term="Inglês Avançado (C1)",
                source_type="declared_metric",
                pointer="business_metrics.yaml:metrics[0]",
                repo=None,
                verified_import=False,
            ),
        ]
    )
    candidate_context = {
        "experiences": [{"location": "Remoto (Brasil)", "company": "Acme", "role": "SWE"}],
    }

    with create_llm_client_from_env(
        environ={"GEMINI_API_KEY": "gem-test"},
        model_override="gemini-4-hydrogen",
        transport=httpx.MockTransport(handler),
    ) as client:
        spec = client.extract_job_spec(
            job_payload={"title": "Senior Java Engineer (Brazil)"},
            evidence_graph=graph,
            candidate_context=candidate_context,
        )

    assert spec.hard_blockers == []
    assert captured_payload["candidate_verified_terms"] == ["Java"]
    assert captured_payload["candidate_profile"]["locations"] == ["Remoto (Brasil)"]
    assert "Inglês Avançado (C1)" in captured_payload["candidate_profile"]["declared_facts"]


def test_cli_build_tracks_429_fallback_model_across_rich_report_and_sqlite(
    tmp_path: Path,
    shared_baseline_file: Path,
) -> None:
    """Oráculo Fase 1: 429 no primário -> CLI Rich, verification_report.json e SQLite
    registram o modelo de fallback que efetivamente respondeu 200 por chamada."""
    repo_dir = tmp_path / "fallback-repo"
    _create_candidate_repo(repo_dir)

    metrics_file = tmp_path / "business_metrics.yaml"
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

    db_file = tmp_path / "data" / "jobs.db"
    evidence_file = tmp_path / "data" / "evidence_graph.json"
    output_dir = tmp_path / "output"

    repository = JobRepository(db_file)
    repository.upsert_new_job(
        slug="fallback-python-role",
        company="FallbackCorp",
        title="Senior Python Engineer",
        apply_url="https://fallbackcorp.test/jobs/1",
        raw_payload={"description": "Python, FastAPI, PostgreSQL, Docker, AWS."},
    )

    runner = CliRunner()
    env = {
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(shared_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    # Indexa primeiro para construir o grafo real de evidências do repositório temporário
    assert runner.invoke(create_app(), ["index"], env=env).exit_code == 0
    built_graph = EvidenceGraph.model_validate_json(evidence_file.read_text(encoding="utf-8"))
    valid_cv_json = _make_valid_cv_from_graph(built_graph).model_dump_json()
    valid_spec_json = JobSpec(
        hard_blockers=[],
        must_haves=["Python", "PostgreSQL", "Docker"],
        nice_to_haves=["AWS"],
        detected_language="pt",
    ).model_dump_json()

    wire_calls: list[tuple[str, int]] = []
    hydrogen_calls = 0

    def quota_fallback_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hydrogen_calls
        # Modelo primário gemini-helium falha com 429 (cota esgotada)
        if "/models/gemini-helium:generateContent" in request.url.path:
            wire_calls.append(("gemini-helium", 429))
            return httpx.Response(
                429,
                json={"error": {"code": 429, "message": "Quota exceeded, limit: 0"}},
            )
        # Fallback 1 (gemini-4-hydrogen): responde 200 em extract_job_spec, depois esgota 429 no CV
        if "/models/gemini-4-hydrogen:generateContent" in request.url.path:
            hydrogen_calls += 1
            if hydrogen_calls == 1:
                wire_calls.append(("gemini-4-hydrogen", 200))
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": valid_spec_json}]}}]},
                )
            wire_calls.append(("gemini-4-hydrogen", 429))
            return httpx.Response(
                429,
                json={"error": {"code": 429, "message": "PerDay quota exhausted"}},
            )
        # Fallback 2 (gemini-3.8-flash): responde 200 em synthesize_cv
        if "/models/gemini-3.8-flash:generateContent" in request.url.path:
            wire_calls.append(("gemini-3.8-flash", 200))
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": valid_cv_json}]}}]},
            )
        raise AssertionError(f"Rota inesperada chamada no MockTransport: {request.url.path}")

    def make_fallback_llm() -> StructuredHTTPLLMClient:
        return create_llm_client_from_env(
            environ={"GEMINI_API_KEY": "gem-oracle-key"},
            transport=httpx.MockTransport(quota_fallback_handler),
            sleep_fn=lambda _: None,
        )

    cli_app = create_app(llm_factory=make_fallback_llm)
    res_build = runner.invoke(
        cli_app,
        ["build", "--slug", "fallback-python-role"],
        env=env,
    )
    assert res_build.exit_code == 0, res_build.output

    # 0. Prova de fio: helium (429) -> hydrogen (200 spec / 429 cv) -> 3.8-flash (200 cv)
    assert wire_calls == [
        ("gemini-helium", 429),
        ("gemini-4-hydrogen", 200),
        ("gemini-4-hydrogen", 429),
        ("gemini-3.8-flash", 200),
    ]

    # 1. Prova na saída Rich do CLI
    flat_output = " ".join(res_build.output.split())
    assert "READY_TO_APPLY" in flat_output
    assert "extract_job_spec=gemini-helium->gemini-4-hydrogen (fallback)" in flat_output
    assert "synthesize_cv=gemini-helium->gemini-3.8-flash (fallback)" in flat_output

    # 2. Prova em verification_report.json
    report_file = output_dir / "fallback-python-role" / "verification_report.json"
    assert report_file.is_file()
    report_json = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_json["passed"] is True
    assert report_json["passed_gates"] == 5
    llm_usage = report_json["llm_usage"]
    assert llm_usage["provider"] == "gemini"
    assert llm_usage["extract_job_spec"] == {
        "stage": "extract_job_spec",
        "provider": "gemini",
        "requested_model": "gemini-helium",
        "actual_model": "gemini-4-hydrogen",
        "fallback_used": True,
        "tried_models": ["gemini-helium", "gemini-4-hydrogen"],
    }
    assert llm_usage["synthesize_cv"] == {
        "stage": "synthesize_cv",
        "provider": "gemini",
        "requested_model": "gemini-helium",
        "actual_model": "gemini-3.8-flash",
        "fallback_used": True,
        "tried_models": ["gemini-4-hydrogen", "gemini-3.8-flash"],
    }

    # 3. Prova nas colunas ortogonais do SQLite jobs.db
    persisted_job = repository.get_job("fallback-python-role")
    assert persisted_job is not None
    assert persisted_job.status == JobStatus.READY_TO_APPLY
    assert persisted_job.llm_provider == "gemini"
    assert persisted_job.extract_requested_model == "gemini-helium"
    assert persisted_job.extract_actual_model == "gemini-4-hydrogen"
    assert persisted_job.synth_requested_model == "gemini-helium"
    assert persisted_job.synth_actual_model == "gemini-3.8-flash"
