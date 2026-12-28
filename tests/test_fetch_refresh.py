"""Oráculo `httpx.MockTransport` para `ff-jobs fetch --refresh` (Fase 4)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.rebase import RebaseClient

FIXED_NOW = datetime(2026, 12, 26, 23, 0, 0, tzinfo=UTC)


def test_fetch_refresh_selective_update_non_regression_and_rate_limit(tmp_path: Path) -> None:
    db_file = tmp_path / "jobs.db"
    filters_file = tmp_path / "filters.yaml"
    filters_file.write_text("target_stack: []\nmin_must_have_score: 0.60\n", encoding="utf-8")

    repo = JobRepository(db_file)

    # 1. NEW existente que terá payload, apply_url e salário atualizados
    repo.upsert_new_job(
        slug="new-to-refresh",
        company="Acme",
        title="Backend Engineer",
        apply_url="https://acme.test/old",
        salary="R$ 15.000",
        raw_payload={"slug": "new-to-refresh", "description": "Old desc"},
    )

    # 2. READY_TO_APPLY existente cujo conteúdo mudou (CV DEVE permanecer intacto)
    repo.upsert_new_job(
        slug="ready-content-changed",
        company="Beta",
        title="Senior Python",
        apply_url="https://beta.test/apply",
        salary="R$ 20.000",
        raw_payload={"slug": "ready-content-changed", "description": "Python v1"},
    )
    repo.mark_ready_to_apply(
        "ready-content-changed",
        match_score=0.92,
        tex_path="output/ready-content-changed/cv.tex",
        pdf_path="output/ready-content-changed/cv.pdf",
        sha256="a" * 64,
    )

    # 3. READY_TO_APPLY que foi encerrada remotamente (marca remote_closed, preserva CV/status)
    repo.upsert_new_job(
        slug="ready-closed-remote",
        company="Gamma",
        title="Staff Go",
        apply_url="https://gamma.test/apply",
    )
    repo.mark_ready_to_apply(
        "ready-closed-remote",
        match_score=0.88,
        tex_path="output/ready-closed-remote/cv.tex",
        pdf_path="output/ready-closed-remote/cv.pdf",
        sha256="b" * 64,
    )

    # 4. APPLIED que JAMAIS pode ser rebaixada ou descartada
    repo.upsert_new_job(
        slug="applied-protected",
        company="Delta",
        title="Principal Eng",
        apply_url="https://delta.test/apply",
        raw_payload={"slug": "applied-protected", "description": "Original applied"},
    )
    repo.mark_applied("applied-protected", allow_from_new=True)

    # 5. Descartada manualmente que JAMAIS pode ser sobrescrita por remote_closed
    repo.upsert_new_job(
        slug="manual-protected",
        company="Epsilon",
        title="Dev",
        apply_url="https://eps.test/apply",
    )
    repo.mark_dismissed(
        "manual-protected",
        reason="Não quero presencial",
        dismiss_source="manual",
        dismiss_reason_code="manual",
    )

    sleep_calls: list[float] = []
    agent_page_calls: list[int] = []
    page1_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal page1_attempts
        if request.url.path == "/api/v1/eu/vagas":
            return httpx.Response(
                200,
                headers={"X-RateLimit-Remaining": "50"},
                json={
                    "data": [
                        {
                            "slug": "ready-closed-remote",
                            "etapa": "encerrada",
                            "oculta": False,
                            "fechada": True,
                            "vaga": {"slug": "ready-closed-remote"},
                        },
                        {
                            "slug": "manual-protected",
                            "etapa": "encerrada",
                            "oculta": True,
                            "fechada": True,
                            "vaga": {"slug": "manual-protected"},
                        },
                        {
                            "slug": "applied-protected",
                            "etapa": "encerrada",
                            "oculta": True,
                            "fechada": True,
                            "vaga": {"slug": "applied-protected"},
                        },
                    ]
                },
            )

        if request.url.path == "/api/v1/eu/externas":
            return httpx.Response(200, headers={"X-RateLimit-Remaining": "50"}, json={"data": []})

        if request.url.path == "/api/v1/agent/jobs":
            pagina = int(request.url.params.get("pagina", "1"))
            agent_page_calls.append(pagina)
            if pagina == 1:
                page1_attempts += 1
                if page1_attempts == 1:
                    # Simula 429 com Retry-After respeitado
                    return httpx.Response(
                        429,
                        headers={"Retry-After": "2"},
                        json={"error": {"code": "rate_limited", "message": "Too many requests"}},
                    )
                return httpx.Response(
                    200,
                    headers={
                        # Throttling proativo (remaining <= 2)
                        "X-RateLimit-Remaining": "1",
                        "X-RateLimit-Reset": "4",
                    },
                    json={
                        "data": [
                            {
                                "slug": "new-to-refresh",
                                "company": "Acme",
                                "title": "Senior Backend Engineer",
                                "apply_url": "https://acme.test/new-url",
                                "salary": "R$ 18.000 - R$ 22.000",
                                "hiring_models": ["pj"],
                                "description": "Updated description with Go and Kafka",
                            },
                            {
                                "slug": "ready-content-changed",
                                "company": "Beta",
                                "title": "Senior Python",
                                "apply_url": "https://beta.test/apply",
                                "salary": "R$ 25.000",
                                "description": "Python v2 with Kubernetes",
                            },
                            {
                                "slug": "applied-protected",
                                "company": "Delta Renamed",
                                "title": "Changed Title",
                                "apply_url": "https://delta.test/changed",
                                "description": "Changed desc",
                            },
                        ],
                        "meta": {"pagina": 1, "paginas": 3, "por_pagina": 20, "total": 30},
                    },
                )
            if pagina == 2:
                return httpx.Response(
                    200,
                    headers={"X-RateLimit-Remaining": "40"},
                    json={
                        "data": [
                            {
                                "slug": "brand-new-page2",
                                "company": "Zeta",
                                "title": "Platform Eng",
                                "apply_url": "https://zeta.test/1",
                                "description": "Docker and AWS",
                            }
                        ],
                        "meta": {"pagina": 2, "paginas": 3, "por_pagina": 20, "total": 30},
                    },
                )
        raise AssertionError(f"Rota/página inesperada: {request.url}")

    cli_app = create_app(
        rebase_factory=lambda: RebaseClient(
            api_token="rbj_test",
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_calls.append,
            clock_fn=lambda: FIXED_NOW,
        )
    )

    res = CliRunner().invoke(
        cli_app,
        ["fetch", "--refresh", "--refresh-max-pages", "2"],
        env={
            "COLUMNS": "240",
            "FF_JOBS_DB_PATH": str(db_file),
            "FF_JOBS_FILTERS_CONFIG": str(filters_file),
        },
    )
    assert res.exit_code == 0, res.output
    assert "Coleta (--refresh) concluída" in res.output
    assert "ready-content-changed" in res.output

    # Rate limit: retry 429 (2.0s) + throttling proativo (4.0s) e limite --refresh-max-pages=2
    assert 2.0 in sleep_calls
    assert 4.0 in sleep_calls
    assert agent_page_calls == [1, 1, 2]

    # 1. NEW atualizada seletivamente
    refreshed = repo.get_job("new-to-refresh")
    assert refreshed is not None
    assert refreshed.status == JobStatus.NEW
    assert refreshed.title == "Senior Backend Engineer"
    assert refreshed.apply_url == "https://acme.test/new-url"
    assert refreshed.salary == "R$ 18.000 - R$ 22.000"
    assert refreshed.raw_payload.get("description") == "Updated description with Go and Kafka"

    # 2. READY_TO_APPLY com conteúdo alterado: sinalizada, mas CV e status intactos!
    ready_changed = repo.get_job("ready-content-changed")
    assert ready_changed is not None
    assert ready_changed.status == JobStatus.READY_TO_APPLY
    assert ready_changed.cv_pdf_path == "output/ready-content-changed/cv.pdf"
    assert ready_changed.cv_sha256 == "a" * 64
    assert ready_changed.salary == "R$ 25.000"
    assert ready_changed.raw_payload.get("description") == "Python v2 with Kubernetes"

    # 3. READY_TO_APPLY encerrada remotamente: marcada remote_closed, mas CV/status preservados!
    ready_closed = repo.get_job("ready-closed-remote")
    assert ready_closed is not None
    assert ready_closed.status == JobStatus.READY_TO_APPLY
    assert ready_closed.dismissed is True
    assert ready_closed.dismiss_source == "remote"
    assert ready_closed.dismiss_reason_code == "remote_closed"
    assert ready_closed.cv_pdf_path == "output/ready-closed-remote/cv.pdf"
    assert ready_closed.cv_sha256 == "b" * 64

    # 4. APPLIED absolutamente preservada
    applied = repo.get_job("applied-protected")
    assert applied is not None
    assert applied.status == JobStatus.APPLIED
    assert applied.dismissed is False
    assert applied.company == "Delta"
    assert applied.raw_payload.get("description") == "Original applied"

    # 5. manual absolutamente preservada
    manual = repo.get_job("manual-protected")
    assert manual is not None
    assert manual.dismissed is True
    assert manual.dismiss_source == "manual"
    assert manual.dismiss_reason_code == "manual"

    # 6. Nova vaga da página 2 inserida
    new_p2 = repo.get_job("brand-new-page2")
    assert new_p2 is not None and new_p2.status == JobStatus.NEW
