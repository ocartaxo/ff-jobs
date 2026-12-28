"""Testes offline adversariais, ATS, JSON-LD, streaming e Tier 1 para `external_collector.py`."""

from __future__ import annotations

import json
import socket
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from ff_jobs.external_collector import (
    MAX_HTML_BYTES,
    MAX_JSON_BYTES,
    CollectorNeedsManualError,
    CollectorTerminalError,
    CollectorTransientError,
    HTTPExternalJobCollector,
    extract_tier1_skills,
    html_to_markdown,
    normalize_enriched_job,
    parse_manual_markdown_jd,
    validate_manual_jd_file_path,
    validate_url_ssrf,
)
from ff_jobs.rebase import CatalogMeta

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "external_golden"


def _public_resolver(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
    """Resolver DNS determinístico simulando IP público para testes offline."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _sample_catalog_meta() -> CatalogMeta:
    slugs = (
        "python",
        "go",
        "c",
        "cpp",
        "r",
        "rust",
        "java",
        "typescript",
        "react",
        "nodejs",
        "postgres",
        "redis",
        "sql",
        "kafka",
        "docker",
        "kubernetes",
        "aws",
        "terraform",
        "spring-boot",
        "microservices",
        "scikit-learn",
        "ios",
        "sre",
        "llm",
    )
    return CatalogMeta(
        skill_slugs=frozenset(slugs),
        nivel_slugs=frozenset({"senior", "staff"}),
        modelo_slugs=frozenset({"pj", "clt", "eor", "nao-informado"}),
        por_pagina_padrao=20,
        por_pagina_max=50,
        raw={"skills": [{"slug": s, "label": s} for s in slugs]},
        skill_synonyms={"go": ("Go", "Golang"), "postgres": ("PostgreSQL",)},
    )


class StepClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def __call__(self) -> datetime:
        return self.now


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/admin",
        "http://[::1]/admin",
        "http://[::ffff:127.0.0.1]/admin",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://172.16.0.1/internal",
        "http://192.168.1.1/router",
        "http://100.64.0.1/cgnat",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://user:secret@example.com/jobs/1",
        "http://0x7f000001/jobs",
        "http://2130706433/jobs",
        "http://0177.0.0.1/jobs",
        "http://127.1/jobs",
        "   ",
    ],
)
def test_ssrf_blocks_adversarial_urls_and_ip_encodings(bad_url: str) -> None:
    with pytest.raises(CollectorTerminalError):
        validate_url_ssrf(bad_url, resolver=_public_resolver)


def test_ssrf_blocks_dns_resolving_to_ipv4_mapped_or_private_and_redirects() -> None:
    def evil_dns(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        if host == "rebind-v6.test":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", port, 0, 0))]
        return _public_resolver(host, port)

    with pytest.raises(CollectorTerminalError, match="SSRF"):
        validate_url_ssrf("https://rebind-v6.test/job", resolver=evil_dns)

    # Redirect para IP privado 169.254.169.254 deve ser bloqueado no hop
    def redirect_to_metadata(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(redirect_to_metadata),
        resolver=_public_resolver,
        domain_delay=0.0,
    ) as collector:
        with pytest.raises(CollectorTerminalError, match="SSRF"):
            collector.collect("https://public.example.com/jobs/1")

    # > 5 redirecionamentos devem falhar como terminal
    def infinite_redirect(request: httpx.Request) -> httpx.Response:
        hop = int(request.url.params.get("hop", "0")) + 1
        return httpx.Response(
            302,
            headers={"Location": f"https://public.example.com/jobs?hop={hop}"},
        )

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(infinite_redirect),
        resolver=_public_resolver,
        domain_delay=0.0,
    ) as collector:
        with pytest.raises(CollectorTerminalError, match="Excesso de redirecionamentos"):
            collector.collect("https://public.example.com/jobs?hop=0")


def test_collector_isolates_rebase_api_token_and_enforces_streaming_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REBASE_API_TOKEN", "rbj_super_secret_token_do_not_leak")
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/huge-html":
            return httpx.Response(
                200,
                content=b"A" * (MAX_HTML_BYTES + 128),
            )
        if request.url.path.startswith("/v1/boards/"):
            return httpx.Response(
                200,
                content=b"{" + b" " * (MAX_JSON_BYTES + 128) + b"}",
            )
        return httpx.Response(404)

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        domain_delay=0.0,
    ) as collector:
        with pytest.raises(CollectorNeedsManualError, match="limite"):
            collector.collect("https://example.com/huge-html")

        with pytest.raises(CollectorTerminalError, match="404"):
            collector.collect("https://boards.greenhouse.io/acme/jobs/999")

    assert seen_headers
    for hdrs in seen_headers:
        lowered_keys = {k.lower() for k in hdrs}
        assert "authorization" not in lowered_keys
        assert all("rbj_super_secret_token_do_not_leak" not in v for v in hdrs.values())


def test_ats_collectors_greenhouse_lever_ashby_and_tier1_normalization() -> None:
    gh_json = json.loads((FIXTURES_DIR / "greenhouse_job.json").read_text(encoding="utf-8"))
    lever_json = json.loads((FIXTURES_DIR / "lever_job.json").read_text(encoding="utf-8"))
    ashby_json = json.loads((FIXTURES_DIR / "ashby_board.json").read_text(encoding="utf-8"))
    meta = _sample_catalog_meta()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=gh_json)
        if request.url.host == "api.lever.co":
            return httpx.Response(200, json=lever_json)
        if request.url.host == "api.ashbyhq.com":
            return httpx.Response(200, json=ashby_json)
        return httpx.Response(404)

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        domain_delay=0.0,
    ) as collector:
        gh_col = collector.collect("https://boards.greenhouse.io/acme/jobs/4210561007")
        assert gh_col.collection_method == "greenhouse_api"
        assert gh_col.location == "Remote (Worldwide)"
        assert (
            "- Production experience with Go, Python, PostgreSQL and Kubernetes."
            in gh_col.description_md
        )

        ext_id = str(uuid.uuid4())
        norm = normalize_enriched_job(
            job_slug=f"ext-{ext_id}",
            external_id=ext_id,
            remote_company="Acme Canonical",
            remote_title="Senior Backend Engineer",
            remote_link="https://boards.greenhouse.io/acme/jobs/4210561007",
            existing_raw_payload={"_remote": {"etapa": "guardada"}},
            collected=gh_col,
            catalog_meta=meta,
        )
        assert norm.raw_payload["collection_method"] == "greenhouse_api"
        assert norm.raw_payload["company"]["name"] == "Acme Canonical"
        assert norm.raw_payload["skills"] == ["go", "kubernetes", "postgres", "python"]
        assert norm.raw_payload["skills_principais"] == []
        assert norm.raw_payload["skills_diferenciais"] == []
        assert norm.hiring_models == ("pj",)
        assert norm.salary_info.source == "announced"
        assert norm.salary_info.currency == "USD"
        assert norm.salary_info.monthly_min == pytest.approx(7500.0)
        assert norm.salary_info.monthly_max == pytest.approx(10000.0)

        lever_col = collector.collect(
            "https://jobs.lever.co/betacorp/b7c8d9e0-1111-4222-8333-444455556666"
        )
        assert lever_col.collection_method == "lever_api"
        assert lever_col.salary_currency == "BRL"
        assert lever_col.hiring_models == ["pj"]

        ashby_col = collector.collect("https://jobs.ashbyhq.com/gammacorp/ashby-9988")
        assert ashby_col.collection_method == "ashby_api"
        assert ashby_col.work_mode == "remote"
        assert ashby_col.salary_min == pytest.approx(140000.0)


def test_jsonld_opengraph_spa_antibot_and_error_classification() -> None:
    jsonld_html = (FIXTURES_DIR / "jsonld_graph.html").read_text(encoding="utf-8")
    og_html = (
        "<html><head>"
        "<meta property='og:title' content='Backend Engineer'>"
        "<meta property='og:site_name' content='OpenCo'>"
        "</head><body><main><p>"
        + ("We build distributed cloud systems in Python and PostgreSQL with Kubernetes. " * 3)
        + "</p></main></body></html>"
    )
    spa_html = "<html><head><title>Careers</title></head><body><div id='root'></div></body></html>"
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-challenge</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/jsonld":
            return httpx.Response(200, text=jsonld_html)
        if path == "/og":
            return httpx.Response(200, text=og_html)
        if path == "/spa":
            return httpx.Response(200, text=spa_html)
        if path == "/cf":
            return httpx.Response(200, text=cf_html)
        if path == "/forbidden":
            return httpx.Response(403)
        if path == "/gone":
            return httpx.Response(410)
        if path == "/ratelimit":
            return httpx.Response(429, headers={"Retry-After": "90"})
        if path == "/unavailable":
            return httpx.Response(503)
        return httpx.Response(404)

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        domain_delay=0.0,
    ) as collector:
        jl = collector.collect("https://example.com/jsonld")
        assert jl.collection_method == "jsonld"
        assert jl.work_mode == "remote"
        assert jl.salary_currency == "USD"
        assert jl.salary_min == pytest.approx(150000.0)
        assert jl.salary_interval == "YEAR"

        og = collector.collect("https://example.com/og")
        assert og.collection_method == "opengraph"
        assert og.title == "Backend Engineer"
        assert og.company_name == "OpenCo"

        with pytest.raises(CollectorNeedsManualError):
            collector.collect("https://example.com/spa")
        with pytest.raises(CollectorNeedsManualError):
            collector.collect("https://example.com/cf")
        with pytest.raises(CollectorNeedsManualError):
            collector.collect("https://example.com/forbidden")
        with pytest.raises(CollectorTerminalError):
            collector.collect("https://example.com/gone")
        with pytest.raises(CollectorTransientError) as exc_429:
            collector.collect("https://example.com/ratelimit")
        assert exc_429.value.retry_after_seconds == pytest.approx(90.0)
        with pytest.raises(CollectorTransientError):
            collector.collect("https://example.com/unavailable")


def test_domain_delay_and_html_to_markdown_sanitization() -> None:
    sleeps: list[float] = []
    clock = StepClock()

    def sleep_and_advance(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds=seconds)

    html_doc = (
        "<html><body>"
        "<script>alert('xss')</script>"
        "<style>.hide{display:none}</style>"
        "<h1>Role\x00 Title</h1>"
        "<p>First paragraph with <b>Python</b>.</p>"
        "<ul><li>Item one</li><li>Item two</li></ul>"
        "</body></html>"
    )
    md = html_to_markdown(html_doc)
    assert "\x00" not in md
    assert "alert" not in md
    assert "display:none" not in md
    assert "# Role Title" in md
    assert "- Item one" in md

    long_html = f"<html><body><p>{'Python PostgreSQL Kubernetes ' * 10}</p></body></html>"

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=long_html)

    with HTTPExternalJobCollector(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        sleep_fn=sleep_and_advance,
        clock=clock,
        domain_delay=1.0,
    ) as collector:
        collector.collect("https://same-domain.example/job1")
        clock.advance(seconds=0.2)
        collector.collect("https://same-domain.example/job2")

    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(0.8)


def test_skills_golden_set_and_cli_override_precedence() -> None:
    golden = json.loads((FIXTURES_DIR / "skills_golden.json").read_text(encoding="utf-8"))
    meta = _sample_catalog_meta()

    for case in golden["cases"]:
        extracted = extract_tier1_skills(case["text"], meta)
        for expected in case["expected_present"]:
            assert expected in extracted, (
                f"{case['name']}: esperado {expected!r} em {extracted!r}"
            )
        for absent in case["expected_absent"]:
            assert absent not in extracted, (
                f"{case['name']}: inesperado {absent!r} em {extracted!r}"
            )

    # Verifica que --salario sobrepõe baseSalary coletado
    from ff_jobs.schemas import CollectedExternalJob

    ext_id = str(uuid.uuid4())
    collected = CollectedExternalJob(
        collection_method="jsonld",
        title="Backend",
        company_name="CollectedCo",
        location="US",
        salary_min=100000.0,
        salary_max=120000.0,
        salary_currency="USD",
        salary_interval="YEAR",
        description_md="Python and PostgreSQL role." * 10,
    )
    merged = normalize_enriched_job(
        job_slug=f"ext-{ext_id}",
        external_id=ext_id,
        remote_company="CanonicalCo",
        remote_title="Senior Backend",
        remote_link="https://example.com/1",
        existing_raw_payload={"_remote": {"etapa": "guardada"}},
        collected=collected,
        catalog_meta=meta,
        local_override="Remote - Brazil",
        modelo_override="pj",
        salario_override="R$ 22.000/mês",
        seniority_override="staff",
    )
    assert merged.raw_payload["location"] == "Remote - Brazil"
    assert merged.raw_payload["seniority"] == "staff"
    assert merged.hiring_models == ("pj",)
    assert merged.salary_info.currency == "BRL"
    assert merged.salary_info.monthly_min == pytest.approx(22000.0)


def test_validate_manual_jd_file_path_accepts_markdown_only(tmp_path: Path) -> None:
    validate_manual_jd_file_path(tmp_path / "vaga.md")
    validate_manual_jd_file_path(tmp_path / "vaga.markdown")
    validate_manual_jd_file_path(tmp_path / "VAGA.MD")

    for bad in ("vaga.txt", "vaga.pdf", "sem_extensao"):
        with pytest.raises(ValueError, match=r"\.md, \.markdown"):
            validate_manual_jd_file_path(tmp_path / bad)


def test_parse_manual_markdown_jd_and_frontmatter_precedence() -> None:
    # Markdown puro com BOM e CRLF
    plain_md = "\ufeff# Senior Backend Engineer\r\n\r\n- **Python** e PostgreSQL\r\n"
    parsed_plain = parse_manual_markdown_jd(plain_md)
    assert parsed_plain.collection_method == "manual"
    assert parsed_plain.description_md == "# Senior Backend Engineer\n\n- **Python** e PostgreSQL"
    assert parsed_plain.hiring_models == []

    # Frontmatter YAML completo com chaves extras (Obsidian/Notion) e data YAML
    fm_md = (
        "---\n"
        "title: Ignorado pelo Rebase\n"
        "company: Ignorada pelo Rebase\n"
        "local: São Paulo - SP\n"
        "modelo: clt, pj\n"
        "salario: R$ 18.000/mês\n"
        "seniority: sênior\n"
        "work_mode: hybrid\n"
        "published_at: 2026-12-20\n"
        "apply_url: https://frontmatter.example/job\n"
        "tags:\n"
        "  - backend\n"
        "created: 2026-12-28\n"
        "---\n\n"
        "## Responsabilidades\n"
        "- Construir APIs em Python, PostgreSQL e Docker.\n"
    )
    parsed_fm = parse_manual_markdown_jd(fm_md)
    assert parsed_fm.location == "São Paulo - SP"
    assert parsed_fm.hiring_models == ["clt", "pj"]
    assert parsed_fm.salary_raw == "R$ 18.000/mês"
    assert parsed_fm.seniority == "sênior"
    assert parsed_fm.work_mode == "hybrid"
    assert parsed_fm.published_at == "2026-12-20"
    assert parsed_fm.apply_url == "https://frontmatter.example/job"
    assert parsed_fm.description_md.startswith("## Responsabilidades")

    meta = _sample_catalog_meta()
    ext_id = str(uuid.uuid4())

    # Sem overrides CLI: Rebase vence company/title/apply_url; frontmatter preenche o resto
    merged_fm = normalize_enriched_job(
        job_slug=f"ext-{ext_id}",
        external_id=ext_id,
        remote_company="CanonicalCo",
        remote_title="Canonical Title",
        remote_link="https://rebase.example/job",
        existing_raw_payload={"_remote": {"etapa": "guardada"}},
        collected=parsed_fm,
        catalog_meta=meta,
    )
    assert merged_fm.company == "CanonicalCo"
    assert merged_fm.title == "Canonical Title"
    assert merged_fm.apply_url == "https://rebase.example/job"
    assert merged_fm.raw_payload["location"] == "São Paulo - SP"
    assert merged_fm.hiring_models == ("clt", "pj")
    assert merged_fm.salary_info.monthly_min == pytest.approx(18000.0)
    assert merged_fm.raw_payload["seniority"] == "sênior"

    # Overrides CLI vencem frontmatter
    merged_cli = normalize_enriched_job(
        job_slug=f"ext-{ext_id}",
        external_id=ext_id,
        remote_company="CanonicalCo",
        remote_title="Canonical Title",
        remote_link="https://rebase.example/job",
        existing_raw_payload={"_remote": {"etapa": "guardada"}},
        collected=parsed_fm,
        catalog_meta=meta,
        local_override="Remote",
        modelo_override="eor",
        salario_override="USD 9,000/month",
        seniority_override="staff",
    )
    assert merged_cli.raw_payload["location"] == "Remote"
    assert merged_cli.hiring_models == ("eor",)
    assert merged_cli.salary_info.currency == "USD"
    assert merged_cli.salary_info.monthly_min == pytest.approx(9000.0)
    assert merged_cli.raw_payload["seniority"] == "staff"

    # Frontmatter YAML malformado -> ValueError
    with pytest.raises(ValueError, match="Frontmatter YAML inválido"):
        parse_manual_markdown_jd("---\nlocal: [unclosed\n---\n\nDescrição.")

    # Frontmatter com corpo vazio -> ValueError
    with pytest.raises(ValueError, match="Descrição manual vazia"):
        parse_manual_markdown_jd("---\nlocal: Remote\n---\n   \n")

    # Linha inicial '---' sem fechamento -> tratada como corpo Markdown comum
    hr_only = "---\n# Vaga sem frontmatter\nExperiência com Python e Docker."
    parsed_hr = parse_manual_markdown_jd(hr_only)
    assert parsed_hr.description_md == hr_only


def test_extract_tier1_skills_markdown_normalization() -> None:
    base_meta = _sample_catalog_meta()
    meta = CatalogMeta(
        skill_slugs=base_meta.skill_slugs | {"ruby"},
        nivel_slugs=base_meta.nivel_slugs,
        modelo_slugs=base_meta.modelo_slugs,
        por_pagina_padrao=base_meta.por_pagina_padrao,
        por_pagina_max=base_meta.por_pagina_max,
        raw=base_meta.raw,
        skill_synonyms=base_meta.skill_synonyms,
    )
    md_text = (
        "<!-- Rust should be ignored inside HTML comments -->\n"
        "Stack: _Python_, __Docker__, _Go_, **Kubernetes**, `PostgreSQL`.\n"
        "Infra em [AWS](https://example.com/ruby-on-rails) para o time `my_go_service`.\n"
    )
    extracted = extract_tier1_skills(md_text, meta)
    for expected in ("python", "docker", "go", "kubernetes", "postgres", "aws"):
        assert expected in extracted
    assert "ruby" not in extracted
    assert "rust" not in extracted

    # Contexto de 'go' em snake_case isolado não deve disparar falso positivo
    assert "go" not in extract_tier1_skills("Manutenção de `my_go_service` em produção.", meta)
    # Blacklist contextual deve continuar funcionando através de ênfase Markdown
    assert "go" not in extract_tier1_skills("Ready to **Go** to production with Java.", meta)
