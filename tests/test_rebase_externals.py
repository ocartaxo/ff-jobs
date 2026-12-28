"""Testes offline para endpoints de externas e cache TTL de `/meta` em `rebase.py`."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from ff_jobs.rebase import (
    RebaseClient,
    RebaseConflictError,
    RebaseForbiddenError,
    RebaseInCatalogError,
    RebaseInvalidParamsError,
    RebaseMethodNotAllowedError,
    RebaseNotFoundError,
    RebaseRateLimitError,
    RebaseUnauthorizedError,
    load_or_refresh_meta_cache,
)
from ff_jobs.schemas import ExternalJobUpsertPayload


class AdjustableClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)

    def advance(self, **kwargs: int) -> None:
        self.now += timedelta(**kwargs)

    def __call__(self) -> datetime:
        return self.now


def _sample_meta_response() -> dict[str, Any]:
    return {
        "data": {
            "skills": [
                {"slug": "python", "label": "Python", "total": 100},
                {"slug": "go", "label": "Go", "synonyms": ["Golang"], "total": 50},
                {"slug": "postgres", "label": "PostgreSQL", "total": 90},
                {"slug": "kubernetes", "label": "Kubernetes", "total": 70},
            ],
            "niveis": [{"slug": "senior", "label": "Sênior"}],
            "modelos": [{"slug": "pj", "label": "PJ"}],
            "limites": {"por_pagina_padrao": 20, "por_pagina_max": 50},
        }
    }


def test_get_and_upsert_external_job_with_exclude_unset_and_null_clearing() -> None:
    ext_id = str(uuid.uuid4())
    captured_requests: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured_requests.append((request.method, request.url.path, body))
        if request.method == "PUT" and request.url.path == f"/api/v1/eu/externas/{ext_id}":
            assert body is not None
            assert "versao_do_cv" not in body
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": ext_id,
                        "empresa": "Acme",
                        "cargo": "Senior Go Engineer",
                        "link": body.get("link"),
                        "etapa": body.get("etapa", "guardada"),
                        "url_da_ficha": f"https://rebasedev.com.br/jobs/minhas/externas/{ext_id}",
                    },
                    "meta": {"ignored_params": [{"param": "campo_x"}]},
                },
            )
        if request.method == "GET" and request.url.path == f"/api/v1/eu/externas/{ext_id}":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": ext_id,
                        "empresa": "Acme",
                        "cargo": "Senior Go Engineer",
                        "link": None,
                        "etapa": "processo",
                    }
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    with RebaseClient(api_token="rbj_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RebaseInvalidParamsError, match="UUID"):
            client.get_external_job("not-a-uuid")
        with pytest.raises(RebaseInvalidParamsError, match="versão 4"):
            client.upsert_external_job(str(uuid.uuid1()), {"link": "https://a.com"})

        payload = ExternalJobUpsertPayload(
            empresa="Acme",
            cargo="Senior Go Engineer",
            link=None,
            prazo=None,
            etapa="processo",
        )
        created = client.upsert_external_job(ext_id, payload)
        assert created.id == ext_id
        assert client.last_response_status == 201
        assert client.last_ignored_params == ({"param": "campo_x"},)

        fetched = client.get_external_job(ext_id)
        assert fetched.etapa == "processo"

        with pytest.raises(RebaseNotFoundError):
            client.get_external_job(str(uuid.uuid4()))

    put_body = captured_requests[0][2]
    assert put_body == {
        "empresa": "Acme",
        "cargo": "Senior Go Engineer",
        "link": None,
        "prazo": None,
        "etapa": "processo",
    }


@pytest.mark.parametrize(
    ("status_code", "body", "exc_type", "expected_slug"),
    [
        (
            401,
            {"error": {"code": "unauthorized", "message": "bad token"}},
            RebaseUnauthorizedError,
            None,
        ),
        (403, {"error": {"code": "forbidden", "message": "no aceite"}}, RebaseForbiddenError, None),
        (
            405,
            {"error": {"code": "method_not_allowed", "message": "nope"}},
            RebaseMethodNotAllowedError,
            None,
        ),
        (
            409,
            {
                "error": {
                    "code": "in_catalog",
                    "message": "Link já cadastrado no catálogo",
                    "meta": {"slug": "senior-go-acme"},
                }
            },
            RebaseInCatalogError,
            "senior-go-acme",
        ),
        (
            409,
            {
                "error": {
                    "code": "in_catalog",
                    "message": "Disponível em https://rebasedev.com.br/jobs/staff-py-123.",
                }
            },
            RebaseInCatalogError,
            "staff-py-123",
        ),
        (
            409,
            {"error": {"code": "conflict", "message": "Limite de 500 vagas externas atingido"}},
            RebaseConflictError,
            None,
        ),
        (
            422,
            {
                "error": {"code": "invalid_params", "message": "Informe empresa e cargo"},
                "meta": {"ignored_params": [{"param": "desconhecido"}]},
            },
            RebaseInvalidParamsError,
            None,
        ),
    ],
)
def test_external_http_error_mapping(
    status_code: int,
    body: dict[str, Any],
    exc_type: type[Exception],
    expected_slug: str | None,
) -> None:
    ext_id = str(uuid.uuid4())

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    with RebaseClient(api_token="rbj_test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(exc_type) as exc_info:
            client.upsert_external_job(ext_id, {"link": "https://jobs.acme.com/1"})

        if isinstance(exc_info.value, RebaseInCatalogError):
            assert exc_info.value.catalog_slug == expected_slug


def test_get_external_jobs_pagination_and_429_retry_after() -> None:
    sleeps: list[float] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"code": "rate_limited", "message": "slow down"}},
            )
        pagina = int(request.url.params.get("pagina", "1"))
        return httpx.Response(
            200,
            json={
                "data": [{"id": str(uuid.uuid4()), "empresa": f"Co{pagina}", "cargo": "Dev"}],
                "meta": {"pagina": pagina, "paginas": 2},
            },
        )

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    ) as client:
        items = client.get_external_jobs()

    assert len(items) == 2
    assert sleeps == [pytest.approx(3.0)]

    # Esgotando retries 429 levanta RebaseRateLimitError
    def always_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "2"}, json={"message": "limit"})

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(always_429),
        sleep_fn=lambda _: None,
        max_retries_429=1,
    ) as client:
        with pytest.raises(RebaseRateLimitError):
            client.get_external_jobs()


def test_meta_cache_ttl_atomic_write_refresh_and_graceful_fallback(tmp_path: Path) -> None:
    clock = AdjustableClock()
    cache_file = tmp_path / "data" / "meta_cache.json"
    network_calls = 0
    should_fail = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        if should_fail:
            return httpx.Response(503, json={"message": "temporarily unavailable"})
        return httpx.Response(200, json=_sample_meta_response())

    def factory() -> RebaseClient:
        return RebaseClient(
            require_token=False,
            transport=httpx.MockTransport(handler),
        )

    # 1. Cache miss -> busca na rede e grava atomically
    meta1, warns1 = load_or_refresh_meta_cache(
        cache_path=cache_file,
        ttl_seconds=3600,
        rebase_factory=factory,
        clock=clock,
    )
    assert warns1 == []
    assert network_calls == 1
    assert "postgres" in meta1.skill_slugs
    assert meta1.skill_synonyms["go"] == ("Go", "Golang")
    assert cache_file.is_file()

    # 2. Cache hit dentro do TTL -> 0 chamadas de rede
    clock.advance(minutes=30)
    meta2, warns2 = load_or_refresh_meta_cache(
        cache_path=cache_file,
        ttl_seconds=3600,
        rebase_factory=factory,
        clock=clock,
    )
    assert warns2 == []
    assert network_calls == 1
    assert meta2.skill_slugs == meta1.skill_slugs

    # 3. Expirado + falha de rede -> fallback gracioso para cache expirado com aviso
    clock.advance(minutes=45)
    should_fail = True
    meta3, warns3 = load_or_refresh_meta_cache(
        cache_path=cache_file,
        ttl_seconds=3600,
        rebase_factory=factory,
        clock=clock,
    )
    assert network_calls == 2
    assert len(warns3) == 1
    assert "cache expirado" in warns3[0]
    assert meta3.skill_slugs == meta1.skill_slugs

    # 4. --refresh-meta força atualização quando rede volta
    should_fail = False
    meta4, warns4 = load_or_refresh_meta_cache(
        cache_path=cache_file,
        ttl_seconds=3600,
        force_refresh=True,
        rebase_factory=factory,
        clock=clock,
    )
    assert warns4 == []
    assert network_calls == 3
    assert "kubernetes" in meta4.skill_slugs
