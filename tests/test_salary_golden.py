"""Golden Harness e provas de isolamento de faixa salarial mensal (`src/ff_jobs/salary.py`)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.llm import _build_cv_synthesis_prompts
from ff_jobs.salary import resolve_job_salary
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
    SalaryInfo,
)
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH
from ff_jobs.verify import ensure_baseline

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH
GOLDEN_MANIFEST_PATH = Path(__file__).parent / "fixtures" / "salary_golden" / "manifest.json"


def _create_candidate_repo(repo_dir: Path) -> None:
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
        env=env,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "feat: core"],
        check=True,
        env=env,
        capture_output=True,
    )


def _make_valid_cv_from_graph(graph: EvidenceGraph) -> CVData:
    def _ref(term: str) -> str:
        return graph.find_by_term(term)[0].id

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
            "PostgreSQL, empacotamento em containers Docker e pipelines de testes automatizados "
            "com pytest. Experiência consolidada em otimização de performance com redução de 40% "
            "na latência p99, arquitetura de sistemas distribuídos confiáveis e entregas "
            "contínuas orientadas a impacto de negócio."
        ),
        skills=[
            CVSkillCategory(
                category="Backend",
                items=[
                    CVSkillItem(name="Python", evidence_ref=_ref("Python")),
                    CVSkillItem(name="FastAPI", evidence_ref=_ref("FastAPI")),
                    CVSkillItem(name="PostgreSQL", evidence_ref=_ref("PostgreSQL")),
                    CVSkillItem(name="Docker", evidence_ref=_ref("Docker")),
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
                        evidence_ref="metric:latencia-p99",
                        supporting_evidence_refs=[
                            _ref("Python"),
                            _ref("FastAPI"),
                            _ref("PostgreSQL"),
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou containers Docker e cobertura automatizada com pytest "
                            "para acelerar entregas contínuas."
                        ),
                        evidence_ref=_ref("Docker"),
                        supporting_evidence_refs=[_ref("pytest")],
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
                url="https://github.com/mariaclarasilva/core",
                evidence_ref=_ref("FastAPI"),
            )
        ],
    )


class _SalaryTestLLM:
    def extract_job_spec(
        self,
        *,
        job_payload: Mapping[str, Any],
        evidence_graph: EvidenceGraph,
        candidate_context: Mapping[str, Any] | None = None,
    ) -> JobSpec:
        return JobSpec(
            hard_blockers=[],
            must_haves=["Python", "PostgreSQL", "Docker"],
            nice_to_haves=["FastAPI"],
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
        return _make_valid_cv_from_graph(evidence_graph)


@pytest.fixture(scope="module")
def salary_baseline_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    baseline_path = tmp_path_factory.mktemp("salary_baseline") / "baseline.json"
    ensure_baseline(template_path=TEMPLATE_PATH, baseline_path=baseline_path)
    return baseline_path


def _load_golden_cases() -> list[dict[str, Any]]:
    return json.loads(GOLDEN_MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "case",
    _load_golden_cases(),
    ids=lambda c: str(c["id"]),
)
def test_salary_golden_harness_multicurrency_and_periodicity(case: dict[str, Any]) -> None:
    """Oráculo Fase 2: valida normalização mensal, ISO-4217 e separação announced vs estimated."""
    info = resolve_job_salary(case["payload"])
    expected = case["expected"]

    assert info.source == expected["source"], f"{case['id']}: {info}"
    assert info.country == expected["country"], f"{case['id']}: {info}"
    assert info.currency == expected["currency"], f"{case['id']}: {info}"
    assert info.original_period == expected["original_period"], f"{case['id']}: {info}"
    assert info.monthly_min > 0
    assert info.monthly_min <= info.monthly_max
    assert len(info.rationale.strip()) >= 10

    if expected["source"] == "announced":
        assert info.monthly_min == pytest.approx(expected["monthly_min"], abs=0.05)
        assert info.monthly_max == pytest.approx(expected["monthly_max"], abs=0.05)
        assert info.confidence >= 0.85
    else:
        assert info.confidence < 0.80


def test_estimated_brl_pj_exceeds_clt_and_enforces_sanity_guards() -> None:
    clt_job = {
        "title": "Senior Software Engineer",
        "company": "Banco Local S.A.",
        "location": "São Paulo, SP",
        "apply_url": "https://bancolocal.gupy.io/jobs/1",
        "seniority": "senior",
        "hiring_models": ["clt"],
        "description": "Vaga sênior Python em São Paulo.",
    }
    pj_job = {**clt_job, "hiring_models": ["pj"]}

    clt_est = resolve_job_salary(clt_job, detected_language="pt")
    pj_est = resolve_job_salary(pj_job, detected_language="pt")

    assert clt_est.source == "estimated" and pj_est.source == "estimated"
    assert clt_est.currency == "BRL" and pj_est.currency == "BRL"
    assert pj_est.monthly_min > clt_est.monthly_min
    assert pj_est.monthly_max > clt_est.monthly_max

    # Guardas de sanidade no StrictSchema SalaryInfo
    with pytest.raises(ValidationError, match="monthly_min"):
        SalaryInfo(
            source="announced",
            country="US",
            currency="USD",
            monthly_min=9000.0,
            monthly_max=7000.0,
            confidence=0.9,
            rationale="Faixa invertida inválida",
        )

    with pytest.raises(ValidationError, match="ISO-4217"):
        SalaryInfo(
            source="announced",
            country="US",
            currency="REAIS",
            monthly_min=5000.0,
            monthly_max=6000.0,
            confidence=0.9,
            rationale="Moeda inválida",
        )

    with pytest.raises(ValidationError, match="Incoerência contratual"):
        SalaryInfo(
            source="estimated",
            country="BR",
            currency="USD",
            monthly_min=5000.0,
            monthly_max=7000.0,
            confidence=0.55,
            rationale="CLT doméstico não pode estimar em USD",
            hiring_model_context="clt",
        )

    with pytest.raises(ValidationError, match="confidence < 0.80"):
        SalaryInfo(
            source="estimated",
            country="US",
            currency="USD",
            monthly_min=5000.0,
            monthly_max=7000.0,
            confidence=0.92,
            rationale="Estimativa com confiança excessiva",
        )

    # Retrocompatibilidade com job_spec.json legado sem salary_info
    legacy_spec = JobSpec.model_validate_json(
        '{"hard_blockers":[],"must_haves":["Python"],"nice_to_haves":[],"detected_language":"en"}'
    )
    assert legacy_spec.salary_info is None


def test_salary_airgap_from_cv_data_pdf_and_visibility_in_build_queue_and_fila_md(
    tmp_path: Path,
    salary_baseline_file: Path,
) -> None:
    """Garante isolamento total fora do CVData/PDF e exibição em build, queue e fila.md."""
    repo_dir = tmp_path / "airgap-repo"
    _create_candidate_repo(repo_dir)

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

    db_file = tmp_path / "data" / "jobs.db"
    evidence_file = tmp_path / "data" / "evidence_graph.json"
    output_dir = tmp_path / "output"
    fila_md = output_dir / "fila.md"

    repository = JobRepository(db_file)
    repository.upsert_new_job(
        slug="announced-annual-usd",
        company="StripeLike",
        title="Senior Python Engineer",
        apply_url="https://stripelike.test/jobs/1",
        salary="US$ 96K – US$ 120K por ano",
        hiring_models=["pj"],
        raw_payload={
            "hires_in_brazil": "yes",
            "description": "Python, FastAPI, PostgreSQL, Docker, AWS.",
        },
    )
    repository.upsert_new_job(
        slug="estimated-brl-clt",
        company="BancoDigitalBR",
        title="Senior Backend Engineer",
        apply_url="https://bancodigital.gupy.io/jobs/2",
        salary=None,
        hiring_models=["clt"],
        raw_payload={
            "location": "São Paulo, SP",
            "seniority": "senior",
            "description": "Vaga Python, FastAPI, PostgreSQL e Docker no Brasil.",
        },
    )

    runner = CliRunner()
    env = {
        "FF_JOBS_DB_PATH": str(db_file),
        "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        "FF_JOBS_SOURCES_CONFIG": str(sources_file),
        "FF_JOBS_EVIDENCE_PATH": str(evidence_file),
        "FF_JOBS_BASELINE_PATH": str(salary_baseline_file),
        "FF_JOBS_OUTPUT_DIR": str(output_dir),
    }

    cli_app = create_app(llm_factory=lambda: _SalaryTestLLM())
    assert runner.invoke(cli_app, ["index"], env=env).exit_code == 0

    # 1. Verifica que _build_cv_synthesis_prompts remove salary e salary_info do payload LLM
    graph = EvidenceGraph.model_validate_json(evidence_file.read_text(encoding="utf-8"))
    spec_with_sal = JobSpec(
        must_haves=["Python"],
        detected_language="en",
        salary_info=SalaryInfo(
            source="announced",
            country="US",
            currency="USD",
            monthly_min=8000.0,
            monthly_max=10000.0,
            original_period="yearly",
            confidence=0.96,
            rationale="Anunciado 96k-120k/ano",
        ),
    )
    _, usr_prompt = _build_cv_synthesis_prompts(
        job_payload={"title": "Senior Eng", "salary": "US$ 96K – US$ 120K por ano"},
        job_spec=spec_with_sal,
        evidence_graph=graph,
        candidate_context={},
        gate_errors=(),
        previous_cv_data=None,
    )
    parsed_prompt = json.loads(usr_prompt)
    assert "salary" not in parsed_prompt["job"]
    assert "salary_info" not in parsed_prompt["job_spec"]

    # CVData StrictSchema rejeita qualquer campo salarial
    valid_cv_dict = _make_valid_cv_from_graph(graph).model_dump(mode="json")
    valid_cv_dict["salary_info"] = {"monthly_min": 8000}
    with pytest.raises(ValidationError):
        CVData.model_validate(valid_cv_dict)

    # 2. Executa build para ambas as vagas (1 anunciada anual USD + 1 estimada BRL CLT)
    res_build = runner.invoke(cli_app, ["build", "--limit", "5"], env=env)
    assert res_build.exit_code == 0, res_build.output
    flat_build = " ".join(res_build.output.split())
    assert "USD 8,000–10,000/mês (US, anunciado)" in flat_build
    assert "BRL 15,000–21,000/mês (BR, estimado)" in flat_build

    # 3. Confere persistência em job_spec.json e SQLite + ausência absoluta em CVData/.tex/PDF
    spec_disk = JobSpec.model_validate_json(
        (output_dir / "announced-annual-usd" / "job_spec.json").read_text(encoding="utf-8")
    )
    assert spec_disk.salary_info is not None
    assert spec_disk.salary_info.source == "announced"
    assert spec_disk.salary_info.currency == "USD"
    assert spec_disk.salary_info.monthly_min == pytest.approx(8000.0)
    assert spec_disk.salary_info.monthly_max == pytest.approx(10000.0)

    db_usd = repository.get_job("announced-annual-usd")
    assert db_usd is not None and db_usd.status == JobStatus.READY_TO_APPLY
    assert db_usd.salary_source == "announced"
    assert db_usd.salary_currency == "USD"
    assert db_usd.salary_country == "US"
    assert db_usd.salary_monthly_min == pytest.approx(8000.0)
    assert db_usd.salary_monthly_max == pytest.approx(10000.0)

    db_brl = repository.get_job("estimated-brl-clt")
    assert db_brl is not None and db_brl.status == JobStatus.READY_TO_APPLY
    assert db_brl.salary_source == "estimated"
    assert db_brl.salary_currency == "BRL"
    assert db_brl.salary_country == "BR"

    cv_json_raw = (output_dir / "announced-annual-usd" / "cv_data.json").read_text(encoding="utf-8")
    tex_raw = (
        output_dir / "announced-annual-usd" / "cv_announced-annual-usd.tex"
    ).read_text(encoding="utf-8")
    with pymupdf.open(output_dir / "announced-annual-usd" / "cv_announced-annual-usd.pdf") as doc:
        pdf_text = doc[0].get_text("text")

    for artifact_text in (cv_json_raw, tex_raw, pdf_text):
        assert "8,000" not in artifact_text
        assert "10,000" not in artifact_text
        assert "96K" not in artifact_text
        assert "salary_info" not in artifact_text

    # 4. Confere exibição em ff-jobs queue e output/fila.md
    res_queue = runner.invoke(cli_app, ["queue", "--export", str(fila_md)], env=env)
    assert res_queue.exit_code == 0, res_queue.output
    flat_queue = " ".join(res_queue.output.split())
    assert "USD 8,000–10,000/mês (US, anunciado)" in flat_queue
    assert "BRL 15,000–21,000/mês (BR, estimado)" in flat_queue

    md_content = fila_md.read_text(encoding="utf-8")
    assert "Faixa: `USD 8,000–10,000/mês (US, anunciado)`" in md_content
    assert "Faixa: `BRL 15,000–21,000/mês (BR, estimado)`" in md_content
