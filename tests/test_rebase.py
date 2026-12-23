"""Testes automatizados do cliente REST do Rebase Jobs (`src/ff_jobs/rebase.py`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from ff_jobs.rebase import (
    RebaseClient,
    RebaseForbiddenError,
    RebaseInvalidParamsError,
    RebaseRateLimitError,
    RebaseUnauthorizedError,
)

FIXED_NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)


def _sample_meta_payload() -> dict[str, Any]:
    return {
        "data": {
            "catalogo": {"vagas": 595, "empresas": 185},
            "recorte": ["vaga remota"],
            "skills": [
                {"slug": "python", "total": 200, "label": "Python", "categoria": "linguagens"},
                {"slug": "go", "total": 80, "label": "Go", "categoria": "linguagens"},
                {"slug": "postgres", "total": 130, "label": "Postgres", "categoria": "bancos"},
                {"slug": "kafka", "total": 40, "label": "Kafka", "categoria": "bancos"},
                {"slug": "docker", "total": 95, "label": "Docker", "categoria": "cloud-infra"},
                {"slug": "aws", "total": 190, "label": "AWS", "categoria": "cloud-infra"},
                {"slug": "redis", "total": 50, "label": "Redis", "categoria": "bancos"},
                {
                    "slug": "kubernetes",
                    "total": 85,
                    "label": "Kubernetes",
                    "categoria": "cloud-infra",
                },
                {
                    "slug": "microservices",
                    "total": 46,
                    "label": "Microsserviços",
                    "categoria": "back-end",
                },
                {
                    "slug": "distributed-systems",
                    "total": 65,
                    "label": "Sistemas distribuídos",
                    "categoria": "back-end",
                },
                {"slug": "rust", "total": 20, "label": "Rust", "categoria": "linguagens"},
            ],
            "categorias": [],
            "niveis": [
                {"slug": "senior", "label": "sênior", "total": 222},
                {"slug": "staff", "label": "staff", "total": 67},
            ],
            "modelos": [
                {"slug": "pj", "label": "PJ", "total": 99},
                {"slug": "eor", "label": "EOR", "total": 3},
            ],
            "limites": {"por_pagina_max": 50, "por_pagina_padrao": 20},
        }
    }


def test_missing_token_raises_unauthorized_with_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REBASE_API_TOKEN", raising=False)
    with pytest.raises(RebaseUnauthorizedError, match="/jobs/perfil/agentes"):
        RebaseClient()


def test_fetch_agent_jobs_pagination_meta_cache_and_empty_param_omission() -> None:
    seen_requests: list[httpx.Request] = []
    meta_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal meta_calls
        seen_requests.append(request)
        assert request.headers["Authorization"] == "Bearer rbj_test_token"

        if request.url.path == "/api/v1/meta":
            meta_calls += 1
            return httpx.Response(200, json=_sample_meta_payload())

        if request.url.path == "/api/v1/agent/jobs":
            pagina = int(request.url.params.get("pagina", "1"))
            return httpx.Response(
                200,
                headers={
                    "X-RateLimit-Remaining": "55",
                    "X-RateLimit-Reset": "2026-12-23T12:01:00Z",
                },
                json={
                    "data": [
                        {
                            "slug": f"senior-python-{pagina}",
                            "title": f"Senior Python Engineer #{pagina}",
                            "company": {"name": "Acme", "slug": "acme"},
                            "apply_url": f"https://jobs.acme.com/{pagina}",
                            "url": f"https://rebasedev.com.br/jobs/senior-python-{pagina}",
                            "description": "Python, Postgres, AWS",
                        }
                    ],
                    "meta": {
                        "total": 2,
                        "pagina": pagina,
                        "paginas": 2,
                        "por_pagina": 1,
                    },
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    with RebaseClient(
        api_token="rbj_test_token",
        transport=httpx.MockTransport(handler),
        clock_fn=lambda: FIXED_NOW,
    ) as client:
        filters = {
            "target_stack": ["python", "postgres"],
            "skills_modo": "ou",
            "nivel": ["senior"],
            "modelo": [],
            "q": "   ",
            "empresa": None,
            "onde": "",
        }
        page1 = client.fetch_agent_jobs(filters, page=1)
        page2 = client.fetch_agent_jobs(filters, page=2)

    assert meta_calls == 1  # /api/v1/meta cacheado na instância
    assert page1.has_next is True
    assert page1.jobs[0]["slug"] == "senior-python-1"
    assert page2.has_next is False
    assert page2.jobs[0]["slug"] == "senior-python-2"

    jobs_req = seen_requests[1]
    assert jobs_req.url.params.get("esconder_ocultas") == "true"
    assert jobs_req.url.params.get_list("skill") == ["python", "postgres"]
    assert jobs_req.url.params.get_list("nivel") == ["senior"]
    assert jobs_req.url.params.get("pagina") == "1"
    # Parâmetros vazios ou nulos omitidos da query string
    for omitted in ("q", "empresa", "onde", "modelo", "minhas_skills"):
        assert omitted not in jobs_req.url.params


def test_skill_ceiling_of_10_and_invalid_slug_validation_before_jobs_request() -> None:
    jobs_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal jobs_called
        if request.url.path == "/api/v1/agent/jobs":
            jobs_called = True
        return httpx.Response(200, json=_sample_meta_payload())

    with RebaseClient(
        api_token="rbj_test_token",
        transport=httpx.MockTransport(handler),
    ) as client:
        eleven_skills = [
            "python",
            "go",
            "postgres",
            "kafka",
            "docker",
            "aws",
            "redis",
            "kubernetes",
            "microservices",
            "distributed-systems",
            "rust",
        ]
        with pytest.raises(RebaseInvalidParamsError, match="máximo 10"):
            client.fetch_agent_jobs({"skill": eleven_skills})

        with pytest.raises(RebaseInvalidParamsError, match="fastapi-inexistente"):
            client.fetch_agent_jobs({"skill": ["python", "fastapi-inexistente"]})

    assert jobs_called is False


@pytest.mark.parametrize(
    ("status_code", "payload", "exc_type", "expected_text"),
    [
        (
            401,
            {"error": {"code": "unauthorized", "message": "Token revogado."}},
            RebaseUnauthorizedError,
            "/jobs/perfil/agentes",
        ),
        (
            403,
            {"error": {"code": "forbidden", "message": "Conta sem acesso à API."}},
            RebaseForbiddenError,
            "/jobs/perfil/aceite",
        ),
        (
            422,
            {
                "error": {"code": "invalid_params", "message": "Parâmetro desconhecido."},
                "meta": {"ignored_params": [{"param": "page", "did_you_mean": "pagina"}]},
            },
            RebaseInvalidParamsError,
            "ignored_params",
        ),
    ],
)
def test_explicit_http_errors_401_403_422(
    status_code: int,
    payload: dict[str, Any],
    exc_type: type[Exception],
    expected_text: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(exc_type, match=expected_text) as exc_info:
            client.get_tracked_jobs()

        if isinstance(exc_info.value, RebaseInvalidParamsError):
            assert exc_info.value.ignored_params == (
                {"param": "page", "did_you_mean": "pagina"},
            )


def test_rate_limit_proactive_slowdown_and_429_retry_after() -> None:
    sleeps: list[float] = []
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "4"},
                json={"error": {"code": "rate_limited", "message": "Aguarde 4s"}},
            )
        return httpx.Response(
            200,
            headers={
                "X-RateLimit-Remaining": "2",
                "X-RateLimit-Reset": "2026-12-23T12:00:10Z",
            },
            json={
                "data": [
                    {
                        "slug": "vaga-aplicada-1",
                        "etapa": "processo",
                        "externa": False,
                        "oculta": False,
                        "fechada": False,
                        "url_da_ficha": "https://rebasedev.com.br/jobs/eu/vagas/vaga-aplicada-1",
                        "vaga": {"title": "Staff Backend"},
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

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
        clock_fn=lambda: FIXED_NOW,
    ) as client:
        tracked = client.get_tracked_jobs()

    assert attempts == 2
    assert len(tracked) == 1
    assert tracked[0].slug == "vaga-aplicada-1"
    assert tracked[0].is_already_applied is True
    # 1º sleep = Retry-After (4.0s); 2º sleep = desaceleração proativa (10s / 2 restantes = 5.0s)
    assert sleeps == [pytest.approx(4.0), pytest.approx(5.0)]


def test_429_exhausting_retries_raises_typed_rate_limit_error() -> None:
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "120"},
            json={"error": {"code": "rate_limited", "message": "Muitas requisições"}},
        )

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
        clock_fn=lambda: FIXED_NOW,
        max_retries_429=2,
        max_backoff_seconds=15.0,
    ) as client:
        with pytest.raises(RebaseRateLimitError) as exc_info:
            client.get_meta()

    # Backoff limitado por max_backoff_seconds (15.0s) mesmo com Retry-After=120
    assert sleeps == [pytest.approx(15.0), pytest.approx(15.0)]
    assert exc_info.value.retry_after == pytest.approx(15.0)


def test_mark_job_applied_and_hide_job_never_serialize_versao_do_cv() -> None:
    captured_bodies: list[dict[str, Any]] = []
    captured_paths: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_paths.append((request.method, request.url.path))
        if request.content:
            raw_text = request.content.decode("utf-8")
            assert "versao_do_cv" not in raw_text
            captured_bodies.append(json.loads(raw_text))
        return httpx.Response(200, json={"data": {"slug": "backend-go-1", "ok": True}})

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
    ) as client:
        applied_res = client.mark_job_applied(
            slug="backend-go-1",
            nota="Match 0.92 | cv_sha256=deadbeef",
            proximo_passo="Aguardar triagem",
            prazo="2026-12-30",
        )
        # Verifica defesa em profundidade também na camada interna _request_json
        client._request_json(
            "PUT",
            "/api/v1/eu/vagas/backend-go-1",
            json_body={"etapa": "aplicada", "vez": "empresa", "versao_do_cv": "v1"},
        )
        hidden_res = client.hide_job("backend-go-1")

    assert applied_res == {"slug": "backend-go-1", "ok": True}
    assert hidden_res == {"slug": "backend-go-1", "ok": True}
    assert captured_paths == [
        ("PUT", "/api/v1/eu/vagas/backend-go-1"),
        ("PUT", "/api/v1/eu/vagas/backend-go-1"),
        ("PUT", "/api/v1/eu/ocultas/backend-go-1"),
    ]
    assert captured_bodies[0] == {
        "etapa": "aplicada",
        "vez": "empresa",
        "nota": "Match 0.92 | cv_sha256=deadbeef",
        "proximo_passo": "Aguardar triagem",
        "prazo": "2026-12-30",
    }
    assert "versao_do_cv" not in captured_bodies[0]
    assert "versao_do_cv" not in captured_bodies[1]
