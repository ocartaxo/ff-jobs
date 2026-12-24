"""Cliente REST tipado para a API v1 do Rebase Jobs (`https://rebasedev.com.br`)."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Final
from urllib.parse import quote

import httpx

from ff_jobs.schemas import EmailCategory

DEFAULT_BASE_URL: Final[str] = "https://rebasedev.com.br"
REBASE_TOKEN_ENV_VAR: Final[str] = "REBASE_API_TOKEN"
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


@dataclass(frozen=True, slots=True)
class CatalogMeta:
    """Metadados oficiais do catálogo retornados por `GET /api/v1/meta`."""

    skill_slugs: frozenset[str]
    nivel_slugs: frozenset[str]
    modelo_slugs: frozenset[str]
    por_pagina_padrao: int
    por_pagina_max: int
    raw: dict[str, Any]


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

            self._apply_proactive_ratelimit(response.headers)

            if response.status_code >= 400:
                self._raise_for_error_response(response)

            payload = response.json()
            if not isinstance(payload, dict):
                raise RebaseAPIError(
                    f"Resposta inesperada (não-objeto JSON) em {method} {path}.",
                    status_code=response.status_code,
                )
            return payload

    def get_meta(self, *, force_refresh: bool = False) -> CatalogMeta:
        """Obtém e cacheia o dicionário oficial (`GET /api/v1/meta`)."""
        if self._cached_meta is not None and not force_refresh:
            return self._cached_meta

        payload = self._request_json("GET", "/api/v1/meta")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RebaseAPIError("Campo 'data' ausente ou inválido em GET /api/v1/meta.")

        skills_raw = data.get("skills", [])
        niveis_raw = data.get("niveis", [])
        modelos_raw = data.get("modelos", [])
        limites_raw = data.get("limites", {})

        skill_slugs = frozenset(
            str(item["slug"])
            for item in skills_raw
            if isinstance(item, dict) and item.get("slug")
        )
        nivel_slugs = frozenset(
            str(item["slug"])
            for item in niveis_raw
            if isinstance(item, dict) and item.get("slug")
        )
        modelo_slugs = frozenset(
            str(item["slug"])
            for item in modelos_raw
            if isinstance(item, dict) and item.get("slug")
        )
        por_pagina_padrao = (
            int(limites_raw.get("por_pagina_padrao", 20))
            if isinstance(limites_raw, dict)
            else 20
        )
        por_pagina_max = (
            int(limites_raw.get("por_pagina_max", 50)) if isinstance(limites_raw, dict) else 50
        )

        meta = CatalogMeta(
            skill_slugs=skill_slugs,
            nivel_slugs=nivel_slugs,
            modelo_slugs=modelo_slugs,
            por_pagina_padrao=por_pagina_padrao,
            por_pagina_max=por_pagina_max,
            raw=data,
        )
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

    def get_external_jobs(self) -> list[dict[str, Any]]:
        """Lista as vagas externas registradas na conta (`GET /api/v1/eu/externas`)."""
        payload = self._request_json("GET", "/api/v1/eu/externas")
        raw_items = payload.get("data", [])
        if not isinstance(raw_items, list):
            raise RebaseAPIError("Formato inválido na resposta de GET /api/v1/eu/externas.")
        return [dict(item) for item in raw_items if isinstance(item, dict)]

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
