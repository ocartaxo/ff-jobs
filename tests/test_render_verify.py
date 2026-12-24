"""Testes do renderizador determinístico e verificador fail-closed de 5 gates (Etapa 5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ff_jobs.render import escape_latex, render_cv_tex, write_cv_tex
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
)
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH, extract_preamble_and_body
from ff_jobs.verify import ensure_baseline, verify_cv

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / DEFAULT_TEMPLATE_RELPATH


@pytest.fixture()
def sample_evidence_graph() -> EvidenceGraph:
    return EvidenceGraph(
        repos_head_sha={"/repos/ff-jobs": "deadbeef1234567890"},
        repos_urls={"ff-jobs": "https://github.com/mariaclarasilva/fastledger"},
        metrics_sha256="11" * 32,
        git_author="maria@exemplo.com",
        items=[
            EvidenceItem(
                id="code:ff-jobs:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:deadbeef|file:src/app.py",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:ff-jobs:fastapi",
                term="FastAPI",
                source_type="code_authored",
                pointer="commit:deadbeef|import:src/app.py:1|manifest:pyproject.toml",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:ff-jobs:postgresql",
                term="PostgreSQL",
                source_type="code_authored",
                pointer="commit:deadbeef|import:src/db.py:2|manifest:pyproject.toml",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:ff-jobs:docker",
                term="Docker",
                source_type="code_authored",
                pointer="commit:deadbeef|dockerfile:Dockerfile:1",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:ff-jobs:aws",
                term="AWS",
                source_type="code_authored",
                pointer="commit:deadbeef|tf:infra/main.tf:1",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:ff-jobs:pytest",
                term="pytest",
                source_type="code_authored",
                pointer="commit:deadbeef|import:tests/test_api.py:1|manifest:pyproject.toml",
                repo="ff-jobs",
                verified_import=True,
            ),
            EvidenceItem(
                id="metric:latencia-p99",
                term="Redução de 38% na latência p99 e economia de R$ 150k/ano",
                source_type="declared_metric",
                pointer="business_metrics.yaml:metrics[0]",
                repo=None,
                verified_import=False,
            ),
            EvidenceItem(
                id="metric:idioma-en",
                term="Inglês Avançado (C1)",
                source_type="declared_metric",
                pointer="business_metrics.yaml:metrics[1]",
                repo=None,
                verified_import=False,
            ),
        ],
    )


@pytest.fixture()
def valid_cv_data() -> CVData:
    return CVData(
        language="pt",
        header=CVHeader(
            full_name="Maria Clara Silva",
            contacts=[
                CVContactItem(label="+55 11 98888-7777"),
                CVContactItem(
                    label="maria.silva@exemplo.com",
                    url="mailto:maria.silva@exemplo.com",
                ),
                CVContactItem(label="LinkedIn", url="https://linkedin.com/in/mariaclarasilva"),
                CVContactItem(label="GitHub", url="https://github.com/mariaclarasilva"),
            ],
        ),
        summary=(
            "Engenheira de Software Sênior com 8+ anos de experiência projetando, escalando e "
            "operando serviços backend resilientes em Python e FastAPI na AWS, com modelagem "
            "relacional em PostgreSQL, empacotamento em containers Docker e suítes de testes "
            "automatizados com pytest. Histórico comprovado em arquitetura de APIs financeiras "
            "críticas, otimização de latência p99 em 38%, redução de custos operacionais em "
            "R$ 150k/ano e entregas orientadas a qualidade e resultados."
        ),
        summary_highlights=["Python", "FastAPI", "AWS", "PostgreSQL", "Docker", "pytest"],
        skills=[
            CVSkillCategory(
                category="Backend",
                items=[
                    CVSkillItem(name="Python", evidence_ref="code:ff-jobs:python"),
                    CVSkillItem(name="FastAPI", evidence_ref="code:ff-jobs:fastapi"),
                    CVSkillItem(name="pytest", evidence_ref="code:ff-jobs:pytest"),
                ],
            ),
            CVSkillCategory(
                category="Dados & Cloud",
                items=[
                    CVSkillItem(name="PostgreSQL", evidence_ref="code:ff-jobs:postgresql"),
                    CVSkillItem(name="Docker", evidence_ref="code:ff-jobs:docker"),
                    CVSkillItem(name="AWS", evidence_ref="code:ff-jobs:aws"),
                    CVSkillItem(name="Inglês Avançado (C1)", evidence_ref="metric:idioma-en"),
                ],
            ),
        ],
        experiences=[
            CVExperience(
                role="Senior Backend Engineer",
                company="PagamentosBR",
                location="Remoto (Brasil)",
                period="Jan 2022 -- Atual",
                bullets=[
                    CVBullet(
                        text=(
                            "Reestruturou APIs críticas de liquidação em Python e FastAPI com "
                            "PostgreSQL, alcançando redução de 38% na latência p99 e economia de "
                            "R$ 150k/ano."
                        ),
                        evidence_ref="metric:latencia-p99",
                        highlights=["Python", "FastAPI", "PostgreSQL", "38%", "R$ 150k/ano"],
                        supporting_evidence_refs=[
                            "code:ff-jobs:python",
                            "code:ff-jobs:fastapi",
                            "code:ff-jobs:postgresql",
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou empacotamento em Docker na AWS e testes de contrato "
                            "com pytest em todos os microsserviços do time."
                        ),
                        evidence_ref="code:ff-jobs:docker",
                        highlights=["Docker", "AWS", "pytest"],
                        supporting_evidence_refs=["code:ff-jobs:aws", "code:ff-jobs:pytest"],
                    ),
                ],
            )
        ],
        education=[
            CVEducation(
                degree="Bacharelado em Ciência da Computação",
                institution="Universidade de São Paulo (USP)",
                period="2014 -- 2018",
                details="Sistemas Distribuídos, Bancos de Dados, Algoritmos e Redes.",
            )
        ],
        projects=[
            CVProject(
                name="FastLedger",
                summary=(
                    "Motor de conciliação financeira assíncrono em Python e FastAPI "
                    "com persistência transacional em PostgreSQL."
                ),
                url="https://github.com/mariaclarasilva/fastledger",
                link_label="GitHub",
                evidence_ref="code:ff-jobs:fastapi",
                highlights=["Python", "FastAPI", "PostgreSQL"],
                supporting_evidence_refs=[
                    "code:ff-jobs:python",
                    "code:ff-jobs:postgresql",
                ],
            )
        ],
    )


@pytest.fixture(scope="module")
def shared_baseline_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    baseline_file = tmp_path_factory.mktemp("baseline_cache") / "baseline.json"
    spec = ensure_baseline(template_path=TEMPLATE_PATH, baseline_path=baseline_file)
    assert spec.latex_engine == "-lualatex"
    assert len(spec.fonts) == 3
    return baseline_file


def test_escape_latex_all_special_chars_and_render_determinism(valid_cv_data: CVData) -> None:
    raw = "Aumento de 35% & R$ 100k #1 em foo_bar {x} ~ ^ \\"
    escaped = escape_latex(raw)
    assert escaped == (
        r"Aumento de 35\% \& R\$ 100k \#1 em foo\_bar \{x\} "
        r"\textasciitilde{} \textasciicircum{} \textbackslash{}"
    )

    first_tex = render_cv_tex(valid_cv_data, template_path=TEMPLATE_PATH)
    second_tex = render_cv_tex(valid_cv_data, template_path=TEMPLATE_PATH)
    assert first_tex.encode("utf-8") == second_tex.encode("utf-8")
    assert (
        r"\cvlink{https://github.com/mariaclarasilva/fastledger}"
        r"{{\color[HTML]{3B82F6}(GitHub)}}"
    ) in first_tex

    tpl_preamble, _ = extract_preamble_and_body(TEMPLATE_PATH.read_text(encoding="utf-8"))
    cv_preamble, _ = extract_preamble_and_body(first_tex)
    assert cv_preamble == tpl_preamble


def test_verify_cv_passes_all_5_gates_and_keeps_templates_untouched(
    tmp_path: Path,
    valid_cv_data: CVData,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    templates_dir = TEMPLATE_PATH.parent
    before_files = sorted(p.name for p in templates_dir.iterdir())
    before_sha = hashlib.sha256(TEMPLATE_PATH.read_bytes()).hexdigest()

    tex_path = write_cv_tex(
        valid_cv_data,
        tmp_path / "cv_valid.tex",
        template_path=TEMPLATE_PATH,
    )
    pdf_path = tmp_path / "cv_valid.pdf"
    report_path = tmp_path / "verification_report.json"

    report = verify_cv(
        cv_data=valid_cv_data,
        tex_path=tex_path,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        output_pdf_path=pdf_path,
        report_path=report_path,
    )

    assert report.passed is True, [g for g in report.gates if not g.passed]
    assert report.passed_gates == 5
    assert pdf_path.is_file()
    assert report_path.is_file()

    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["passed"] is True
    assert persisted["sha256"]["template_tex"] == before_sha
    assert persisted["sha256"]["cv_pdf"] is not None
    assert len(persisted["sha256"]["cv_pdf"]) == 64

    # templates/ permanece 100% intacta e sem arquivos temporários
    assert sorted(p.name for p in templates_dir.iterdir()) == before_files
    assert hashlib.sha256(TEMPLATE_PATH.read_bytes()).hexdigest() == before_sha


def test_verify_cv_fails_closed_on_project_summary_over_150_chars(
    tmp_path: Path,
    valid_cv_data: CVData,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    # Contorna Pydantic com model_construct para testar a barreira fail-closed do Gate 1
    overlong_project = CVProject.model_construct(
        name="ProjetoLongo",
        summary=(
            "Plataforma em Python e FastAPI com PostgreSQL e Docker construída para "
            "ultrapassar deliberadamente o limite máximo estrito de cento e cinquenta caracteres."
        ),
        url="https://github.com/mariaclarasilva/longo",
        link_label="GitHub",
        evidence_ref="code:ff-jobs:python",
        highlights=[],
        supporting_evidence_refs=[],
    )
    assert len(overlong_project.summary) > 150

    bad_cv = valid_cv_data.model_copy(update={"projects": [overlong_project]})
    tex_path = write_cv_tex(bad_cv, tmp_path / "cv_long_proj.tex", template_path=TEMPLATE_PATH)
    pdf_path = tmp_path / "cv_long_proj.pdf"

    report = verify_cv(
        cv_data=bad_cv,
        tex_path=tex_path,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        output_pdf_path=pdf_path,
    )

    assert report.passed is False
    gate1 = report.gates[0]
    assert gate1.gate == 1
    assert gate1.passed is False
    assert any("150 caracteres" in err for err in gate1.errors)
    assert not pdf_path.exists()


def test_verify_cv_fails_closed_on_tampered_preamble(
    tmp_path: Path,
    valid_cv_data: CVData,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    tex_path = write_cv_tex(
        valid_cv_data,
        tmp_path / "cv_tampered.tex",
        template_path=TEMPLATE_PATH,
    )
    original_tex = tex_path.read_text(encoding="utf-8")
    tampered_tex = original_tex.replace("top=0.95cm", "top=0.80cm", 1)
    assert tampered_tex != original_tex
    tex_path.write_text(tampered_tex, encoding="utf-8")

    pdf_path = tmp_path / "cv_tampered.pdf"
    report = verify_cv(
        cv_data=valid_cv_data,
        tex_path=tex_path,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        output_pdf_path=pdf_path,
    )

    assert report.passed is False
    gate2 = report.gates[1]
    assert gate2.gate == 2
    assert gate2.passed is False
    assert any("Preâmbulo" in err for err in gate2.errors)
    assert not pdf_path.exists()


def test_verify_cv_fails_closed_on_missing_evidence_ref_and_ungrounded_term(
    tmp_path: Path,
    valid_cv_data: CVData,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    bad_skill = CVSkillItem(name="Python", evidence_ref="code:ff-jobs:inexistente")
    ungrounded_bullet = CVBullet(
        text="Orquestrou clusters Kubernetes com Kafka em produção.",
        evidence_ref="code:ff-jobs:python",
    )
    bad_exp = valid_cv_data.experiences[0].model_copy(update={"bullets": [ungrounded_bullet]})
    bad_cv = valid_cv_data.model_copy(
        update={
            "skills": [CVSkillCategory(category="Core", items=[bad_skill])],
            "experiences": [bad_exp],
        }
    )

    tex_path = write_cv_tex(
        bad_cv,
        tmp_path / "cv_ungrounded.tex",
        template_path=TEMPLATE_PATH,
    )
    pdf_path = tmp_path / "cv_ungrounded.pdf"

    report = verify_cv(
        cv_data=bad_cv,
        tex_path=tex_path,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        output_pdf_path=pdf_path,
    )

    assert report.passed is False
    gate1 = report.gates[0]
    assert gate1.passed is False
    assert any("code:ff-jobs:inexistente" in err for err in gate1.errors)
    assert any("Kubernetes" in err for err in gate1.errors)
    assert any("Kafka" in err for err in gate1.errors)
    assert not pdf_path.exists()


def test_write_cv_tex_refuses_writing_inside_templates_directory(valid_cv_data: CVData) -> None:
    with pytest.raises(ValueError, match="templates/"):
        write_cv_tex(
            valid_cv_data,
            TEMPLATE_PATH.parent / "proibido.tex",
            template_path=TEMPLATE_PATH,
        )


def test_verify_cv_enforces_summary_length_experience_bullets_english_skills_and_project_url(
    tmp_path: Path,
    valid_cv_data: CVData,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    # Viola simultaneamente os 4 novos critérios de qualidade fail-closed:
    # 1) summary curto (< 400 chars), 2) inglês e skill sinérgica ausentes em Skills,
    # 3) experiência com apenas 1 bullet (< 2), 4) projeto sem URL do repositório GitHub
    bad_skills = [
        CVSkillCategory(
            category="Backend",
            items=[CVSkillItem(name="Python", evidence_ref="code:ff-jobs:python")],
        )
    ]
    bad_exp = valid_cv_data.experiences[0].model_copy(
        update={"bullets": [valid_cv_data.experiences[0].bullets[0]]}
    )
    bad_proj = valid_cv_data.projects[0].model_copy(update={"url": ""})
    bad_cv = valid_cv_data.model_copy(
        update={
            "summary": "Engenheira Python com foco em APIs escaláveis.",
            "skills": bad_skills,
            "experiences": [bad_exp],
            "projects": [bad_proj],
        }
    )

    tex_path = write_cv_tex(bad_cv, tmp_path / "cv_quality_fail.tex", template_path=TEMPLATE_PATH)
    report = verify_cv(
        cv_data=bad_cv,
        tex_path=tex_path,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        required_skills=["Python", "AWS"],
    )

    assert report.passed is False
    gate1 = report.gates[0]
    assert gate1.passed is False
    assert any("entre 400 e 600" in err for err in gate1.errors)
    assert any("entre 2 e 5 bullets" in err for err in gate1.errors)
    assert any("AWS" in err and "sinergia" in err for err in gate1.errors)
    assert any("proficiência em inglês" in err for err in gate1.errors)
    assert any("URL do repositório" in err for err in gate1.errors)

    # Em currículo em inglês, 'English (C1)' casa com 'Inglês Avançado (C1)' no grafo
    en_skills = [
        CVSkillCategory(
            category="Backend & Cloud",
            items=[
                CVSkillItem(name="Python", evidence_ref="code:ff-jobs:python"),
                CVSkillItem(name="FastAPI", evidence_ref="code:ff-jobs:fastapi"),
                CVSkillItem(name="PostgreSQL", evidence_ref="code:ff-jobs:postgresql"),
                CVSkillItem(name="Docker", evidence_ref="code:ff-jobs:docker"),
                CVSkillItem(name="AWS", evidence_ref="code:ff-jobs:aws"),
                CVSkillItem(name="pytest", evidence_ref="code:ff-jobs:pytest"),
                CVSkillItem(name="English (C1)", evidence_ref="metric:idioma-en"),
            ],
        )
    ]
    en_cv = valid_cv_data.model_copy(update={"language": "en", "skills": en_skills})
    en_tex = write_cv_tex(en_cv, tmp_path / "cv_en_valid.tex", template_path=TEMPLATE_PATH)
    en_report = verify_cv(
        cv_data=en_cv,
        tex_path=en_tex,
        evidence_graph=sample_evidence_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        required_skills=["Python", "AWS"],
    )
    assert en_report.passed is True, [g for g in en_report.gates if not g.passed]
    assert en_report.gates[3].details["summary_lines"] <= 5
