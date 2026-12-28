"""Cliente REST tipado para a API v1 do Rebase Jobs (`https://rebasedev.com.br`)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import httpx

from ff_jobs.schemas import (
    EmailCategory,
    ExternalJobRemote,
    ExternalJobUpsertPayload,
    validate_uuid4,
)

DEFAULT_BASE_URL: Final[str] = "https://rebasedev.com.br"
REBASE_TOKEN_ENV_VAR: Final[str] = "REBASE_API_TOKEN"
DEFAULT_META_CACHE_PATH: Final[Path] = Path("data/meta_cache.json")
DEFAULT_META_CACHE_TTL_SECONDS: Final[int] = 86400
META_CACHE_PATH_ENV_VAR: Final[str] = "FF_JOBS_META_CACHE_PATH"
META_CACHE_TTL_ENV_VAR: Final[str] = "FF_JOBS_META_CACHE_TTL_SECONDS"
MAX_SKILLS_PER_QUERY: Final[int] = 10
PROACTIVE_RATELIMIT_THRESHOLD: Final[int] = 2
APPLIED_REMOTE_STAGES: Final[frozenset[str]] = frozenset({"aplicada", "processo", "oferta"})
ALLOWED_REMOTE_STAGES: Final[frozenset[str]] = frozenset(
    {"guardada", "aplicada", "processo", "oferta", "encerrada"}
)
CATEGORY_TO_REBASE_STAGE: Final[dict[EmailCategory, str]] = {
    EmailCategory.ASSESSMENT: "processo",
    EmailCategory.INTERVIEW: "processo",
    EmailCategory.OFFER: "oferta",
    EmailCategory.REJECTION: "encerrada",
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RebaseError(Exception):
    """Exceção base para erros de comunicação ou validação com o Rebase Jobs."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class RebaseUnauthorizedError(RebaseError):
    """Erro 401 ou token ausente/inválido (`REBASE_API_TOKEN`)."""


class RebaseForbiddenError(RebaseError):
    """Erro 403 — conta sem acesso liberado / falta de aceite de comunicações."""


class RebaseNotFoundError(RebaseError):
    """Erro 404 — recurso ou vaga não encontrada."""


class RebaseInvalidParamsError(RebaseError):
    """Erro 422 (`invalid_params`) ou validação local de parâmetros antes da requisição."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 422,
        error_code: str | None = "invalid_params",
        ignored_params: Sequence[Any] = (),
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code)
        self.ignored_params: tuple[Any, ...] = tuple(ignored_params)


class RebaseRateLimitError(RebaseError):
    """Erro 429 (`rate_limited`) após esgotar tentativas de retry com `Retry-After`."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, status_code=429, error_code="rate_limited")
        self.retry_after = retry_after


class RebaseAPIError(RebaseError):
    """Outros erros HTTP retornados pela API do Rebase Jobs."""


class RebaseInCatalogError(RebaseError):
    """Erro 409 (`in_catalog`): link já existe no catálogo público do Rebase Jobs."""

    def __init__(
        self,
        message: str,
        *,
        catalog_slug: str | None = None,
        status_code: int | None = 409,
        error_code: str | None = "in_catalog",
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code)
        self.catalog_slug = catalog_slug


class RebaseConflictError(RebaseError):
    """Erro 409 (`conflict`): link externo duplicado ou teto de 500/200 vagas externas."""


class RebaseMethodNotAllowedError(RebaseError):
    """Erro 405 (`method_not_allowed`)."""


@dataclass(frozen=True, slots=True)
class CatalogMeta:
    """Metadados oficiais do catálogo retornados por `GET /api/v1/meta`."""

    skill_slugs: frozenset[str]
    nivel_slugs: frozenset[str]
    modelo_slugs: frozenset[str]
    por_pagina_padrao: int
    por_pagina_max: int
    raw: dict[str, Any]
    skill_synonyms: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AgentJobFilters:
    """Filtros tipados para `GET /api/v1/agent/jobs`."""

    skills: tuple[str, ...] = ()
    skills_modo: str | None = None
    nivel: tuple[str, ...] = ()
    modelo: tuple[str, ...] = ()
    q: str | None = None
    onde: str | None = None
    empresa: str | None = None
    minhas_skills: bool | None = None
    por_pagina: int | None = None
    formato: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> AgentJobFilters:
        raw_skills = raw.get("skill")
        if raw_skills is None:
            raw_skills = raw.get("skills")
        if raw_skills is None:
            raw_skills = raw.get("target_stack", ())

        return cls(
            skills=_normalize_str_tuple(raw_skills),
            skills_modo=_clean_optional_str(raw.get("skills_modo")),
            nivel=_normalize_str_tuple(raw.get("nivel", ())),
            modelo=_normalize_str_tuple(raw.get("modelo", ())),
            q=_clean_optional_str(raw.get("q")),
            onde=_clean_optional_str(raw.get("onde")),
            empresa=_clean_optional_str(raw.get("empresa")),
            minhas_skills=bool(raw["minhas_skills"]) if raw.get("minhas_skills") else None,
            por_pagina=int(raw["por_pagina"]) if raw.get("por_pagina") is not None else None,
            formato=_clean_optional_str(raw.get("formato")),
        )


