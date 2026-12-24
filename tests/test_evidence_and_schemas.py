"""Testes do grafo de evidências e schemas Pydantic v2 estritos (Etapa 4)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from ff_jobs.evidence import (
    build_evidence_graph,
    build_evidence_graph_with_status,
    normalize_git_remote_url,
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
    JobSpec,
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


def _init_sample_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)

    # Commit 1 de terceiro: declara dependências (incluindo redis e django não usados pelo autor)
    # e cita tecnologias apenas no README.md (Kubernetes, Spark, Blockchain)
    (repo / "pyproject.toml").write_text(
        """
[project]
name = "sample-service"
version = "0.1.0"
dependencies = [
    "fastapi>=0.115.0",
    "httpx>=0.27.0",
    "pyyaml>=6.0",
    "redis>=5.0.0",
    "django>=5.0",
]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        "# Sample Service\nArquitetura com Kubernetes, Apache Spark e Blockchain.\n",
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src" / "third_party.py").write_text(
        "import django\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".", author_name="Outro Dev", author_email="outro@corp.com")
    _git(
        repo,
        "commit",
        "-m",
        "initial third-party setup",
        author_name="Outro Dev",
        author_email="outro@corp.com",
    )

    # Commit 2 do candidato: importa apenas FastAPI, httpx e PyYAML (via `import yaml`),
    # além de Dockerfile e Terraform próprios
    (repo / "src" / "api.py").write_text(
        "from fastapi import FastAPI\nimport httpx\nimport yaml\n\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (repo / "Dockerfile").write_text(
        "FROM python:3.12-slim\nCMD [\"python\", \"-m\", \"src.api\"]\n",
        encoding="utf-8",
    )
    (repo / "infra").mkdir()
    (repo / "infra" / "main.tf").write_text(
        'provider "aws" {\n  region = "us-east-1"\n}\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".", author_name="Candidato", author_email="candidato@exemplo.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: implement candidate authored API and infra",
        author_name="Candidato",
        author_email="candidato@exemplo.com",
    )


