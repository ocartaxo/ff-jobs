"""Testes do renderizador determinístico e verificador fail-closed de 5 gates (Etapa 5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pymupdf
import pytest

from ff_jobs.render import (
    MAX_BLOCK_BOLD_CHAR_RATIO,
    MAX_BULLET_BOLD_SPANS,
    MAX_DOC_PROSE_BOLD_CHAR_RATIO,
    MAX_PROJECT_BOLD_SPANS,
    MAX_SUMMARY_BOLD_SPANS,
    enrich_cv_highlights,
    escape_latex,
    render_cv_tex,
    render_highlighted_text,
    write_cv_tex,
)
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


def test_render_highlighted_text_boundaries_grounding_metrics_and_budget() -> None:
    graph = EvidenceGraph(
        items=[
            EvidenceItem(
                id="code:r:java",
                term="Java",
                source_type="code_authored",
                pointer="commit:a|file:App.java",
                repo="r",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:r:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:a|file:app.py",
                repo="r",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:r:aws",
                term="AWS",
                source_type="code_authored",
                pointer="commit:a|tf:main.tf:1",
                repo="r",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:r:pg",
                term="PostgreSQL",
                source_type="code_authored",
                pointer="commit:a|import:db.py:1|manifest:pyproject.toml",
                repo="r",
                verified_import=True,
            ),
        ]
    )

    # 1. Fronteira de palavra: 'Java' não pode destacar dentro de 'JavaScript'
    # 2. Grounding: 'Kubernetes' fora do grafo jamais recebe negrito
    # 3. Impacto: '40%' e 'R$ 150k/ano' são destacados automaticamente
    text = (
        "Migrou rotinas JavaScript e APIs Java com Kubernetes na AWS, "
        "obtendo redução de 40% na latência e economia de R$ 150k/ano."
    )
    rendered = render_highlighted_text(
        text,
        highlights=["Java", "Kubernetes", r"\textbf{AWS}"],
        evidence_graph=graph,
        job_keywords=["Java", "Kubernetes", "AWS"],
        include_impact_metrics=True,
    )
    assert r"\textbf{Java}Script" not in rendered
    assert r"\textbf{Java}" in rendered
    assert r"\textbf{Kubernetes}" not in rendered
    assert r"\textbf{AWS}" in rendered
    assert r"\textbf{40\%}" in rendered
    assert r"\textbf{R\$ 150k/ano}" in rendered

    # 4. Orçamento tipográfico por bloco (teto de densidade e de spans)
    dense_text = "Python Java AWS PostgreSQL Python Java AWS PostgreSQL API REST backend."
    budgeted = render_highlighted_text(
        dense_text,
        evidence_graph=graph,
        job_keywords=["Python", "Java", "AWS", "PostgreSQL"],
        max_bold_ratio=0.30,
        max_spans=2,
    )
    assert budgeted.count(r"\textbf{") == 2


def test_pdf_keyword_highlights_oracle_lualatex_pymupdf_and_1page_stress(
    tmp_path: Path,
    sample_evidence_graph: EvidenceGraph,
    shared_baseline_path: Path,
) -> None:
    """Oráculo Fase 3: LuaLaTeX real + PyMuPDF dict provando spans NotoSans-Bold,
    teto de densidade e 5/5 PASS em fixture de estresse próxima ao limite de 1 página A4."""
    # Grafo com Java + métricas adicionais para testar estresse e fronteira de palavra
    stress_items = list(sample_evidence_graph.items) + [
        EvidenceItem(
            id="code:ff-jobs:java",
            term="Java",
            source_type="code_authored",
            pointer="commit:deadbeef|file:Service.java",
            repo="ff-jobs",
            verified_import=True,
        ),
        EvidenceItem(
            id="code:ff-jobs:sql",
            term="SQL",
            source_type="code_authored",
            pointer="commit:deadbeef|file:schema.sql",
            repo="ff-jobs",
            verified_import=True,
        ),
        EvidenceItem(
            id="code:ff-jobs:bash",
            term="Bash",
            source_type="code_authored",
            pointer="commit:deadbeef|file:deploy.sh",
            repo="ff-jobs",
            verified_import=True,
        ),
        EvidenceItem(
            id="metric:impacto-bff",
            term="Redução de 40% no payload e aumento de 18% no engajamento",
            source_type="declared_metric",
            pointer="business_metrics.yaml:metrics[2]",
            repo=None,
            verified_import=False,
        ),
    ]
    stress_graph = sample_evidence_graph.model_copy(update={"items": stress_items})

    # Simula saída real do LLM: highlights vazios em todos os bullets e projetos,
    # e resumo contendo keywords + frase parafraseada inválida + termo não ancorado
    stress_cv_raw = CVData(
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
            "Engenheira de Software Sênior com 8+ anos projetando e escalando serviços backend "
            "distribuídos em Python, FastAPI e Java sobre AWS, com persistência transacional em "
            "PostgreSQL e SQL, empacotamento em Docker e suítes automatizadas com pytest. Atuação "
            "comprovada em arquitetura de APIs financeiras críticas, automação operacional em "
            "Bash, redução de 38% na latência p99, economia de R$ 150k/ano e ganho de 40% em "
            "eficiência de payload em sistemas de alta disponibilidade com foco em confiabilidade."
        ),
        summary_highlights=[
            "frase parafraseada que nao existe literal",
            "Kubernetes",
            "Python",
        ],
        skills=[
            CVSkillCategory(
                category="Linguagens & Backend",
                items=[
                    CVSkillItem(name="Python", evidence_ref="code:ff-jobs:python"),
                    CVSkillItem(name="FastAPI", evidence_ref="code:ff-jobs:fastapi"),
                    CVSkillItem(name="Java", evidence_ref="code:ff-jobs:java"),
                    CVSkillItem(name="pytest", evidence_ref="code:ff-jobs:pytest"),
                ],
            ),
            CVSkillCategory(
                category="Dados & Persistência",
                items=[
                    CVSkillItem(name="PostgreSQL", evidence_ref="code:ff-jobs:postgresql"),
                    CVSkillItem(name="SQL", evidence_ref="code:ff-jobs:sql"),
                    CVSkillItem(name="Bash", evidence_ref="code:ff-jobs:bash", highlight=False),
                ],
            ),
            CVSkillCategory(
                category="Cloud & Infraestrutura",
                items=[
                    CVSkillItem(name="AWS", evidence_ref="code:ff-jobs:aws"),
                    CVSkillItem(name="Docker", evidence_ref="code:ff-jobs:docker"),
                ],
            ),
            CVSkillCategory(
                category="Idiomas",
                items=[
                    CVSkillItem(name="Inglês Avançado (C1)", evidence_ref="metric:idioma-en"),
                ],
            ),
        ],
        experiences=[
            CVExperience(
                role="Staff Backend Engineer",
                company="PagamentosBR | Unidade de Liquidação",
                location="Remoto (Brasil)",
                period="Jan 2023 -- Atual",
                bullets=[
                    CVBullet(
                        text=(
                            "Reestruturou APIs críticas de liquidação em Python e FastAPI com "
                            "PostgreSQL na AWS, atingindo redução de 38% na latência p99 e "
                            "economia anual de R$ 150k/ano em computação."
                        ),
                        evidence_ref="metric:latencia-p99",
                        highlights=[],
                        supporting_evidence_refs=[
                            "code:ff-jobs:python",
                            "code:ff-jobs:fastapi",
                            "code:ff-jobs:postgresql",
                            "code:ff-jobs:aws",
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Consolidou estratégia de testes automatizados com pytest e "
                            "contratos de integração em Docker, elevando confiabilidade de "
                            "publicação e reduzindo retrabalho operacional em 45%."
                        ),
                        evidence_ref="code:ff-jobs:pytest",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:docker"],
                    ),
                    CVBullet(
                        text=(
                            "Otimizou consultas críticas em PostgreSQL e rotinas SQL com "
                            "particionamento e índices parciais para suportar picos mensais "
                            "acima de 150 milhões de registros processados."
                        ),
                        evidence_ref="code:ff-jobs:postgresql",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:sql"],
                    ),
                    CVBullet(
                        text=(
                            "Automatizou provisionamento de ambientes efêmeros em AWS e Docker "
                            "com scripts Bash versionados, encurtando o tempo de validação de "
                            "pull requests de 40ms para 18ms por etapa crítica."
                        ),
                        evidence_ref="code:ff-jobs:bash",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:aws", "code:ff-jobs:docker"],
                    ),
                ],
            ),
            CVExperience(
                role="Senior Software Engineer",
                company="FinCore Sistemas | Plataforma Core",
                location="Remoto (Brasil)",
                period="Mar 2020 -- Dez 2022",
                bullets=[
                    CVBullet(
                        text=(
                            "Projetou serviços de conciliação em Java e Python integrados a "
                            "PostgreSQL, garantindo redução de 40% no payload trafegado entre "
                            "produtores e consumidores internos."
                        ),
                        evidence_ref="metric:impacto-bff",
                        highlights=[],
                        supporting_evidence_refs=[
                            "code:ff-jobs:java",
                            "code:ff-jobs:python",
                            "code:ff-jobs:postgresql",
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Evoluiu consultas analíticas em SQL e pipelines de auditoria com "
                            "pytest, promovendo aumento de 18% no engajamento operacional do "
                            "painel de tesouraria corporativa."
                        ),
                        evidence_ref="metric:impacto-bff",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:sql", "code:ff-jobs:pytest"],
                    ),
                    CVBullet(
                        text=(
                            "Padronizou empacotamento em Docker com imagens mínimas na AWS, "
                            "eliminando desvios de configuração entre homologação e produção "
                            "em dez serviços críticos de pagamento."
                        ),
                        evidence_ref="code:ff-jobs:docker",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:aws"],
                    ),
                    CVBullet(
                        text=(
                            "Implementou validações de contrato e automações de release em "
                            "Bash, reduzindo incidentes de regressão e acelerando o ciclo de "
                            "diagnóstico pós-implantação no time."
                        ),
                        evidence_ref="code:ff-jobs:bash",
                        highlights=[],
                    ),
                ],
            ),
            CVExperience(
                role="Software Engineer",
                company="DataPay Tecnologia",
                location="São Paulo, SP (Remoto)",
                period="Jan 2018 -- Fev 2020",
                bullets=[
                    CVBullet(
                        text=(
                            "Desenvolveu módulos backend de cobrança em Java com persistência "
                            "relacional em PostgreSQL e SQL, atendendo integrações bancárias "
                            "críticas com alta disponibilidade operacional."
                        ),
                        evidence_ref="code:ff-jobs:java",
                        highlights=[],
                        supporting_evidence_refs=[
                            "code:ff-jobs:postgresql",
                            "code:ff-jobs:sql",
                        ],
                    ),
                    CVBullet(
                        text=(
                            "Criou suíte de testes regressivos em Python com pytest cobrindo "
                            "regras tarifárias e conciliação de lotes noturnos sem falhas "
                            "silenciosas em produção."
                        ),
                        evidence_ref="code:ff-jobs:pytest",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:python"],
                    ),
                    CVBullet(
                        text=(
                            "Containerizou jobs de processamento em Docker executados em AWS, "
                            "padronizando logs estruturados e reduzindo o esforço manual de "
                            "sustentação técnica em 30%."
                        ),
                        evidence_ref="code:ff-jobs:docker",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:aws"],
                    ),
                    CVBullet(
                        text=(
                            "Documentou runbooks e scripts auxiliares em Bash para verificação "
                            "de integridade de migrações SQL e recuperação segura após falhas "
                            "de conectividade externa."
                        ),
                        evidence_ref="code:ff-jobs:bash",
                        highlights=[],
                        supporting_evidence_refs=["code:ff-jobs:sql"],
                    ),
                ],
            ),
        ],
        education=[
            CVEducation(
                degree="Bacharelado em Ciência da Computação",
                institution="Universidade de São Paulo (USP)",
                period="2014 -- 2018",
                details=(
                    "Sistemas Distribuídos, Bancos de Dados, Algoritmos, Redes de Computadores, "
                    "Engenharia de Software e Estruturas de Dados."
                ),
            )
        ],
        projects=[
            CVProject(
                name="FastLedger",
                summary=(
                    "Motor de conciliação financeira assíncrono em Python e FastAPI com "
                    "persistência transacional em PostgreSQL na AWS."
                ),
                url="https://github.com/mariaclarasilva/fastledger",
                link_label="GitHub",
                evidence_ref="code:ff-jobs:fastapi",
                highlights=[],
                supporting_evidence_refs=[
                    "code:ff-jobs:python",
                    "code:ff-jobs:postgresql",
                    "code:ff-jobs:aws",
                ],
            ),
            CVProject(
                name="PayGuard",
                summary=(
                    "Serviço backend em Java com validação de contratos em Docker, consultas SQL "
                    "otimizadas e automação de testes em pytest."
                ),
                url="https://github.com/mariaclarasilva/fastledger",
                link_label="GitHub",
                evidence_ref="code:ff-jobs:java",
                highlights=[],
                supporting_evidence_refs=[
                    "code:ff-jobs:docker",
                    "code:ff-jobs:sql",
                    "code:ff-jobs:pytest",
                ],
            ),
            CVProject(
                name="OpsRunner",
                summary=(
                    "Utilitário CLI em Python e Bash para empacotamento Docker e auditoria de "
                    "ambientes de execução em AWS."
                ),
                url="https://github.com/mariaclarasilva/fastledger",
                link_label="GitHub",
                evidence_ref="code:ff-jobs:bash",
                highlights=[],
                supporting_evidence_refs=[
                    "code:ff-jobs:python",
                    "code:ff-jobs:docker",
                    "code:ff-jobs:aws",
                ],
            ),
        ],
    )

    enriched = enrich_cv_highlights(
        stress_cv_raw,
        evidence_graph=stress_graph,
        job_keywords=["Python", "FastAPI", "PostgreSQL", "AWS", "Docker", "Kubernetes"],
    )

    # Verifica orçamento por bloco e ausência de termos não ancorados
    assert len(enriched.summary_highlights) <= MAX_SUMMARY_BOLD_SPANS
    assert "Kubernetes" not in enriched.summary_highlights
    assert all(
        len(b.highlights) <= MAX_BULLET_BOLD_SPANS
        for e in enriched.experiences
        for b in e.bullets
    )
    assert all(len(p.highlights) <= MAX_PROJECT_BOLD_SPANS for p in enriched.projects)
    for exp in enriched.experiences:
        for bullet in exp.bullets:
            bold_len = sum(len(h) for h in bullet.highlights)
            assert bold_len <= int(len(bullet.text) * MAX_BLOCK_BOLD_CHAR_RATIO) + 1

    tex_path = write_cv_tex(
        enriched,
        tmp_path / "cv_stress_bold.tex",
        template_path=TEMPLATE_PATH,
    )
    pdf_path = tmp_path / "cv_stress_bold.pdf"
    report = verify_cv(
        cv_data=enriched,
        tex_path=tex_path,
        evidence_graph=stress_graph,
        template_path=TEMPLATE_PATH,
        baseline_path=shared_baseline_path,
        output_pdf_path=pdf_path,
        required_skills=["Python", "FastAPI", "PostgreSQL", "AWS", "Docker"],
    )

    assert report.passed is True, [g for g in report.gates if not g.passed]
    assert report.passed_gates == 5
    assert pdf_path.is_file()

    # Inspeção binária via PyMuPDF: comprova spans NotoSans-Bold e teto de densidade na prosa
    with pymupdf.open(pdf_path) as doc:
        assert doc.page_count == 1
        page = doc[0]
        page_dict = page.get_text("dict")

    all_bold_spans: list[str] = []
    prose_bold_chars = 0
    prose_total_chars = 0
    in_experience = False
    in_education = False
    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            line_text = "".join(str(sp.get("text") or "") for sp in line.get("spans", [])).strip()
            if line_text == "Experiência Profissional":
                in_experience = True
                continue
            if line_text == "Formação Acadêmica":
                in_education = True
                in_experience = False
                continue

            is_bullet_line = in_experience and not in_education and (
                line_text.startswith("•")
                or any(
                    sp.get("font") == "NotoSans-Regular"
                    for sp in line.get("spans", [])
                )
            )
            for span in line.get("spans", []):
                font_name = str(span.get("font") or "")
                txt = str(span.get("text") or "")
                stripped = txt.strip()
                if not stripped or stripped == "•":
                    continue
                if "Bold" in font_name:
                    all_bold_spans.append(stripped)
                if is_bullet_line:
                    # Exclui cabeçalhos de cargo/data (linhas 100% bold/italic)
                    if not line_text.startswith("•") and all(
                        "Bold" in str(s.get("font") or "")
                        or "Italic" in str(s.get("font") or "")
                        or not str(s.get("text") or "").strip()
                        for s in line.get("spans", [])
                    ):
                        continue
                    prose_total_chars += len(stripped)
                    if font_name == "NotoSans-Bold":
                        prose_bold_chars += len(stripped)

    joined_bold = " | ".join(all_bold_spans)
    expected_bold_tokens = (
        "Python",
        "FastAPI",
        "PostgreSQL",
        "AWS",
        "Docker",
        "38%",
        "R$ 150k/ano",
        "40%",
        "18%",
    )
    for expected_bold in expected_bold_tokens:
        assert expected_bold in joined_bold, (
            f"Esperava {expected_bold!r} em NotoSans-Bold; spans encontrados: {joined_bold[:400]}"
        )
    assert "Kubernetes" not in joined_bold
    assert prose_total_chars > 500
    measured_density = prose_bold_chars / prose_total_chars
    assert 0.05 < measured_density <= MAX_DOC_PROSE_BOLD_CHAR_RATIO + 0.02, (
        f"Densidade de negrito na prosa fora do orçamento: {measured_density:.3f}"
    )

    # Fixture de estresse preenche a página A4 próxima ao limite (margem inferior < 200pt)
    bottom_margin = report.gates[3].details["margins_pt"]["bottom"]
    assert bottom_margin < 220.0, f"Fixture pouco densa (bottom_margin={bottom_margin:.2f}pt)"
