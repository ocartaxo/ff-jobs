"""Teste E2E de interação cruzada das Fases 1..3 sobre snapshot legado de jobs.db."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pymupdf
import pytest
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.llm import StructuredHTTPLLMClient, create_llm_client_from_env
from ff_jobs.render import MAX_DOC_PROSE_BOLD_CHAR_RATIO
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
    JobSpec,
    RejectedReport,
)
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH
from ff_jobs.verify import ensure_baseline

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH
REAL_JOBS_DB = REPO_ROOT / "data" / "jobs.db"

_LEGACY_JOBS_DDL = """
CREATE TABLE jobs (
    slug TEXT PRIMARY KEY CHECK (length(trim(slug)) > 0),
    company TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    rebase_url TEXT NOT NULL DEFAULT '',
    salary TEXT,
    hiring_models TEXT NOT NULL DEFAULT '[]',
    published_at TEXT,
    raw_payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'NEW'
        CHECK (status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')),
    match_score REAL,
    cv_tex_path TEXT,
    cv_pdf_path TEXT,
    cv_sha256 TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    dismissed INTEGER NOT NULL DEFAULT 0 CHECK (dismissed IN (0, 1)),
    created_at TEXT NOT NULL,
    cv_generated_at TEXT,
    applied_at TEXT,
    updated_at TEXT NOT NULL,
    stage TEXT
        CHECK (stage IS NULL OR stage IN (
            'APPLIED_CONFIRMED', 'ASSESSMENT', 'INTERVIEW', 'OFFER', 'REJECTED', 'WITHDRAWN'
        )),
    stage_updated_at TEXT
)
"""

_EXPECTED_NEW_COLUMNS = (
    "llm_provider",
    "extract_requested_model",
    "extract_actual_model",
    "synth_requested_model",
    "synth_actual_model",
    "salary_source",
    "salary_country",
    "salary_currency",
    "salary_monthly_min",
    "salary_monthly_max",
    "salary_confidence",
    "salary_rationale",
)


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


def _prepare_legacy_snapshot(target_db: Path) -> dict[str, int]:
    """Copia `data/jobs.db` real se pré-migração, senão cria snapshot legado sintético."""
    target_db.parent.mkdir(parents=True, exist_ok=True)
    copied_real = False
    if REAL_JOBS_DB.is_file():
        ro_conn = sqlite3.connect(f"file:{REAL_JOBS_DB.as_posix()}?mode=ro", uri=True)
        try:
            real_cols = {
                row[1] for row in ro_conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
        finally:
            ro_conn.close()
        if "llm_provider" not in real_cols and "salary_source" not in real_cols:
            shutil.copy2(REAL_JOBS_DB, target_db)
            copied_real = True

    if not copied_real:
        conn = sqlite3.connect(target_db)
        try:
            conn.execute(_LEGACY_JOBS_DDL)
            now = "2026-12-20T10:00:00+00:00"
            conn.execute(
                """
                INSERT INTO jobs (slug, company, title, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("legacy-new-1", "OldCo", "Senior Backend Engineer", "NEW", now, now),
            )
            conn.execute(
                """
                INSERT INTO jobs (slug, company, title, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("legacy-applied-1", "AppliedCo", "Staff Python Engineer", "APPLIED", now, now),
            )
            conn.commit()
        finally:
            conn.close()

    conn = sqlite3.connect(target_db)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        assert "llm_provider" not in cols
        assert "salary_source" not in cols
        counts = dict(
            conn.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall()
        )
        counts["total"] = int(conn.execute("SELECT count(*) FROM jobs").fetchone()[0])
        return counts
    finally:
        conn.close()


def _make_cv_for_highlights(graph: EvidenceGraph) -> CVData:
    def _ref(term: str) -> str:
        matches = graph.find_by_term(term)
        assert matches, f"Termo {term!r} não encontrado no grafo de teste"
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
            "financeiras resilientes em Python, FastAPI e PostgreSQL, com experiência prática em "
            "containers Docker na AWS e pipelines de testes automatizados com pytest. Histórico "
            "comprovado de otimização de performance com redução de 40% na latência p99 em "
            "produção, arquitetura de sistemas distribuídos confiáveis e entregas contínuas "
            "orientadas a observabilidade, estabilidade e impacto de negócio."
        ),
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
            ),
            CVSkillCategory(
                category="Idiomas",
                items=[CVSkillItem(name="Inglês Avançado (C1)", evidence_ref="metric:idioma-en")],
            ),
        ],
        experiences=[
            CVExperience(
                role="Senior Software Engineer",
                company="Payments Corp",
                location="Remoto",
                period="Jan 2022 -- Atual",
                bullets=[
                    CVBullet(
                        text=(
                            "Arquitetou APIs financeiras críticas com Python, FastAPI e PostgreSQL "
                            "obtendo redução de 40% na latência p99 em picos de tráfego."
                        ),
                        evidence_ref="metric:latencia-p99",
                        supporting_evidence_refs=[
                            _ref("Python"),
                            _ref("FastAPI"),
                            _ref("PostgreSQL"),
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou empacotamento em Docker e provisionamento declarativo na "
                            "AWS com suíte automatizada em pytest para implantações previsíveis."
                        ),
                        evidence_ref=_ref("Docker"),
                        supporting_evidence_refs=[_ref("AWS"), _ref("pytest")],
                    ),
                ],
            )
        ],
        projects=[
            CVProject(
                name="payments-core",
                url="https://github.com/mariaclarasilva/payments-core",
                summary=(
                    "Serviço financeiro em Python com FastAPI e PostgreSQL focado em "
                    "idempotência, testes pytest e deploy Docker."
                ),
                evidence_ref=_ref("FastAPI"),
                supporting_evidence_refs=[
                    _ref("Python"),
                    _ref("PostgreSQL"),
                    _ref("Docker"),
                    _ref("pytest"),
                ],
            )
        ],
        education=[
            CVEducation(
                degree="Bacharelado em Ciência da Computação",
                institution="Universidade Federal",
                period="2016 -- 2020",
            )
        ],
    )


def _measure_prose_bold_ratio(pdf_path: Path) -> tuple[float, set[str]]:
    doc = pymupdf.open(pdf_path)
    try:
        assert len(doc) == 1
        page = doc[0]
        assert 594.0 <= page.rect.width <= 596.5
        assert 840.5 <= page.rect.height <= 843.0

        total_chars = 0
        bold_chars = 0
        bold_tokens: set[str] = set()
        page_dict = page.get_text("dict")
        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            lines = block.get("lines", [])
            block_text = " ".join(
                span.get("text", "") for line in lines for span in line.get("spans", [])
            ).strip()
            # Ignora cabeçalho/títulos curtos de seção e metadados de cargo
            if len(block_text) < 45:
                continue
            for line in lines:
                for span in line.get("spans", []):
                    text = span.get("text", "")
                    stripped = text.strip()
                    if not stripped:
                        continue
                    font_name = span.get("font", "")
                    is_bold = "Bold" in font_name
                    total_chars += len(stripped)
                    if is_bold:
                        bold_chars += len(stripped)
                        bold_tokens.add(stripped)
        ratio = (bold_chars / total_chars) if total_chars else 0.0
        return ratio, bold_tokens
    finally:
        doc.close()


@pytest.fixture(scope="module")
def e2e_baseline_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    baseline_path = tmp_path_factory.mktemp("integration_e2e_baseline") / "baseline.json"
    ensure_baseline(template_path=TEMPLATE_PATH, baseline_path=baseline_path)
    return baseline_path


def test_cross_feature_e2e_on_migrated_legacy_jobs_db(
    tmp_path: Path,
    e2e_baseline_file: Path,
) -> None:
    """Valida model tracking + estimativa salarial/airgap + destaques PDF sobre DB legado."""
    snapshot_db = tmp_path / "data" / "legacy_snapshot.db"
    pre_counts = _prepare_legacy_snapshot(snapshot_db)

    # Abre repositório disparando migração idempotente das colunas llm_* e salary_*
    repository = JobRepository(snapshot_db)

    with sqlite3.connect(snapshot_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        post_cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col in _EXPECTED_NEW_COLUMNS:
            assert col in post_cols, f"Coluna ortogonal ausente após migração: {col}"
        post_counts = dict(
            conn.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall()
        )
        post_total = int(conn.execute("SELECT count(*) FROM jobs").fetchone()[0])
        assert post_total == pre_counts["total"]
        for status_key in ("NEW", "APPLIED"):
            assert post_counts.get(status_key, 0) == pre_counts.get(status_key, 0)
        # CHECK de jobs.status permanece restrito a ('NEW', 'READY_TO_APPLY', 'APPLIED')
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO jobs (slug, status, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("invalid-status", "INVALID", "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"),
            )

    # Insere duas vagas novas no snapshot migrado: 1 anunciada USD anual + 1 estimada BRL CLT
    repository.upsert_new_job(
        slug="e2e-usd-annual-role",
        company="StripeLikeE2E",
        title="Senior Python Engineer",
        apply_url="https://stripelike-e2e.test/jobs/1",
        salary="US$ 96K – US$ 120K por ano",
        hiring_models=["pj"],
        raw_payload={
            "hires_in_brazil": "yes",
            "description": "Python, FastAPI, PostgreSQL, Docker, AWS and pytest.",
        },
    )
    repository.upsert_new_job(
        slug="e2e-brl-estimated-role",
        company="BancoDigitalE2E",
        title="Senior Backend Engineer",
        apply_url="https://bancodigital-e2e.gupy.io/jobs/2",
        salary=None,
        hiring_models=["clt"],
        raw_payload={
            "location": "São Paulo, SP",
            "seniority": "senior",
            "description": "Vaga Python, FastAPI, PostgreSQL, Docker, AWS e pytest no Brasil.",
        },
    )

    repo_dir = tmp_path / "candidate-repo"
    _create_candidate_repo(repo_dir)
    metrics_file = tmp_path / "business_metrics.yaml"
    metrics_file.write_text(
        "metrics:\n"
        '  - id: "metric:latencia-p99"\n'
        '    term: "Redução de 40% na latência p99"\n'
        '  - id: "metric:idioma-en"\n'
        '    term: "Inglês Avançado (C1)"\n',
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

    evidence_file = tmp_path / "data" / "evidence_graph.json"
    output_dir = tmp_path / "output"
    fila_md = output_dir / "fila.md"
    env = {
        "COLUMNS": "240",
        "FF_JOBS_DB_PATH": str(snapshot_db),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(e2e_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    runner = CliRunner()
    assert runner.invoke(create_app(), ["index"], env=env).exit_code == 0
    graph = EvidenceGraph.model_validate_json(evidence_file.read_text(encoding="utf-8"))
    valid_spec_json = JobSpec(
        hard_blockers=[],
        must_haves=["Python", "FastAPI", "PostgreSQL", "Docker"],
        nice_to_haves=["AWS", "pytest"],
        detected_language="pt",
    ).model_dump_json()
    valid_cv_json = _make_cv_for_highlights(graph).model_dump_json()

    hydrogen_calls = 0

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hydrogen_calls
        if "/models/gemini-helium:generateContent" in request.url.path:
            return httpx.Response(
                429,
                json={"error": {"code": 429, "message": "Quota exceeded, limit: 0"}},
            )
        if "/models/gemini-4-hydrogen:generateContent" in request.url.path:
            hydrogen_calls += 1
            if hydrogen_calls == 1:
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": valid_spec_json}]}}]},
                )
            return httpx.Response(
                429,
                json={"error": {"code": 429, "message": "PerDay quota exhausted"}},
            )
        if "/models/gemini-3.8-flash:generateContent" in request.url.path:
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": valid_cv_json}]}}]},
            )
        raise AssertionError(f"Rota inesperada no MockTransport: {request.url.path}")

    def make_llm() -> StructuredHTTPLLMClient:
        return create_llm_client_from_env(
            environ={"GEMINI_API_KEY": "e2e-gem-key"},
            transport=httpx.MockTransport(fallback_handler),
            sleep_fn=lambda _: None,
        )

    cli_app = create_app(llm_factory=make_llm)

    res_usd = runner.invoke(cli_app, ["build", "--slug", "e2e-usd-annual-role"], env=env)
    assert res_usd.exit_code == 0, res_usd.output

    # Build da segunda vaga (estimativa salarial BRL CLT)
    def make_estimated_llm() -> StructuredHTTPLLMClient:
        def ok_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            is_spec = "must_haves" in json.dumps(body.get("generationConfig", {}))
            payload = valid_spec_json if is_spec else valid_cv_json
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": payload}]}}]},
            )

        return create_llm_client_from_env(
            environ={"GEMINI_API_KEY": "e2e-gem-key"},
            transport=httpx.MockTransport(ok_handler),
            sleep_fn=lambda _: None,
        )

    res_brl = runner.invoke(
        create_app(llm_factory=make_estimated_llm),
        ["build", "--slug", "e2e-brl-estimated-role"],
        env=env,
    )
    assert res_brl.exit_code == 0, res_brl.output

    res_queue = runner.invoke(cli_app, ["queue", "--export", str(fila_md)], env=env)
    assert res_queue.exit_code == 0, res_queue.output
    fila_text = fila_md.read_text(encoding="utf-8")

    # ── Fase 1: Model Tracking ────────────────────────────────────────────────
    flat_build = " ".join(res_usd.output.split())
    assert "READY_TO_APPLY" in flat_build
    assert "gemini-helium->gemini-4-hydrogen" in flat_build
    assert "gemini-helium->gemini-3.8-flash" in flat_build

    job_dir = output_dir / "e2e-usd-annual-role"
    report = json.loads((job_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert report["passed"] is True
    assert report["passed_gates"] == 5
    llm_usage = report["llm_usage"]
    assert llm_usage["provider"] == "gemini"
    assert llm_usage["extract_job_spec"]["requested_model"] == "gemini-helium"
    assert llm_usage["extract_job_spec"]["actual_model"] == "gemini-4-hydrogen"
    assert llm_usage["extract_job_spec"]["fallback_used"] is True
    assert llm_usage["synthesize_cv"]["requested_model"] == "gemini-helium"
    assert llm_usage["synthesize_cv"]["actual_model"] == "gemini-3.8-flash"
    assert llm_usage["synthesize_cv"]["fallback_used"] is True

    usd_job = repository.get_job("e2e-usd-annual-role")
    assert usd_job is not None
    assert usd_job.status == JobStatus.READY_TO_APPLY
    assert usd_job.llm_provider == "gemini"
    assert usd_job.extract_requested_model == "gemini-helium"
    assert usd_job.extract_actual_model == "gemini-4-hydrogen"
    assert usd_job.synth_requested_model == "gemini-helium"
    assert usd_job.synth_actual_model == "gemini-3.8-flash"

    # ── Fase 2: Faixa Salarial & Airgap ───────────────────────────────────────
    spec_usd = json.loads((job_dir / "job_spec.json").read_text(encoding="utf-8"))
    assert spec_usd["salary_info"]["source"] == "announced"
    assert spec_usd["salary_info"]["currency"] == "USD"
    assert spec_usd["salary_info"]["monthly_min"] == 8000.0
    assert spec_usd["salary_info"]["monthly_max"] == 10000.0
    assert usd_job.salary_source == "announced"
    assert usd_job.salary_currency == "USD"
    assert usd_job.salary_monthly_min == 8000.0
    assert usd_job.salary_monthly_max == 10000.0
    assert usd_job.salary_confidence is not None
    assert usd_job.salary_rationale

    brl_job = repository.get_job("e2e-brl-estimated-role")
    assert brl_job is not None
    assert brl_job.salary_source == "estimated"
    assert brl_job.salary_currency == "BRL"
    assert brl_job.salary_monthly_min is not None
    assert brl_job.salary_monthly_max is not None
    assert brl_job.salary_monthly_min <= brl_job.salary_monthly_max

    assert "8,000" in flat_build or "8.000" in flat_build or "8000" in flat_build
    assert "USD" in res_queue.output
    assert "USD" in fila_text
    assert "BRL" in res_queue.output
    assert "BRL" in fila_text

    # Airgap estrito: nenhum valor salarial em cv_data.json, .tex ou texto do PDF
    cv_json_text = (job_dir / "cv_data.json").read_text(encoding="utf-8")
    tex_text = (job_dir / "cv_e2e-usd-annual-role.tex").read_text(encoding="utf-8")
    pdf_path = job_dir / "cv_e2e-usd-annual-role.pdf"
    with pymupdf.open(pdf_path) as doc:
        pdf_text = "\n".join(page.get_text() for page in doc)
    for forbidden in ("96K", "120K", "8,000", "10,000", "8.000", "10.000", "US$", "USD"):
        assert forbidden not in cv_json_text
        assert forbidden not in tex_text
        assert forbidden not in pdf_text

    # ── Fase 3: Destaques Ancorados & Orçamento Bold no PDF ───────────────────
    bold_matches = re.findall(r"\\textbf\{([^}]*)\}", tex_text)
    assert any("Python" in m for m in bold_matches)
    assert any("40" in m and "\\%" in m for m in bold_matches)
    assert not any("Kubernetes" in m for m in bold_matches)

    prose_bold_ratio, bold_tokens = _measure_prose_bold_ratio(pdf_path)
    assert prose_bold_ratio <= MAX_DOC_PROSE_BOLD_CHAR_RATIO + 0.05
    assert any("Python" in tok or "40%" in tok for tok in bold_tokens)

    # Integridade final do banco migrado
    with sqlite3.connect(snapshot_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_e2e_calibration_cycle_on_migrated_legacy_jobs_db(
    tmp_path: Path,
    e2e_baseline_file: Path,
) -> None:
    """E2E: index -> build (cutoff) -> rejected -> index(Go) -> reevaluate -> build (5/5)."""
    snapshot_db = tmp_path / "data" / "calibration_snapshot.db"
    _prepare_legacy_snapshot(snapshot_db)
    repository = JobRepository(snapshot_db)

    with sqlite3.connect(snapshot_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        assert {
            "dismiss_source",
            "dismiss_reason_code",
            "cutoff_details_json",
            "job_spec_json",
        } <= cols
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO jobs (slug, status, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("invalid-cal-status", "INVALID", "2026-12-26T00:00:00Z", "2026-12-26T00:00:00Z"),
            )

    repository.upsert_new_job(
        slug="calibration-near-miss-role",
        company="CalibCo",
        title="Senior Backend Engineer",
        apply_url="https://calibco.test/jobs/1",
        salary="US$ 108K - US$ 120K/year",
        hiring_models=["pj"],
        raw_payload={
            "hires_in_brazil": "yes",
            "description": "Python, FastAPI, Go, Redis, PostgreSQL and Docker.",
        },
    )
    repository.upsert_new_job(
        slug="calibration-manual-keep",
        company="IgnoreCo",
        title="Senior Python Engineer",
        apply_url="https://ignoreco.test/jobs/2",
        hiring_models=["pj"],
    )

    repo_dir = tmp_path / "candidate-repo"
    _create_candidate_repo(repo_dir)
    metrics_file = tmp_path / "business_metrics.yaml"
    metrics_file.write_text(
        "metrics:\n"
        '  - id: "metric:latencia-p99"\n'
        '    term: "Redução de 40% na latência p99"\n'
        '  - id: "metric:idioma-en"\n'
        '    term: "Inglês Avançado (C1)"\n',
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
    evidence_file = tmp_path / "data" / "evidence_graph.json"
    output_dir = tmp_path / "output"
    env = {
        "COLUMNS": "240",
        "FF_JOBS_DB_PATH": str(snapshot_db),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(e2e_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    runner = CliRunner()

    # Proteção humana: descarte manual antes do ciclo
    res_dismiss = runner.invoke(
        create_app(),
        ["dismiss", "calibration-manual-keep", "--reason", "Fora de interesse"],
        env=env,
    )
    assert res_dismiss.exit_code == 0, res_dismiss.output

    # Passo A: index inicial (sem Go e sem Redis)
    assert runner.invoke(create_app(), ["index"], env=env).exit_code == 0

    spec_json = JobSpec(
        hard_blockers=[],
        must_haves=["Python", "FastAPI", "Go", "Redis"],
        nice_to_haves=["PostgreSQL", "Docker"],
        detected_language="pt",
    ).model_dump_json()

    synth_calls = 0

    def initial_build_handler(request: httpx.Request) -> httpx.Response:
        nonlocal synth_calls
        body = json.loads(request.content.decode("utf-8"))
        if "must_haves" in json.dumps(body.get("generationConfig", {})):
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": spec_json}]}}]},
            )
        synth_calls += 1
        raise AssertionError("synthesize_cv não deve ser chamado quando reprova no cutoff!")

    def make_initial_llm() -> StructuredHTTPLLMClient:
        return create_llm_client_from_env(
            environ={"GEMINI_API_KEY": "cal-key"},
            transport=httpx.MockTransport(initial_build_handler),
            sleep_fn=lambda _: None,
        )

    # Passo B: build reprova no cutoff (0.50 < 0.60) e grava auditoria estruturada
    res_cut = runner.invoke(
        create_app(llm_factory=make_initial_llm),
        ["build", "--slug", "calibration-near-miss-role"],
        env=env,
    )
    assert res_cut.exit_code == 0, res_cut.output
    assert synth_calls == 0

    cut_job = repository.get_job("calibration-near-miss-role")
    assert cut_job is not None
    assert cut_job.dismissed is True
    assert cut_job.dismiss_source == "cutoff"
    assert cut_job.dismiss_reason_code == "low_coverage"
    assert cut_job.parse_job_spec() is not None
    cut_details = cut_job.parse_cutoff_details()
    assert cut_details is not None
    assert cut_details.approved is False
    assert cut_details.must_have_coverage == pytest.approx(0.50)
    assert cut_job.salary_currency == "USD"
    assert cut_job.salary_monthly_min == pytest.approx(9000.0)
    assert cut_job.salary_monthly_max == pytest.approx(10000.0)

    # Passo C: rejected identifica near-miss, faltantes (Go, Redis) e manual
    res_rej = runner.invoke(
        create_app(),
        ["rejected", "--json", "--near-miss-delta", "0.15", "--limit", "100"],
        env=env,
    )
    assert res_rej.exit_code == 0, res_rej.output
    rej_report = RejectedReport.model_validate_json(res_rej.output)
    assert rej_report.manual_count >= 1
    nm_by_slug = {nm.slug: nm for nm in rej_report.near_misses}
    assert "calibration-near-miss-role" in nm_by_slug
    nm = nm_by_slug["calibration-near-miss-role"]
    assert nm.coverage == pytest.approx(0.50)
    assert nm.gap_to_cutoff == pytest.approx(0.10)
    assert nm.missing_must_haves == ["Go", "Redis"]
    assert nm.salary_display is not None and "9,000" in nm.salary_display
    missing_terms = {stat.canonical_term for stat in rej_report.missing_must_haves}
    assert {"go", "redis"} <= missing_terms

    # Passo D: adiciona código autoral Go no repositório + atualiza métricas + reindexa
    (repo_dir / "go.mod").write_text("module example.com/payments\n\ngo 1.22\n", encoding="utf-8")
    (repo_dir / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    _git(repo_dir, "add", ".", author_name="Maria Silva", author_email="maria@exemplo.com")
    _git(
        repo_dir,
        "commit",
        "-m",
        "feat: add Go worker",
        author_name="Maria Silva",
        author_email="maria@exemplo.com",
    )
    metrics_file.write_text(
        "metrics:\n"
        '  - id: "metric:latencia-p99"\n'
        '    term: "Redução de 40% na latência p99"\n'
        '  - id: "metric:idioma-en"\n'
        '    term: "Inglês Avançado (C1)"\n',
        encoding="utf-8",
    )
    assert runner.invoke(create_app(), ["index"], env=env).exit_code == 0
    updated_graph = EvidenceGraph.model_validate_json(evidence_file.read_text(encoding="utf-8"))
    assert updated_graph.has_term("Go", only_code_authored=True)

    def _fail_llm() -> StructuredHTTPLLMClient:
        raise AssertionError("LLM não pode ser chamado em reevaluate!")

    def _fail_rebase() -> object:
        raise AssertionError("Rebase não pode ser chamado em reevaluate!")

    offline_app = create_app(rebase_factory=_fail_rebase, llm_factory=_fail_llm)

    # Passo E: reevaluate --dry-run (0 HTTP / 0 tokens, sem mutação)
    res_dry = runner.invoke(offline_app, ["reevaluate", "--dry-run"], env=env)
    assert res_dry.exit_code == 0, res_dry.output
    assert "REPROVADA -> APROVADA" in res_dry.output
    assert "0.50 -> 0.75" in res_dry.output
    assert "Go" in res_dry.output
    still_dismissed = repository.get_job("calibration-near-miss-role")
    assert still_dismissed is not None and still_dismissed.dismissed is True

    # Passo F: reevaluate --apply reativa SOMENTE calibration-near-miss-role
    res_apply = runner.invoke(offline_app, ["reevaluate", "--apply"], env=env)
    assert res_apply.exit_code == 0, res_apply.output
    reactivated = repository.get_job("calibration-near-miss-role")
    assert reactivated is not None
    assert reactivated.status == JobStatus.NEW
    assert reactivated.dismissed is False
    assert reactivated.dismiss_source is None
    new_details = reactivated.parse_cutoff_details()
    assert new_details is not None
    assert new_details.approved is True
    assert new_details.must_have_coverage == pytest.approx(0.75)

    manual_kept = repository.get_job("calibration-manual-keep")
    assert manual_kept is not None
    assert manual_kept.dismissed is True
    assert manual_kept.dismiss_source == "manual"

    # Passo G: build agora passa (0.75 >= 0.60) e atinge 5/5 Gates PASS com LuaLaTeX real
    cv_obj = _make_cv_for_highlights(updated_graph)
    go_ev = updated_graph.find_by_term("Go", only_code_authored=True)[0].id
    updated_skills = list(cv_obj.skills)
    updated_skills[0] = updated_skills[0].model_copy(
        update={
            "items": [
                *updated_skills[0].items,
                CVSkillItem(name="Go", evidence_ref=go_ev),
            ]
        }
    )
    cv_json = cv_obj.model_copy(update={"skills": updated_skills}).model_dump_json()

    def final_build_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        is_spec = "must_haves" in json.dumps(body.get("generationConfig", {}))
        payload = spec_json if is_spec else cv_json
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": payload}]}}]},
        )

    def make_final_llm() -> StructuredHTTPLLMClient:
        return create_llm_client_from_env(
            environ={"GEMINI_API_KEY": "cal-key"},
            transport=httpx.MockTransport(final_build_handler),
            sleep_fn=lambda _: None,
        )

    res_final = runner.invoke(
        create_app(llm_factory=make_final_llm),
        ["build", "--slug", "calibration-near-miss-role"],
        env=env,
    )
    assert res_final.exit_code == 0, res_final.output

    ready = repository.get_job("calibration-near-miss-role")
    assert ready is not None
    assert ready.status == JobStatus.READY_TO_APPLY, (
        f"last_error={ready.last_error}\n{res_final.output}"
    )
    assert ready.cv_pdf_path is not None and Path(ready.cv_pdf_path).is_file()
    report_path = output_dir / "calibration-near-miss-role" / "verification_report.json"
    ver_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert ver_report["passed"] is True
    assert ver_report["passed_gates"] == 5

    # Passo H: integridade final e leitura tolerante a rollback (SELECT de colunas legadas)
    with sqlite3.connect(snapshot_db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        row = conn.execute(
            """
            SELECT slug, status, dismissed, match_score, cv_pdf_path, cv_sha256
            FROM jobs WHERE slug = ?
            """,
            ("calibration-near-miss-role",),
        ).fetchone()
        assert row is not None
        assert row[0] == "calibration-near-miss-role"
        assert row[1] == "READY_TO_APPLY"
        assert row[2] == 0
        assert row[5] is not None and len(row[5]) == 64