def test_evidence_builder_authorship_proof_and_unused_dependency_discard(tmp_path: Path) -> None:
    repo = tmp_path / "backend-repo"
    _init_sample_git_repo(repo)

    metrics_file = tmp_path / "business_metrics.yaml"
    metrics_file.write_text(
        """
metrics:
  - id: "metric:latencia-p99"
    term: "Redução de 42% na latência p99"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    out_path = tmp_path / "data" / "evidence_graph.json"
    graph = build_evidence_graph(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
    )

    assert out_path.is_file()

    # Tecnologias efetivamente escritas/importadas pelo candidato entram como code_authored
    for expected_term in ("Python", "FastAPI", "httpx", "PyYAML", "Docker", "Terraform", "AWS"):
        matches = graph.find_by_term(expected_term, only_code_authored=True)
        assert matches, f"Esperava encontrar {expected_term} como code_authored"
        assert all(item.verified_import is True for item in matches)
        assert all(item.repo == "backend-repo" for item in matches)

    # Dependência declarada em pyproject.toml mas nunca importada (`redis`) é descartada
    assert graph.has_term("redis") is False

    # Dependência importada apenas em commit de terceiro (`django`) é descartada
    assert graph.has_term("django") is False

    # Tecnologias citadas apenas no README.md são descartadas
    for readme_only in ("Kubernetes", "Spark", "Apache Spark", "Blockchain"):
        assert graph.has_term(readme_only) is False

    # Métrica de negócio entra como declared_metric com verified_import=False
    metric_item = graph.get_by_id("metric:latencia-p99")
    assert metric_item is not None
    assert metric_item.source_type == "declared_metric"
    assert metric_item.verified_import is False


def test_evidence_cache_by_head_sha_metrics_hash_and_force_flag(tmp_path: Path) -> None:
    repo = tmp_path / "cache-repo"
    _init_sample_git_repo(repo)

    metrics_file = tmp_path / "metrics.yaml"
    metrics_file.write_text('metrics:\n  - "99.95% de disponibilidade"\n', encoding="utf-8")
    out_path = tmp_path / "data" / "evidence_graph.json"

    first = build_evidence_graph_with_status(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
    )
    assert first.cache_hit is False
    assert first.graph.has_term("redis") is False

    # Mesmo HEAD e mesmo hash de métricas -> cache_hit=True
    second = build_evidence_graph_with_status(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
    )
    assert second.cache_hit is True
    assert second.graph == first.graph

    # Flag force=True força reindexação mesmo com SHAs idênticos
    forced = build_evidence_graph_with_status(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
        force=True,
    )
    assert forced.cache_hit is False

    # Novo commit do autor importando redis muda o HEAD SHA -> invalida cache automaticamente
    (repo / "src" / "cache.py").write_text("import redis\n", encoding="utf-8")
    _git(repo, "add", "src/cache.py", author_name="Candidato", author_email="candidato@exemplo.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: add redis client",
        author_name="Candidato",
        author_email="candidato@exemplo.com",
    )

    after_commit = build_evidence_graph_with_status(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
    )
    assert after_commit.cache_hit is False
    assert after_commit.graph.has_term("redis") is True

    # Mudança em business_metrics_path também invalida o cache mesmo sem novo commit
    metrics_file.write_text(
        'metrics:\n  - "99.95% de disponibilidade"\n  - "US$ 120k economizados/ano"\n',
        encoding="utf-8",
    )
    after_metrics_edit = build_evidence_graph_with_status(
        git_author="candidato@exemplo.com",
        repos=[repo],
        business_metrics_path=metrics_file,
        output_path=out_path,
    )
    assert after_metrics_edit.cache_hit is False
    assert after_metrics_edit.graph.has_term("US$ 120k economizados/ano") is True


def test_multi_ecosystem_manifests_js_and_go(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)

    (repo / "package.json").write_text(
        '{"dependencies": {"zod": "^3.23.0", "lodash": "^4.17.21"}}\n',
        encoding="utf-8",
    )
    (repo / "index.ts").write_text('import { z } from "zod";\nexport const s = z.string();\n')
    (repo / "go.mod").write_text(
        "module example.com/app\n\ngo 1.22\n\nrequire (\n"
        "\tgithub.com/jackc/pgx/v5 v5.6.0\n"
        "\tgithub.com/unused/lib v1.0.0\n"
        ")\n",
        encoding="utf-8",
    )
    (repo / "main.go").write_text(
        'package main\n\nimport "github.com/jackc/pgx/v5/pgxpool"\n\n'
        "func main() { _ = pgxpool.Pool{} }\n"
    )

    _git(repo, "add", ".", author_name="Candidato", author_email="candidato@exemplo.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: add ts and go services",
        author_name="Candidato",
        author_email="candidato@exemplo.com",
    )

    graph = build_evidence_graph(
        git_author="candidato@exemplo.com",
        repos=[repo],
        output_path=tmp_path / "graph.json",
    )
    assert graph.has_term("TypeScript") is True
    assert graph.has_term("zod") is True
    assert graph.has_term("lodash") is False
    assert graph.has_term("Go") is True
    assert graph.has_term("PostgreSQL") is True  # pgx normalizado para PostgreSQL
    assert graph.has_term("lib") is False


def test_evidence_builder_expands_tilde_in_repo_and_metrics_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home_user"
    repo = fake_home / "GolandProjects" / "gotorr"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)
    (repo / "go.mod").write_text("module example.com/gotorr\n\ngo 1.22\n", encoding="utf-8")
    (repo / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")

    # Autor no commit sem acento ('Otavio') enquanto git_author usa 'Otávio Cartaxo <email>'
    _git(repo, "add", ".", author_name="Otavio Cartaxo", author_email="oacartaxo@gmail.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: init gotorr",
        author_name="Otavio Cartaxo",
        author_email="oacartaxo@gmail.com",
    )

    metrics_file = fake_home / "metrics.yaml"
    metrics_file.write_text('metrics:\n  - "99.9% uptime"\n', encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))

    graph = build_evidence_graph(
        git_author="Otávio Cartaxo <oacartaxo@gmail.com>",
        repos=["~/GolandProjects/gotorr/"],
        business_metrics_path="~/metrics.yaml",
        output_path="~/data/evidence_graph.json",
    )

    assert repo.resolve().as_posix() in graph.repos_head_sha
    assert graph.has_term("Go") is True
    assert graph.has_term("99.9% uptime") is True
    assert (fake_home / "data" / "evidence_graph.json").is_file()


def test_job_spec_deterministic_coverage_and_cutoff_decision() -> None:
    graph = EvidenceGraph(
        repos_head_sha={"/repo": "abc123"},
        items=[
            EvidenceItem(
                id="code:repo:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:abc|file:app.py",
                repo="repo",
                verified_import=True,
            ),
            EvidenceItem(
                id="code:repo:postgres",
                term="PostgreSQL",
                source_type="code_authored",
                pointer="commit:abc|import:db.py:1|manifest:pyproject.toml",
                repo="repo",
                verified_import=True,
            ),
        ],
    )

    approved_spec = JobSpec(
        hard_blockers=[],
        must_haves=["Python", "Postgres", "Kafka"],
        nice_to_haves=["Docker"],
        detected_language="EN",
    )
    assert approved_spec.detected_language == "en"
    assert approved_spec.must_have_coverage(graph) == pytest.approx(2 / 3)

    decision_ok = approved_spec.evaluate_cutoff(graph, min_must_have_score=0.60)
    assert decision_ok.approved is True
    assert decision_ok.matched_must_haves == ["Python", "Postgres"]
    assert decision_ok.missing_must_haves == ["Kafka"]

    decision_low_score = approved_spec.evaluate_cutoff(graph, min_must_have_score=0.80)
    assert decision_low_score.approved is False
    assert any("must_haves insuficiente" in r for r in decision_low_score.reasons)

    blocked_spec = JobSpec(
        hard_blockers=["US citizenship required"],
        must_haves=["Python"],
        detected_language="en",
    )
    assert blocked_spec.evaluate_cutoff(graph, min_must_have_score=0.60).approved is False


def _valid_cv_data_kwargs() -> dict[str, object]:
    return {
        "language": "pt",
        "header": CVHeader(
            full_name="Maria Silva",
            contacts=[
                CVContactItem(label="maria@exemplo.com", url="mailto:maria@exemplo.com"),
                CVContactItem(label="GitHub", url="https://github.com/mariasilva"),
            ],
        ),
        "summary": "Engenheira de Software Sênior focada em sistemas distribuídos em Python.",
        "skills": [
            CVSkillCategory(
                category="Backend",
                items=[CVSkillItem(name="Python", evidence_ref="code:repo:python")],
            )
        ],
        "experiences": [
            CVExperience(
                role="Senior Software Engineer",
                company="Acme",
                location="Remoto",
                period="2023 -- Atual",
                bullets=[
                    CVBullet(
                        text="Reduziu latência p99 em 42% em APIs Python.",
                        evidence_ref="metric:latencia-p99",
                        supporting_evidence_refs=["code:repo:python"],
                    )
                ],
            )
        ],
        "education": [
            CVEducation(
                degree="Bacharelado em Ciência da Computação",
                institution="USP",
                period="2016 -- 2020",
            )
        ],
        "projects": [
            CVProject(
                name="FF-Jobs",
                summary="Pipeline CLI determinístico em Python para geração fail-closed de CVs.",
                url="https://github.com/mariasilva/ff-jobs",
                evidence_ref="code:repo:python",
            )
        ],
    }


def test_pydantic_strict_cv_data_rejects_long_project_extra_fields_and_limits() -> None:
    valid_cv = CVData(**_valid_cv_data_kwargs())  # type: ignore[arg-type]
    assert valid_cv.all_evidence_refs() == (
        "code:repo:python",
        "metric:latencia-p99",
        "code:repo:python",
        "code:repo:python",
    )

    # Exatamente 150 caracteres é aceito
    exact_150 = CVProject(
        name="Proj150",
        summary="a" * 150,
        evidence_ref="code:repo:python",
    )
    assert len(exact_150.summary) == 150

    # > 150 caracteres em project.summary é rejeitado
    with pytest.raises(ValidationError, match="150 caracteres"):
        CVProject(
            name="Proj151",
            summary="a" * 151,
            evidence_ref="code:repo:python",
        )

    # Campos extras são rejeitados (extra="forbid") em todos os modelos
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CVProject(
            name="ProjExtra",
            summary="Resumo válido.",
            evidence_ref="code:repo:python",
            campo_nao_declarado="proibido",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        JobSpec(must_haves=["Python"], extra_field=123)  # type: ignore[call-arg]

    # evidence_ref vazio ou ausente é rejeitado em bullet, skill e projeto
    with pytest.raises(ValidationError):
        CVSkillItem(name="Python", evidence_ref="   ")
    with pytest.raises(ValidationError):
        CVBullet(text="Implementou API.", evidence_ref="")

    # Mais de 3 projetos ou mais de 3 experiências é rejeitado
    kwargs_4_projects = _valid_cv_data_kwargs()
    kwargs_4_projects["projects"] = [
        CVProject(name=f"P{i}", summary="Resumo curto.", evidence_ref="code:repo:python")
        for i in range(4)
    ]
    with pytest.raises(ValidationError):
        CVData(**kwargs_4_projects)  # type: ignore[arg-type]

    kwargs_4_exps = _valid_cv_data_kwargs()
    sample_exp = kwargs_4_exps["experiences"][0]  # type: ignore[index]
    kwargs_4_exps["experiences"] = [sample_exp] * 4
    with pytest.raises(ValidationError):
        CVData(**kwargs_4_exps)  # type: ignore[arg-type]


def test_jvm_canonical_evidence_mapping_and_cutoff_diagnostics(tmp_path: Path) -> None:
    repo = tmp_path / "spring-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)

    (repo / "pom.xml").write_text(
        """
<project>
  <dependencies>
    <dependency>
      <groupId>org.springframework.boot</groupId>
      <artifactId>spring-boot-starter-data-jpa</artifactId>
    </dependency>
    <dependency>
      <groupId>org.junit.jupiter</groupId>
      <artifactId>junit-jupiter</artifactId>
    </dependency>
    <dependency>
      <groupId>org.flywaydb</groupId>
      <artifactId>flyway-database-postgresql</artifactId>
    </dependency>
    <dependency>
      <groupId>software.amazon.awssdk</groupId>
      <artifactId>s3</artifactId>
    </dependency>
  </dependencies>
</project>
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (repo / "App.kt").write_text(
        """
import org.springframework.boot.autoconfigure.SpringBootApplication
import org.junit.jupiter.api.Test
import org.flywaydb.core.Flyway
import software.amazon.awssdk.services.s3.S3Client
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".", author_name="Candidato", author_email="candidato@exemplo.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: spring boot service",
        author_name="Candidato",
        author_email="candidato@exemplo.com",
    )

    graph = build_evidence_graph(
        git_author="candidato@exemplo.com",
        repos=[repo],
        output_path=tmp_path / "graph.json",
    )
    for expected in (
        "Kotlin",
        "Spring Boot",
        "JPA",
        "JUnit",
        "Flyway",
        "PostgreSQL",
        "AWS",
        "Amazon S3",
    ):
        assert graph.has_term(expected, only_code_authored=True), f"Faltou {expected}"

    # Sinônimos lexicais estritos da mesma tecnologia casam sem inferência entre frameworks
    assert graph.has_term("SpringBoot")
    assert graph.has_term("JUnit 5")
    assert graph.has_term("Spring Data JPA")
    assert graph.has_term("AWS S3")

    spec = JobSpec(must_haves=["Kotlin", "Spring Boot", "Kafka", "Kubernetes"])
    decision = spec.evaluate_cutoff(graph, min_must_have_score=0.60)
    assert decision.approved is False
    assert decision.must_have_coverage == pytest.approx(0.5)
    assert "matched: Kotlin, Spring Boot" in decision.reasons[0]
    assert "missing: Kafka, Kubernetes" in decision.reasons[0]


def test_git_remote_url_normalization_and_repos_urls_in_evidence_graph(tmp_path: Path) -> None:
    assert (
        normalize_git_remote_url("git@github.com:ocartaxo/kofood.git")
        == "https://github.com/ocartaxo/kofood"
    )
    assert (
        normalize_git_remote_url("https://github.com/ocartaxo/komilles.git")
        == "https://github.com/ocartaxo/komilles"
    )
    assert (
        normalize_git_remote_url("ssh://git@github.com/ocartaxo/voidkv.git")
        == "https://github.com/ocartaxo/voidkv"
    )
    assert normalize_git_remote_url("/local/path/repo") is None

    repo = tmp_path / "kofood"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:ocartaxo/kofood.git"],
        check=True,
        capture_output=True,
        text=True,
    )
    (repo / "main.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", ".", author_name="Candidato", author_email="candidato@exemplo.com")
    _git(
        repo,
        "commit",
        "-m",
        "feat: init",
        author_name="Candidato",
        author_email="candidato@exemplo.com",
    )

    graph = build_evidence_graph(
        git_author="candidato@exemplo.com",
        repos=[repo],
        output_path=tmp_path / "graph.json",
    )
    assert graph.repos_urls == {"kofood": "https://github.com/ocartaxo/kofood"}