@dataclass(frozen=True, slots=True)
class AgentJobsPage:
    """Página retornada por `GET /api/v1/agent/jobs`."""

    jobs: tuple[dict[str, Any], ...]
    page: int
    total_pages: int
    per_page: int
    total: int
    ignored_params: tuple[dict[str, Any], ...]
    raw_meta: dict[str, Any]

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages


@dataclass(frozen=True, slots=True)
class TrackedJob:
    """Item da lista pessoal retornado por `GET /api/v1/eu/vagas`."""

    slug: str
    etapa: str
    externa: bool
    oculta: bool
    fechada: bool
    url_da_ficha: str
    vaga: dict[str, Any]
    raw: dict[str, Any]

    @property
    def is_already_applied(self) -> bool:
        return self.etapa in APPLIED_REMOTE_STAGES


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _normalize_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        return (stripped,) if stripped else ()
    if isinstance(value, Sequence):
        items: list[str] = []
        for item in value:
            if item is None:
                continue
            cleaned = str(item).strip()
            if cleaned:
                items.append(cleaned)
        return tuple(items)
    raise RebaseInvalidParamsError(f"Lista de parâmetros inválida: {value!r}")


def _build_clean_query_params(raw_params: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Converte parâmetros omitindo valores nulos, strings vazias e coleções vazias."""
    pairs: list[tuple[str, str]] = []
    for key, value in raw_params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        elif isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                pairs.append((key, cleaned))
        elif isinstance(value, int | float):
            pairs.append((key, str(value)))
        elif isinstance(value, Sequence):
            for elem in value:
                if elem is None:
                    continue
                cleaned_elem = str(elem).strip()
                if cleaned_elem:
                    pairs.append((key, cleaned_elem))
    return pairs


def _parse_reset_seconds(reset_header: str | None, now: datetime) -> float | None:
    """Converte `X-RateLimit-Reset` (ISO-8601, epoch UNIX ou delta em segundos) para espera."""
    if not reset_header:
        return None
    raw = reset_header.strip()
    if not raw:
        return None

    try:
        numeric = float(raw)
    except ValueError:
        numeric = None

    if numeric is not None:
        if numeric > 1_000_000_000:
            return max(0.0, numeric - now.timestamp())
        return max(0.0, numeric)

    try:
        iso_normalized = raw.replace("Z", "+00:00") if raw.endswith("Z") else raw
        parsed_dt = datetime.fromisoformat(iso_normalized)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        return max(0.0, (parsed_dt - now).total_seconds())
    except ValueError:
        return None


def _parse_retry_after_seconds(retry_after_header: str | None, now: datetime) -> float | None:
    """Converte header `Retry-After` (segundos inteiros/float ou data HTTP) para segundos."""
    if not retry_after_header:
        return None
    raw = retry_after_header.strip()
    if not raw:
        return None

    try:
        return max(0.0, float(raw))
    except ValueError:
        pass

    try:
        parsed_dt = parsedate_to_datetime(raw)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        return max(0.0, (parsed_dt - now).total_seconds())
    except (TypeError, ValueError):
        return None


class RebaseClient:
    """Cliente HTTP síncrono para o Rebase Jobs com controle de cota (60 req/min)."""

    def __init__(
        self,
        *,
        api_token: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float | httpx.Timeout = 20.0,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], datetime] = _utc_now,
        max_retries_429: int = 3,
        max_backoff_seconds: float = 60.0,
        min_proactive_delay: float = 0.5,
        require_token: bool = True,
    ) -> None:
        resolved_token = (
            api_token if api_token is not None else os.environ.get(REBASE_TOKEN_ENV_VAR, "")
        ).strip()

        if require_token and not resolved_token:
            raise RebaseUnauthorizedError(
                f"Variável de ambiente {REBASE_TOKEN_ENV_VAR} ausente ou vazia. "
                "Gere seu token pessoal em https://rebasedev.com.br/jobs/perfil/agentes.",
                status_code=401,
                error_code="missing_token",
            )

        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._max_retries_429 = max(0, max_retries_429)
        self._max_backoff_seconds = max(0.1, max_backoff_seconds)
        self._min_proactive_delay = max(0.0, min_proactive_delay)
        self._cached_meta: CatalogMeta | None = None
        self.last_response_status: int | None = None
        self.last_ignored_params: tuple[Any, ...] = ()

        headers: dict[str, str] = {"Accept": "application/json"}
        if resolved_token:
            headers["Authorization"] = f"Bearer {resolved_token}"

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                base_url=base_url,
                headers=headers,
                timeout=timeout,
                transport=transport,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> RebaseClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _apply_proactive_ratelimit(self, headers: httpx.Headers) -> None:
        raw_remaining = headers.get("X-RateLimit-Remaining")
        if raw_remaining is None:
            return
        try:
            remaining = int(raw_remaining.strip())
        except ValueError:
            return

        if remaining > PROACTIVE_RATELIMIT_THRESHOLD:
            return

        now = self._clock_fn()
        reset_seconds = _parse_reset_seconds(headers.get("X-RateLimit-Reset"), now)
        if reset_seconds is not None and reset_seconds > 0:
            slots = max(remaining, 1)
            delay = min(
                max(reset_seconds / slots, self._min_proactive_delay),
                self._max_backoff_seconds,
            )
        else:
            delay = min(max(1.0, self._min_proactive_delay), self._max_backoff_seconds)

        if delay > 0:
            self._sleep_fn(delay)

    def _extract_error_details(
        self, response: httpx.Response
    ) -> tuple[str | None, str, tuple[Any, ...]]:
        try:
            payload = response.json()
        except ValueError:
            text = response.text.strip() or f"HTTP {response.status_code}"
            return None, text, ()

        if not isinstance(payload, dict):
            return None, f"HTTP {response.status_code}", ()

        error_obj = payload.get("error")
        code: str | None = None
        message: str | None = None
        if isinstance(error_obj, dict):
            raw_code = error_obj.get("code")
            raw_msg = error_obj.get("message")
            code = str(raw_code) if raw_code is not None else None
            message = str(raw_msg) if raw_msg is not None else None
        elif isinstance(error_obj, str):
            message = error_obj

        meta_obj = payload.get("meta")
        ignored_params: tuple[Any, ...] = ()
        if isinstance(meta_obj, dict) and isinstance(meta_obj.get("ignored_params"), list):
            ignored_params = tuple(meta_obj["ignored_params"])

        if not message:
            message = str(payload.get("message") or f"HTTP {response.status_code}")

        return code, message, ignored_params

    def _extract_in_catalog_slug(self, response: httpx.Response, message: str) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if isinstance(payload, dict):
            error_obj = payload.get("error")
            if isinstance(error_obj, dict):
                if isinstance(error_obj.get("slug"), str) and error_obj["slug"].strip():
                    return error_obj["slug"].strip()
                err_meta = error_obj.get("meta")
                if isinstance(err_meta, dict) and isinstance(err_meta.get("slug"), str):
                    if err_meta["slug"].strip():
                        return err_meta["slug"].strip()
            meta_obj = payload.get("meta")
            if isinstance(meta_obj, dict) and isinstance(meta_obj.get("slug"), str):
                if meta_obj["slug"].strip():
                    return meta_obj["slug"].strip()
            data_obj = payload.get("data")
            if isinstance(data_obj, dict) and isinstance(data_obj.get("slug"), str):
                if data_obj["slug"].strip():
                    return data_obj["slug"].strip()

        for pattern in (
            r"/jobs/(?:eu/vagas/)?([a-z0-9][a-z0-9-]{2,})",
            r"slug\s*[:=]\s*['\"]?([a-z0-9][a-z0-9-]{2,})",
        ):
            m = re.search(pattern, message, re.IGNORECASE)
            if m:
                return m.group(1).strip(".,;:)'\"")
        return None

    def _raise_for_error_response(self, response: httpx.Response) -> None:
        status = response.status_code
        code, message, ignored_params = self._extract_error_details(response)

        if status == 401:
            raise RebaseUnauthorizedError(
                f"Não autorizado no Rebase Jobs (401): {message}. "
                "Verifique REBASE_API_TOKEN ou gere um novo token em "
                "https://rebasedev.com.br/jobs/perfil/agentes.",
                status_code=401,
                error_code=code or "unauthorized",
            )
        if status == 403:
            raise RebaseForbiddenError(
                f"Acesso negado pelo Rebase Jobs (403): {message}. "
                "Confirme o aceite de comunicações da conta em "
                "https://rebasedev.com.br/jobs/perfil/aceite.",
                status_code=403,
                error_code=code or "forbidden",
            )
        if status == 404:
            raise RebaseNotFoundError(
                f"Recurso não encontrado no Rebase Jobs (404): {message}",
                status_code=404,
                error_code=code or "not_found",
            )
        if status == 405:
            raise RebaseMethodNotAllowedError(
                f"Método HTTP não permitido no Rebase Jobs (405): {message}",
                status_code=405,
                error_code=code or "method_not_allowed",
            )
        if status == 409:
            if (code or "").strip().lower() == "in_catalog":
                catalog_slug = self._extract_in_catalog_slug(response, message)
                slug_hint = (
                    f" (slug no catálogo: {catalog_slug!r}; use PUT /api/v1/eu/vagas/"
                    f"{catalog_slug} ou 'ff-jobs fetch')"
                    if catalog_slug
                    else ""
                )
                raise RebaseInCatalogError(
                    f"Vaga já existe no catálogo público (409 in_catalog): {message}{slug_hint}",
                    catalog_slug=catalog_slug,
                    status_code=409,
                    error_code="in_catalog",
                )
            raise RebaseConflictError(
                f"Conflito no Rebase Jobs (409): {message}",
                status_code=409,
                error_code=code or "conflict",
            )
        if status == 422:
            ignored_suffix = f" | ignored_params={list(ignored_params)!r}" if ignored_params else ""
            raise RebaseInvalidParamsError(
                f"Parâmetros inválidos no Rebase Jobs (422): {message}{ignored_suffix}",
                status_code=422,
                error_code=code or "invalid_params",
                ignored_params=ignored_params,
            )

        raise RebaseAPIError(
            f"Erro HTTP {status} no Rebase Jobs: {message}",
            status_code=status,
            error_code=code,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        content_bytes: bytes | None = None
        extra_headers: dict[str, str] | None = None
        if json_body is not None:
            safe_body = {k: v for k, v in json_body.items() if k != "versao_do_cv"}
            content_bytes = json.dumps(safe_body, ensure_ascii=False).encode("utf-8")
            extra_headers = {"Content-Type": "application/json"}

        attempt = 0
        while True:
            response = self._client.request(
                method=method,
                url=path,
                params=params if params else None,
                content=content_bytes,
                headers=extra_headers,
            )

            if response.status_code == 429:
                now = self._clock_fn()
                parsed_wait = _parse_retry_after_seconds(response.headers.get("Retry-After"), now)
                fallback_wait = float(2**attempt)
                wait_seconds = min(
                    parsed_wait if parsed_wait is not None else fallback_wait,
                    self._max_backoff_seconds,
                )
                if attempt >= self._max_retries_429:
                    _, msg, _ = self._extract_error_details(response)
                    raise RebaseRateLimitError(
                        f"Rate limit excedido no Rebase Jobs (429) após "
                        f"{self._max_retries_429} tentativa(s): {msg}",
                        retry_after=wait_seconds,
                    )
                attempt += 1
                self._sleep_fn(wait_seconds)
                continue

            self.last_response_status = response.status_code
            self._apply_proactive_ratelimit(response.headers)

            if response.status_code >= 400:
                self._raise_for_error_response(response)

            payload = response.json()
            if not isinstance(payload, dict):
                raise RebaseAPIError(
                    f"Resposta inesperada (não-objeto JSON) em {method} {path}.",
                    status_code=response.status_code,
                )
            meta_obj = payload.get("meta")
            if isinstance(meta_obj, dict) and isinstance(meta_obj.get("ignored_params"), list):
                self.last_ignored_params = tuple(meta_obj["ignored_params"])
            else:
                self.last_ignored_params = ()
            return payload

    def get_meta(self, *, force_refresh: bool = False) -> CatalogMeta:
        """Obtém e cacheia o dicionário oficial (`GET /api/v1/meta`)."""
        if self._cached_meta is not None and not force_refresh:
            return self._cached_meta

        payload = self._request_json("GET", "/api/v1/meta")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RebaseAPIError("Campo 'data' ausente ou inválido em GET /api/v1/meta.")

        meta = _parse_catalog_meta(data)
        self._cached_meta = meta
        return meta

    def fetch_agent_jobs(
        self,
        filters: AgentJobFilters | Mapping[str, Any] | None = None,
        page: int = 1,
    ) -> AgentJobsPage:
        """Lista vagas com descrição completa (`GET /api/v1/agent/jobs`)."""
        if page < 1:
            raise RebaseInvalidParamsError(f"O número da página deve ser >= 1 (recebido {page}).")

        if filters is None:
            parsed_filters = AgentJobFilters()
        elif isinstance(filters, AgentJobFilters):
            parsed_filters = filters
        elif isinstance(filters, Mapping):
            parsed_filters = AgentJobFilters.from_mapping(filters)
        else:
            raise TypeError(f"Tipo de filtro não suportado: {type(filters)!r}")

        if len(parsed_filters.skills) > MAX_SKILLS_PER_QUERY:
            raise RebaseInvalidParamsError(
                f"O filtro 'skill' aceita no máximo {MAX_SKILLS_PER_QUERY} slugs por requisição "
                f"(recebidos {len(parsed_filters.skills)})."
            )

        if parsed_filters.skills_modo and parsed_filters.skills_modo not in ("ou", "e"):
            raise RebaseInvalidParamsError(
                f"Valor inválido para 'skills_modo': {parsed_filters.skills_modo!r} "
                "(esperado 'ou' ou 'e')."
            )

        if parsed_filters.onde and parsed_filters.onde not in ("titulo", "tudo"):
            raise RebaseInvalidParamsError(
                f"Valor inválido para 'onde': {parsed_filters.onde!r} "
                "(esperado 'titulo' ou 'tudo')."
            )

        if parsed_filters.skills or parsed_filters.nivel or parsed_filters.modelo:
            meta = self.get_meta()
            invalid_skills = [s for s in parsed_filters.skills if s not in meta.skill_slugs]
            if invalid_skills:
                raise RebaseInvalidParamsError(
                    f"Slugs de skill inválidos (ausentes em GET /api/v1/meta): {invalid_skills!r}"
                )
            if meta.nivel_slugs:
                invalid_niveis = [n for n in parsed_filters.nivel if n not in meta.nivel_slugs]
                if invalid_niveis:
                    raise RebaseInvalidParamsError(
                        f"Slugs de nível inválidos (ausentes em GET /api/v1/meta): "
                        f"{invalid_niveis!r}"
                    )
            if meta.modelo_slugs:
                invalid_modelos = [m for m in parsed_filters.modelo if m not in meta.modelo_slugs]
                if invalid_modelos:
                    raise RebaseInvalidParamsError(
                        f"Slugs de modelo inválidos (ausentes em GET /api/v1/meta): "
                        f"{invalid_modelos!r}"
                    )

        query_params = _build_clean_query_params(
            {
                "esconder_ocultas": True,
                "skill": parsed_filters.skills,
                "skills_modo": parsed_filters.skills_modo,
                "nivel": parsed_filters.nivel,
                "modelo": parsed_filters.modelo,
                "q": parsed_filters.q,
                "onde": parsed_filters.onde,
                "empresa": parsed_filters.empresa,
                "minhas_skills": True if parsed_filters.minhas_skills else None,
                "por_pagina": parsed_filters.por_pagina,
                "formato": parsed_filters.formato,
                "pagina": page,
            }
        )

        payload = self._request_json("GET", "/api/v1/agent/jobs", params=query_params)
        raw_jobs = payload.get("data", [])
        raw_meta = payload.get("meta", {})
        if not isinstance(raw_jobs, list) or not isinstance(raw_meta, dict):
            raise RebaseAPIError("Formato inválido na resposta de GET /api/v1/agent/jobs.")

        ignored_raw = raw_meta.get("ignored_params", [])
        ignored_tuple = (
            tuple(item for item in ignored_raw if isinstance(item, dict))
            if isinstance(ignored_raw, list)
            else ()
        )

        return AgentJobsPage(
            jobs=tuple(item for item in raw_jobs if isinstance(item, dict)),
            page=int(raw_meta.get("pagina", page)),
            total_pages=int(raw_meta.get("paginas", 1)),
            per_page=int(raw_meta.get("por_pagina", len(raw_jobs) or 20)),
            total=int(raw_meta.get("total", len(raw_jobs))),
            ignored_params=ignored_tuple,
            raw_meta=raw_meta,
        )

    def get_tracked_jobs(self, *, etapa: str | None = None) -> list[TrackedJob]:
        """Lista as vagas acompanhadas da conta (`GET /api/v1/eu/vagas`)."""
        params = _build_clean_query_params({"etapa": etapa})
        payload = self._request_json("GET", "/api/v1/eu/vagas", params=params)
        raw_items = payload.get("data", [])
        if not isinstance(raw_items, list):
            raise RebaseAPIError("Formato inválido na resposta de GET /api/v1/eu/vagas.")

        tracked: list[TrackedJob] = []
        for item in raw_items:
            if not isinstance(item, dict) or not item.get("slug"):
                continue
            vaga_obj = item.get("vaga")
            tracked.append(
                TrackedJob(
                    slug=str(item["slug"]),
                    etapa=str(item.get("etapa", "")),
                    externa=bool(item.get("externa", False)),
                    oculta=bool(item.get("oculta", False)),
                    fechada=bool(item.get("fechada", False)),
                    url_da_ficha=str(item.get("url_da_ficha", "")),
                    vaga=dict(vaga_obj) if isinstance(vaga_obj, dict) else {},
                    raw=item,
                )
            )
        return tracked

    def get_external_jobs(
        self,
        *,
        etapa: str | None = None,
        max_pages: int = 25,
    ) -> list[dict[str, Any]]:
        """Lista as vagas externas registradas na conta (`GET /api/v1/eu/externas`)."""
        if etapa is not None:
            clean_etapa = etapa.strip().lower()
            if clean_etapa not in ALLOWED_REMOTE_STAGES:
                raise RebaseInvalidParamsError(
                    f"Etapa remota inválida: {etapa!r} "
                    f"(permitidas: {sorted(ALLOWED_REMOTE_STAGES)!r})."
                )
        else:
            clean_etapa = None

        base_params = _build_clean_query_params({"etapa": clean_etapa})
        payload = self._request_json("GET", "/api/v1/eu/externas", params=base_params)
        raw_items = payload.get("data", [])
        if not isinstance(raw_items, list):
            raise RebaseAPIError("Formato inválido na resposta de GET /api/v1/eu/externas.")
        collected = [dict(item) for item in raw_items if isinstance(item, dict)]

        meta_obj = payload.get("meta")
        if isinstance(meta_obj, dict):
            current_page = int(meta_obj.get("pagina") or 1)
            total_pages = min(int(meta_obj.get("paginas") or 1), max_pages)
            while current_page < total_pages:
                current_page += 1
                page_params = _build_clean_query_params(
                    {"etapa": clean_etapa, "pagina": current_page}
                )
                page_payload = self._request_json(
                    "GET", "/api/v1/eu/externas", params=page_params
                )
                page_items = page_payload.get("data", [])
                if not isinstance(page_items, list):
                    break
                collected.extend(dict(item) for item in page_items if isinstance(item, dict))
        return collected

    def get_external_job(self, external_id: str) -> ExternalJobRemote:
        """Consulta uma vaga externa específica (`GET /api/v1/eu/externas/{id}`)."""
        try:
            clean_id = validate_uuid4(external_id)
        except ValueError as exc:
            raise RebaseInvalidParamsError(str(exc), status_code=422) from exc

        encoded_id = quote(clean_id, safe="")
        payload = self._request_json("GET", f"/api/v1/eu/externas/{encoded_id}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RebaseAPIError(
                f"Campo 'data' ausente ou inválido em GET /api/v1/eu/externas/{clean_id}."
            )
        if not data.get("id"):
            data = {**data, "id": clean_id}
        return ExternalJobRemote.from_api_dict(data)

    def upsert_external_job(
        self,
        external_id: str,
        payload: ExternalJobUpsertPayload | Mapping[str, Any],
    ) -> ExternalJobRemote:
        """Cria ou edita vaga externa (`PUT /api/v1/eu/externas/{id}`) sem `versao_do_cv`."""
        try:
            clean_id = validate_uuid4(external_id)
        except ValueError as exc:
            raise RebaseInvalidParamsError(str(exc), status_code=422) from exc

        if isinstance(payload, ExternalJobUpsertPayload):
            validated = payload
        elif isinstance(payload, Mapping):
            try:
                validated = ExternalJobUpsertPayload.model_validate(payload)
            except Exception as exc:
                raise RebaseInvalidParamsError(str(exc), status_code=422) from exc
        else:
            raise TypeError(f"Tipo de payload não suportado: {type(payload)!r}")

        body = validated.model_dump(exclude_unset=True)
        body.pop("versao_do_cv", None)

        encoded_id = quote(clean_id, safe="")
        resp_payload = self._request_json(
            "PUT",
            f"/api/v1/eu/externas/{encoded_id}",
            json_body=body,
        )
        data = resp_payload.get("data")
        if isinstance(data, dict):
            merged = {**body, **data}
            if not merged.get("id"):
                merged["id"] = clean_id
            return ExternalJobRemote.from_api_dict(merged)
        return ExternalJobRemote.from_api_dict({"id": clean_id, **body})

    def update_job_stage(
        self,
        slug: str,
        etapa: str,
        nota: str | None = None,
        *,
        proximo_passo: str | None = None,
        prazo: str | None = None,
        vez: str | None = None,
        **extra_fields: Any,
    ) -> dict[str, Any]:
        """Atualiza etapa de vaga (`PUT /api/v1/eu/vagas/{slug}`) bloqueando `versao_do_cv`."""
        clean_slug = slug.strip()
        if not clean_slug:
            raise ValueError("O 'slug' da vaga não pode ser vazio.")

        clean_etapa = etapa.strip().lower()
        if clean_etapa not in ALLOWED_REMOTE_STAGES:
            raise RebaseInvalidParamsError(
                f"Etapa remota inválida para o Rebase Jobs: {etapa!r} "
                f"(permitidas: {sorted(ALLOWED_REMOTE_STAGES)!r})."
            )

        if "versao_do_cv" in extra_fields:
            raise RebaseInvalidParamsError(
                "O campo 'versao_do_cv' é estritamente proibido em PUT /api/v1/eu/vagas/{slug}."
            )

        body: dict[str, Any] = {"etapa": clean_etapa}
        if vez is not None and vez.strip():
            body["vez"] = vez.strip()
        elif clean_etapa in ("aplicada", "processo"):
            body["vez"] = "empresa"
        if nota is not None and nota.strip():
            body["nota"] = nota.strip()
        if proximo_passo is not None and proximo_passo.strip():
            body["proximo_passo"] = proximo_passo.strip()
        if prazo is not None and prazo.strip():
            body["prazo"] = prazo.strip()

        encoded_slug = quote(clean_slug, safe="")
        payload = self._request_json(
            "PUT",
            f"/api/v1/eu/vagas/{encoded_slug}",
            json_body=body,
        )
        data = payload.get("data")
        return dict(data) if isinstance(data, dict) else payload

    def mark_job_applied(
        self,
        slug: str,
        nota: str | None = None,
        proximo_passo: str | None = None,
        prazo: str | None = None,
    ) -> dict[str, Any]:
        """Sincroniza vaga como `aplicada` (`PUT /api/v1/eu/vagas/{slug}`) sem `versao_do_cv`."""
        return self.update_job_stage(
            slug=slug,
            etapa="aplicada",
            nota=nota,
            proximo_passo=proximo_passo,
            prazo=prazo,
            vez="empresa",
        )

    def hide_job(self, slug: str) -> dict[str, Any]:
        """Oculta vaga no catálogo da conta (`PUT /api/v1/eu/ocultas/{slug}`)."""
        clean_slug = slug.strip()
        if not clean_slug:
            raise ValueError("O 'slug' da vaga não pode ser vazio.")

        encoded_slug = quote(clean_slug, safe="")
        payload = self._request_json("PUT", f"/api/v1/eu/ocultas/{encoded_slug}")
        data = payload.get("data")
        return dict(data) if isinstance(data, dict) else payload


def _parse_catalog_meta(data: Mapping[str, Any]) -> CatalogMeta:
    skills_raw = data.get("skills", [])
    niveis_raw = data.get("niveis", [])
    modelos_raw = data.get("modelos", [])
    limites_raw = data.get("limites", {})

    skill_slugs_set: set[str] = set()
    skill_synonyms: dict[str, tuple[str, ...]] = {}
    if isinstance(skills_raw, Sequence):
        for item in skills_raw:
            if not isinstance(item, Mapping):
                continue
            raw_slug = item.get("slug")
            if not raw_slug:
                continue
            slug = str(raw_slug).strip()
            if not slug:
                continue
            skill_slugs_set.add(slug)
            syns: list[str] = []
            label = item.get("label")
            if isinstance(label, str) and label.strip():
                syns.append(label.strip())
            for syn_key in ("synonyms", "aliases"):
                extra_vals = item.get(syn_key)
                if isinstance(extra_vals, Sequence) and not isinstance(extra_vals, str):
                    for syn in extra_vals:
                        if isinstance(syn, str) and syn.strip():
                            syns.append(syn.strip())
            if syns:
                skill_synonyms[slug] = tuple(dict.fromkeys(syns))

    nivel_slugs = frozenset(
        str(item["slug"])
        for item in niveis_raw
        if isinstance(item, Mapping) and item.get("slug")
    )
    modelo_slugs = frozenset(
        str(item["slug"])
        for item in modelos_raw
        if isinstance(item, Mapping) and item.get("slug")
    )
    por_pagina_padrao = (
        int(limites_raw.get("por_pagina_padrao", 20))
        if isinstance(limites_raw, Mapping)
        else 20
    )
    por_pagina_max = (
        int(limites_raw.get("por_pagina_max", 50))
        if isinstance(limites_raw, Mapping)
        else 50
    )

    return CatalogMeta(
        skill_slugs=frozenset(skill_slugs_set),
        nivel_slugs=nivel_slugs,
        modelo_slugs=modelo_slugs,
        por_pagina_padrao=por_pagina_padrao,
        por_pagina_max=por_pagina_max,
        raw=dict(data),
        skill_synonyms=skill_synonyms,
    )


def resolve_meta_cache_path(
    cli_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve caminho do cache TTL de `/api/v1/meta` (`default < env < CLI`)."""
    if cli_path is not None:
        return cli_path
    source_env = os.environ if env is None else env
    raw_env = source_env.get(META_CACHE_PATH_ENV_VAR, "").strip()
    if raw_env:
        return Path(raw_env)
    return DEFAULT_META_CACHE_PATH


def resolve_meta_cache_ttl(env: Mapping[str, str] | None = None) -> int:
    """Resolve TTL em segundos do cache de `/api/v1/meta`."""
    source_env = os.environ if env is None else env
    raw_ttl = source_env.get(META_CACHE_TTL_ENV_VAR, "").strip()
    if not raw_ttl:
        return DEFAULT_META_CACHE_TTL_SECONDS
    try:
        parsed = int(raw_ttl)
    except ValueError:
        return DEFAULT_META_CACHE_TTL_SECONDS
    return max(1, parsed)


def _write_json_atomic(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def load_or_refresh_meta_cache(
    *,
    cache_path: Path | None = None,
    ttl_seconds: int | None = None,
    force_refresh: bool = False,
    rebase_factory: Callable[[], RebaseClient] | None = None,
    clock: Callable[[], datetime] = _utc_now,
    env: Mapping[str, str] | None = None,
) -> tuple[CatalogMeta, list[str]]:
    """Carrega `/api/v1/meta` do cache TTL ou atualiza via API com fallback gracioso."""
    resolved_path = resolve_meta_cache_path(cache_path, env=env)
    effective_ttl = ttl_seconds if ttl_seconds is not None else resolve_meta_cache_ttl(env=env)
    now = clock().astimezone(UTC)

    cached_meta: CatalogMeta | None = None
    cache_is_fresh = False
    warnings: list[str] = []

    if resolved_path.is_file():
        try:
            raw_cache = json.loads(resolved_path.read_text(encoding="utf-8"))
            if isinstance(raw_cache, Mapping) and isinstance(raw_cache.get("meta"), Mapping):
                cached_meta = _parse_catalog_meta(raw_cache["meta"])
                raw_fetched = str(raw_cache.get("fetched_at") or "").strip()
                if raw_fetched:
                    iso_norm = (
                        f"{raw_fetched[:-1]}+00:00"
                        if raw_fetched.endswith("Z")
                        else raw_fetched
                    )
                    fetched_dt = datetime.fromisoformat(iso_norm)
                    if fetched_dt.tzinfo is None:
                        fetched_dt = fetched_dt.replace(tzinfo=UTC)
                    age_seconds = (now - fetched_dt.astimezone(UTC)).total_seconds()
                    if 0.0 <= age_seconds <= effective_ttl:
                        cache_is_fresh = True
        except (OSError, ValueError, KeyError, TypeError):
            cached_meta = None
            cache_is_fresh = False

    if cached_meta is not None and cache_is_fresh and not force_refresh:
        return cached_meta, warnings

    client_factory = rebase_factory or (lambda: RebaseClient(require_token=False))
    try:
        client = client_factory()
        if hasattr(client, "__enter__") and hasattr(client, "__exit__"):
            with client as active:
                fresh_meta = active.get_meta(force_refresh=True)
        else:
            fresh_meta = client.get_meta(force_refresh=True)
    except (RebaseError, httpx.HTTPError, OSError, ValueError) as exc:
        if cached_meta is not None:
            warnings.append(
                f"Falha ao atualizar /api/v1/meta ({exc}); "
                f"usando cache expirado em {resolved_path}."
            )
            return cached_meta, warnings
        raise

    cache_doc = {
        "fetched_at": now.isoformat(),
        "ttl_seconds": effective_ttl,
        "meta": fresh_meta.raw,
    }
    _write_json_atomic(resolved_path, cache_doc)
    return fresh_meta, warnings
