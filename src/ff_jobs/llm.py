"""Interface e cliente HTTP de síntese estruturada via LLM (sem edição manual de `.tex`)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, Protocol, TypeVar, runtime_checkable

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from ff_jobs.email_client import scrub_pii
from ff_jobs.schemas import (
    MAX_EXPERIENCE_BULLETS,
    MAX_PROJECT_SUMMARY_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_LINES,
    MIN_EXPERIENCE_BULLETS,
    MIN_SUMMARY_CHARS,
    CVData,
    EmailCategory,
    EmailClassification,
    EvidenceGraph,
    EvidenceItem,
    JobSpec,
    NonBlankStr,
    RawEmailEnvelope,
    StrictSchema,
    is_english_proficiency_term,
    normalize_term,
)

TModel = TypeVar("TModel", bound=BaseModel)

DEFAULT_OPENAI_BASE_URL: Final[str] = "https://api.openai.com/v1"
DEFAULT_GEMINI_BASE_URL: Final[str] = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_CLAUDE_BASE_URL: Final[str] = "https://api.anthropic.com"
DEFAULT_OLLAMA_BASE_URL: Final[str] = "http://localhost:11434"
DEFAULT_ANTHROPIC_VERSION: Final[str] = "2023-06-01"
DEFAULT_CLAUDE_MAX_TOKENS: Final[int] = 8192

DEFAULT_OPENAI_MODEL: Final[str] = "gpt-6.3-astra"
DEFAULT_GEMINI_MODEL: Final[str] = "gemini-4-neon"
DEFAULT_CLAUDE_MODEL: Final[str] = "claude-opus-5-6"
DEFAULT_LLM_READ_TIMEOUT: Final[float] = 180.0
DEFAULT_LLM_CONNECT_TIMEOUT: Final[float] = 15.0
DEFAULT_OLLAMA_TIMEOUT: Final[float] = 180.0
DEFAULT_GEMINI_THINKING_LEVEL: Final[str] = "LOW"

ProviderName = Literal["openai", "gemini", "claude", "ollama"]


@dataclass(frozen=True, slots=True)
class SupportedModelInfo:
    """Metadados de um modelo suportado no catálogo estático da CLI."""

    provider: Literal["gemini", "claude", "openai"]
    model_id: str
    aliases: tuple[str, ...]
    description: str


@dataclass(frozen=True, slots=True)
class LLMCallMetadata:
    """Telemetria imutável do modelo requisitado vs. efetivamente utilizado em uma chamada."""

    stage: str
    provider: str
    requested_model: str
    actual_model: str
    fallback_used: bool = False
    tried_models: tuple[str, ...] = ()

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "provider": self.provider,
            "requested_model": self.requested_model,
            "actual_model": self.actual_model,
            "fallback_used": self.fallback_used,
            "tried_models": list(self.tried_models),
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> LLMCallMetadata:
        raw_tried = data.get("tried_models")
        tried = tuple(str(m) for m in raw_tried) if isinstance(raw_tried, Sequence) else ()
        req = str(data["requested_model"])
        act = str(data["actual_model"])
        return cls(
            stage=str(data.get("stage") or ""),
            provider=str(data["provider"]),
            requested_model=req,
            actual_model=act,
            fallback_used=bool(data.get("fallback_used", req != act)),
            tried_models=tried,
        )


def resolve_llm_call_metadata(
    llm_client: Any,
    stage: Literal["extract_job_spec", "synthesize_cv"],
) -> LLMCallMetadata | None:
    """Extrai telemetria `(provider, requested_model, actual_model)` sem quebrar mocks simples."""
    attr_name = (
        "last_job_spec_call" if stage == "extract_job_spec" else "last_synthesize_cv_call"
    )
    recorded = getattr(llm_client, attr_name, None)
    if isinstance(recorded, LLMCallMetadata):
        return recorded

    raw_provider = getattr(llm_client, "provider", None)
    raw_actual = getattr(llm_client, "model", None)
    if (
        isinstance(raw_provider, str)
        and raw_provider.strip()
        and isinstance(raw_actual, str)
        and raw_actual.strip()
    ):
        actual = raw_actual.strip()
        raw_req = getattr(llm_client, "requested_model", None)
        requested = (
            raw_req.strip()
            if isinstance(raw_req, str) and raw_req.strip()
            else actual
        )
        return LLMCallMetadata(
            stage=stage,
            provider=raw_provider.strip(),
            requested_model=requested,
            actual_model=actual,
            fallback_used=requested != actual,
            tried_models=(actual,),
        )
    return None


DEFAULT_GEMINI_FALLBACK_MODELS: Final[tuple[str, ...]] = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
)

DEFAULT_CLAUDE_FALLBACK_MODELS: Final[tuple[str, ...]] = (
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
)

DEFAULT_OPENAI_FALLBACK_MODELS: Final[tuple[str, ...]] = (
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
    "gpt-5.4",
    "gpt-5",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4o-mini",
)

_GEMINI_MODEL_ALIASES: Final[dict[str, str]] = {
    "neon": "gemini-4-neon",
    "gemini-neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "gemini-carbon": "gemini-4-carbon",
    "hydrogen": "gemini-4-hydrogen",
    "gemini-hydrogen": "gemini-4-hydrogen",
    "helium": "gemini-helium",
    "gemini-helium": "gemini-helium",
    "flash-lite": "gemini-3.5-flash-lite",
    "3.5-flash-lite": "gemini-3.5-flash-lite",
    "gemma": "gemma-4-31b-it",
    "gemma-4": "gemma-4-31b-it",
    "gemma-4-31b": "gemma-4-31b-it",
    "gemma-4-26b": "gemma-4-26b-a4b-it",
    "gemini-gemma-4": "gemma-4-31b-it",
}

_CLAUDE_MODEL_ALIASES: Final[dict[str, str]] = {
    "opus": "claude-opus-5-6",
    "claude-opus": "claude-opus-5-6",
    "opus-5.6": "claude-opus-5-6",
    "opus-5-6": "claude-opus-5-6",
    "opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-6",
    "claude-sonnet": "claude-sonnet-5-6",
    "sonnet-5.6": "claude-sonnet-5-6",
    "sonnet-5-6": "claude-sonnet-5-6",
    "sonnet-5.5": "claude-sonnet-5-5",
    "sonnet-5-5": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "claude-haiku": "claude-haiku-5-5",
}

_OPENAI_MODEL_ALIASES: Final[dict[str, str]] = {
    "astra": "gpt-6.3-astra",
    "gpt-6": "gpt-6.3-astra",
    "sol": "gpt-6.2-sol",
    "terra": "gpt-6.1-terra",
    "luna": "gpt-6-luna",
    "gpt-5": "gpt-5",
    "gpt-4.1": "gpt-4.1",
    "gpt-4o-mini": "gpt-4o-mini",
}

SUPPORTED_MODELS: Final[
    dict[Literal["gemini", "claude", "openai"], tuple[SupportedModelInfo, ...]]
] = {
    "gemini": (
        SupportedModelInfo("gemini", "gemini-4-neon", ("neon",), "Frontier reasoning Gemini 4"),
        SupportedModelInfo(
            "gemini", "gemini-4-carbon", ("carbon",), "Frontier multimodal Gemini 4"
        ),
        SupportedModelInfo(
            "gemini", "gemini-4-hydrogen", ("hydrogen",), "Rápido e eficiente (Free/Paid)"
        ),
        SupportedModelInfo("gemini", "gemini-3.8-flash", (), "Workhorse rápido Gemini 3.8"),
        SupportedModelInfo(
            "gemini",
            "gemini-3.5-flash-lite",
            ("flash-lite",),
            "Fallback econômico Gemini 3.5 Flash Lite",
        ),
        SupportedModelInfo(
            "gemini",
            "gemma-4-31b-it",
            ("gemma", "gemma-4", "gemma-4-31b"),
            "Fallback aberto Gemma 4 31B hospedado",
        ),
        SupportedModelInfo(
            "gemini",
            "gemma-4-26b-a4b-it",
            ("gemma-4-26b",),
            "Fallback leve Gemma 4 26B MoE hospedado",
        ),
    ),
    "claude": (
        SupportedModelInfo(
            "claude", "claude-opus-5-6", ("opus", "opus-5.6"), "Frontier Claude Opus"
        ),
        SupportedModelInfo(
            "claude", "claude-sonnet-5-6", ("sonnet", "sonnet-5.6"), "Equilibrado Claude Sonnet"
        ),
        SupportedModelInfo("claude", "claude-opus-5-5", ("opus-5.5",), "Claude Opus 5.5"),
        SupportedModelInfo("claude", "claude-sonnet-5-5", ("sonnet-5.5",), "Claude Sonnet 5.5"),
        SupportedModelInfo("claude", "claude-haiku-5-5", ("haiku",), "Claude Haiku rápido"),
    ),
    "openai": (
        SupportedModelInfo(
            "openai", "gpt-6.3-astra", ("astra", "gpt-6"), "Frontier OpenAI GPT-6.3 Astra"
        ),
        SupportedModelInfo("openai", "gpt-6.2-sol", ("sol",), "Equilibrado OpenAI GPT-6.2 Sol"),
        SupportedModelInfo("openai", "gpt-6.1-terra", ("terra",), "Rápido OpenAI GPT-6.1 Terra"),
        SupportedModelInfo(
            "openai", "gpt-6-luna", ("luna",), "Econômico para extração estruturada"
        ),
        SupportedModelInfo("openai", "gpt-5.4", (), "OpenAI GPT-5.4"),
        SupportedModelInfo("openai", "gpt-5", (), "OpenAI GPT-5"),
        SupportedModelInfo("openai", "gpt-4.1", (), "OpenAI GPT-4.1 (contexto 1M)"),
        SupportedModelInfo("openai", "gpt-4.1-mini", (), "OpenAI GPT-4.1 Mini"),
        SupportedModelInfo("openai", "gpt-4o-mini", (), "OpenAI GPT-4o Mini (econômico)"),
    ),
}

_RELEVANT_JOB_KEYS: Final[tuple[str, ...]] = (
    "slug",
    "title",
    "company",
    "seniority",
    "location",
    "work_mode",
    "hiring_models",
    "salary",
    "published_at",
    "skills_principais",
    "skills_diferenciais",
    "skills",
)


def list_supported_models(
    provider: Literal["gemini", "claude", "openai"] | None = None,
) -> list[SupportedModelInfo]:
    """Retorna os modelos suportados do catálogo para um provedor ou para todos."""
    if provider is not None:
        return list(SUPPORTED_MODELS[provider])
    items: list[SupportedModelInfo] = []
    for prov_models in SUPPORTED_MODELS.values():
        items.extend(prov_models)
    return items


def normalize_provider_name(raw_provider: str) -> ProviderName:
    """Normaliza aliases de provedor (`anthropic` -> `claude`) e valida o valor."""
    cleaned = raw_provider.strip().lower()
    if cleaned == "anthropic":
        return "claude"
    if cleaned in ("openai", "gemini", "claude", "ollama"):
        return cleaned  # type: ignore[return-value]
    raise LLMConfigurationError(
        f"Provedor LLM inválido: {raw_provider!r} "
        "(esperado 'gemini', 'claude', 'openai' ou 'ollama')."
    )


def resolve_gemini_model_name(raw_model: str) -> str:
    """Normaliza prefixo `models/` e apelidos curtos (`neon`, `carbon`, `hydrogen`, `gemma-4`)."""
    stripped = raw_model.strip().removeprefix("models/")
    return _GEMINI_MODEL_ALIASES.get(stripped.lower(), stripped)


def resolve_claude_model_name(raw_model: str) -> str:
    """Normaliza apelidos curtos do Claude (`opus`, `sonnet`, `haiku`) para IDs da API."""
    stripped = raw_model.strip().removeprefix("anthropic.")
    return _CLAUDE_MODEL_ALIASES.get(stripped.lower(), stripped)


def resolve_openai_model_name(raw_model: str) -> str:
    """Normaliza apelidos curtos da OpenAI (`astra`, `sol`, `terra`, `luna`) para IDs da API."""
    stripped = raw_model.strip().removeprefix("openai/")
    return _OPENAI_MODEL_ALIASES.get(stripped.lower(), stripped)


def normalize_ollama_base_url(raw_url: str | None) -> str:
    """Normaliza `OLLAMA_HOST` / `base_url` (adiciona `http://` se sem esquema e remove `/api`)."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return DEFAULT_OLLAMA_BASE_URL
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    cleaned = cleaned.rstrip("/")
    for suffix in ("/api", "/v1"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip("/")
    # `OLLAMA_HOST=0.0.0.0:11434` é comum no servidor; como cliente conectamos em 127.0.0.1
    cleaned = re.sub(r"://0\.0\.0\.0(?=:|$|/)", "://127.0.0.1", cleaned)
    return cleaned


def fetch_ollama_models(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Consulta `GET /api/tags` em uma instância Ollama local ou em cloud particular."""
    resolved_base = normalize_ollama_base_url(base_url)
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    try:
        with httpx.Client(
            base_url=resolved_base,
            headers=headers,
            timeout=timeout,
            transport=transport,
        ) as client:
            resp = client.get("/api/tags")
    except httpx.HTTPError as exc:
        raise LLMConfigurationError(
            f"Falha ao conectar ao servidor Ollama em {resolved_base}: {exc}"
        ) from exc

    if resp.status_code in (401, 403):
        raise LLMConfigurationError(
            f"Acesso negado pelo servidor Ollama em {resolved_base} (HTTP {resp.status_code}). "
            "Configure OLLAMA_API_KEY ou FF_JOBS_LLM_API_KEY caso sua cloud exija autenticação."
        )
    if resp.status_code >= 400:
        raise LLMConfigurationError(
            f"Erro HTTP {resp.status_code} ao listar modelos Ollama em {resolved_base}: "
            f"{resp.text[:400]}"
        )
    data = resp.json()
    models = data.get("models", []) if isinstance(data, dict) else []
    return [m for m in models if isinstance(m, dict)]


class LLMError(Exception):
    """Erro base da camada de síntese via LLM."""


class LLMConfigurationError(LLMError):
    """Configuração, modelo inválido ou chave de API ausente/recusada."""


class LLMQuotaExceededError(LLMError):
    """Cota ou rate limit (HTTP 429) esgotado no provedor LLM após retries/fallbacks."""


class LLMOutputValidationError(LLMError):
    """Saída do LLM violou o schema JSON estrito do Pydantic."""


EMAIL_CLASSIFIER_PROMPT_VERSION: Final[str] = "llm-v1"


class LLMEmailClassificationOutput(StrictSchema):
    """Saída JSON estrita esperada do LLM ao classificar um e-mail de recrutamento."""

    category: EmailCategory
    evidence_quote: str
    confidence: float = Field(ge=0.0, le=1.0)
    company: str | None = None
    role: str | None = None
    event_date: str | None = None
    next_step: str | None = None


class _LLMJobSpecExtraction(StrictSchema):
    """Contrato JSON estrito de extração técnica no LLM (isolado de `salary_info`)."""

    hard_blockers: list[NonBlankStr] = Field(default_factory=list)
    must_haves: list[NonBlankStr] = Field(default_factory=list)
    nice_to_haves: list[NonBlankStr] = Field(default_factory=list)
    detected_language: Literal["pt", "en"] = "pt"

    @field_validator("detected_language", mode="before")
    @classmethod
    def _normalize_language(cls, value: object) -> object:
        return JobSpec._normalize_language(value)


@runtime_checkable
class LLMClient(Protocol):
    """Protocolo limpo para extração de `JobSpec`, síntese de `CVData` e triagem de e-mail."""

    def extract_job_spec(
        self,
        *,
        job_payload: Mapping[str, Any],
        evidence_graph: EvidenceGraph,
        candidate_context: Mapping[str, Any] | None = None,
    ) -> JobSpec:
        """Analisa o anúncio da vaga e retorna `JobSpec` estrito."""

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
        """Gera ou corrige `CVData` em JSON estrito sem jamais tocar em arquivos `.tex`."""

    def classify_recruitment_email(
        self,
        *,
        envelope: RawEmailEnvelope,
        thread_context: Sequence[Mapping[str, Any]] = (),
        known_companies: Sequence[str] = (),
    ) -> EmailClassification:
        """Classifica e-mail de recrutamento em JSON estrito com `temperature=0.0`."""


def to_strict_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Converte o JSON Schema do Pydantic v2 para o formato estrito de Structured Outputs."""
    schema = copy.deepcopy(model_cls.model_json_schema())

    def _enforce_strict(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" or "properties" in node:
                props = node.get("properties", {})
                if isinstance(props, dict):
                    node["additionalProperties"] = False
                    node["required"] = list(props.keys())
            for key, child in list(node.items()):
                if key == "default":
                    node.pop("default", None)
                else:
                    _enforce_strict(child)
        elif isinstance(node, list):
            for elem in node:
                _enforce_strict(elem)

    _enforce_strict(schema)
    return schema


def to_gemini_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Gera JSON Schema enxuto com `$defs` resolvidos inline para `responseJsonSchema` do Gemini."""
    raw_schema = copy.deepcopy(model_cls.model_json_schema())
    defs: dict[str, Any] = raw_schema.pop("$defs", {})

    def _resolve_and_clean(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                ref_target = str(node["$ref"])
                prefix = "#/$defs/"
                if ref_target.startswith(prefix):
                    def_name = ref_target.removeprefix(prefix)
                    if def_name in defs:
                        return _resolve_and_clean(copy.deepcopy(defs[def_name]))
            cleaned: dict[str, Any] = {}
            for key, val in node.items():
                if key in (
                    "title",
                    "default",
                    "$defs",
                    "minItems",
                    "maxItems",
                    "minLength",
                    "maxLength",
                ):
                    continue
                cleaned[key] = _resolve_and_clean(val)
            return cleaned
        if isinstance(node, list):
            return [_resolve_and_clean(item) for item in node]
        return node

    resolved = _resolve_and_clean(raw_schema)
    return resolved if isinstance(resolved, dict) else raw_schema


def _compact_job_payload(
    job_payload: Mapping[str, Any],
    *,
    include_salary: bool = True,
) -> dict[str, Any]:
    """Filtra metadados supérfluos do catálogo para reduzir consumo de input tokens."""
    compact: dict[str, Any] = {}
    for key in _RELEVANT_JOB_KEYS:
        if not include_salary and key == "salary":
            continue
        val = job_payload.get(key)
        if val is None or val == "" or val == [] or val == {}:
            continue
        if key == "company" and isinstance(val, dict):
            company_name = val.get("name")
            if company_name:
                compact["company"] = company_name
            continue
        compact[key] = val

    description = job_payload.get("description") or job_payload.get("description_md")
    if isinstance(description, str) and description.strip():
        compact["description"] = description.strip()

    if not compact:
        fallback = dict(job_payload)
        if not include_salary:
            for sal_key in (
                "salary",
                "salary_min",
                "salary_max",
                "salary_currency",
                "salary_interval",
                "salary_info",
            ):
                fallback.pop(sal_key, None)
        return fallback
    return compact


def _compact_evidence_items(evidence_graph: EvidenceGraph) -> list[dict[str, Any]]:
    """Envia apenas `(id, term, source_type, repo)` ao LLM, omitindo ponteiros longos."""
    items: list[dict[str, Any]] = []
    for item in evidence_graph.items:
        entry: dict[str, Any] = {
            "id": item.id,
            "term": item.term,
            "source_type": item.source_type,
        }
        if item.repo:
            entry["repo"] = item.repo
        items.append(entry)
    return items


def _compact_candidate_profile(
    candidate_context: Mapping[str, Any] | None,
    evidence_graph: EvidenceGraph,
) -> dict[str, Any]:
    """Extrai perfil enxuto do candidato (localização e fatos) para evitar falsos blockers."""
    profile: dict[str, Any] = {}
    if isinstance(candidate_context, Mapping):
        locations: list[str] = []
        experiences = candidate_context.get("experiences")
        if isinstance(experiences, list):
            for exp in experiences:
                if isinstance(exp, Mapping):
                    loc = exp.get("location")
                    if isinstance(loc, str) and loc.strip() and loc.strip() not in locations:
                        locations.append(loc.strip())
        if locations:
            profile["locations"] = locations

        education = candidate_context.get("education")
        if isinstance(education, list):
            edu_summaries = [
                f"{e.get('degree', '')} - {e.get('institution', '')}".strip(" -")
                for e in education
                if isinstance(e, Mapping)
            ]
            edu_summaries = [s for s in edu_summaries if s]
            if edu_summaries:
                profile["education"] = edu_summaries

    declared_facts = [
        item.term for item in evidence_graph.items if item.source_type == "declared_metric"
    ]
    if declared_facts:
        profile["declared_facts"] = declared_facts

    return profile


def _build_job_spec_prompts(
    job_payload: Mapping[str, Any],
    evidence_graph: EvidenceGraph,
    candidate_context: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    known_terms = sorted(
        {item.term for item in evidence_graph.items if item.source_type == "code_authored"}
    )
    candidate_profile = _compact_candidate_profile(candidate_context, evidence_graph)
    system_prompt = (
        "Você é um analisador técnico determinístico de vagas de engenharia de software. "
        "Extraia exclusivamente em JSON aderente ao schema JobSpec:\n"
        "- hard_blockers: liste APENAS barreiras eliminatórias reais que INCOMPATIBILIZAM a vaga "
        "com o perfil do candidato em candidate_profile (ex.: cidadania/visto/residência "
        "obrigatória fora do Brasil/LATAM como 'US citizen only' ou 'must reside in US/EU', "
        "trabalho presencial exclusivo fora da cidade do candidato, ou idioma exigido que o "
        "candidato não possui). NUNCA inclua em hard_blockers requisitos que o candidato já "
        "atende (ex.: residir no Brasil/LATAM, trabalhar remoto do Brasil, proficiência em "
        "inglês quando o perfil declara Inglês avançado/C1, ou requisitos técnicos/anos de "
        "experiência). Se não houver barreira incompatível com o candidato, retorne lista vazia.\n"
        "- must_haves: lista concisa de tecnologias e competências técnicas ATÔMICAS e "
        "obrigatórias (1 a 3 palavras por item, sem frases longas, sem 'X+ years of', sem "
        "soft skills, sem idioma e sem localização). Sempre que um requisito técnico "
        "corresponder a um termo em candidate_verified_terms, USE EXATAMENTE o mesmo nome "
        "listado em candidate_verified_terms (ex.: 'Python', 'Java', 'Kotlin', 'Spring Boot', "
        "'PostgreSQL', 'SQL', 'AWS', 'Docker', 'Terraform').\n"
        "- nice_to_haves: diferenciais técnicos atômicos (mesma regra de granularidade e uso "
        "dos nomes de candidate_verified_terms).\n"
        "- detected_language: 'pt' ou 'en' conforme o idioma predominante do anúncio."
    )
    user_payload: dict[str, Any] = {
        "job": _compact_job_payload(job_payload),
        "candidate_verified_terms": known_terms,
    }
    if candidate_profile:
        user_payload["candidate_profile"] = candidate_profile
    user_prompt = json.dumps(
        user_payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return system_prompt, user_prompt


def compute_synergistic_skills(
    job_payload: Mapping[str, Any],
    job_spec: JobSpec,
    evidence_graph: EvidenceGraph,
) -> list[str]:
    """Retorna skills verificadas no grafo que possuem match direto com a vaga."""
    candidate_raw_terms: list[str] = [
        *job_spec.must_haves,
        *job_spec.nice_to_haves,
    ]
    for key in ("skills_principais", "skills_diferenciais", "skills"):
        raw_val = job_payload.get(key)
        if isinstance(raw_val, list):
            for entry in raw_val:
                if isinstance(entry, str) and entry.strip():
                    candidate_raw_terms.append(entry.strip())

    seen_norms: set[str] = set()
    matched_terms: list[str] = []
    for raw_term in candidate_raw_terms:
        norm = normalize_term(raw_term)
        if not norm or norm in seen_norms:
            continue
        matches = evidence_graph.find_by_term(raw_term, only_code_authored=True)
        if matches:
            seen_norms.add(norm)
            matched_terms.append(matches[0].term)
    return matched_terms


def find_english_proficiency_evidence(evidence_graph: EvidenceGraph) -> EvidenceItem | None:
    """Retorna a evidência declarada de nível de proficiência em inglês, se presente no grafo."""
    for item in evidence_graph.items:
        if is_english_proficiency_term(item.term):
            return item
    return None


def _build_cv_synthesis_prompts(
    *,
    job_payload: Mapping[str, Any],
    job_spec: JobSpec,
    evidence_graph: EvidenceGraph,
    candidate_context: Mapping[str, Any] | None,
    gate_errors: Sequence[str],
    previous_cv_data: CVData | None,
) -> tuple[str, str]:
    synergistic_skills = compute_synergistic_skills(job_payload, job_spec, evidence_graph)
    english_evidence = find_english_proficiency_evidence(evidence_graph)
    english_example = (
        "English (C1)" if job_spec.detected_language == "en" else "Inglês Avançado (C1)"
    )

    system_prompt = (
        "Você é um motor de síntese estruturada de currículos ATS-friendly. "
        "Você NUNCA escreve comandos LaTeX (como \\textbf, \\item ou %). Produza apenas texto "
        "puro dentro do JSON estrito CVData obedecendo TODAS as regras:\n"
        "1. Todo skill, bullet e projeto DEVE referenciar um 'evidence_ref' existente em "
        "evidence_graph_items.\n"
        "2. É estritamente PROIBIDO citar qualquer tecnologia ausente de evidence_graph_items; "
        "registre requisitos sem evidência em 'unsupported_requirements'.\n"
        f"3. Professional Summary (`summary`): parágrafo único e denso com EXATAMENTE entre "
        f"{MIN_SUMMARY_CHARS} e {MAX_SUMMARY_CHARS} caracteres (no máximo {MAX_SUMMARY_LINES} "
        "linhas no A4), destacando senioridade, stack principal com sinergia à vaga, domínios "
        "arquiteturais e impacto mensurável.\n"
        "4. Skills (`skills`): inclua TODAS as skills presentes em `synergistic_verified_skills` "
        "(com `highlight: true`) mais demais skills do `evidence_graph_items` com sinergia à vaga. "
        "Quando `english_proficiency_evidence` estiver presente, inclua OBRIGATORIAMENTE o nível "
        f"de proficiência em inglês na última categoria de `skills` (ex.: '{english_example}' "
        "no idioma do currículo), referenciando `english_proficiency_evidence.id`.\n"
        f"5. Professional Experience (`experiences`): máximo de 3 experiências; CADA experiência "
        f"DEVE conter entre {MIN_EXPERIENCE_BULLETS} e {MAX_EXPERIENCE_BULLETS} bullets "
        "(preferencialmente 3 bullets por experiência para equilíbrio em 1 página A4), "
        "descrevendo atuação arquitetural, tecnologias verificadas e resultados mensuráveis "
        "(combine métricas `metric:*` e evidências técnicas `code:*`).\n"
        f"6. Projects (`projects`): máximo de 3 projetos; cada `project.summary` deve ter NO "
        f"MÁXIMO {MAX_PROJECT_SUMMARY_CHARS} caracteres em uma única linha; para todo projeto "
        "cujo repositório conste em `project_repositories`, preencha `url` com a URL exata de "
        "`project_repositories` e `link_label` como 'GitHub'.\n"
        "7. O currículo completo DEVE caber em exatamente 1 página A4 sem Overfull.\n"
        "8. Use o idioma indicado em job_spec.detected_language ('pt' ou 'en')."
    )
    payload: dict[str, Any] = {
        "job": _compact_job_payload(job_payload, include_salary=False),
        "job_spec": job_spec.model_dump(mode="json", exclude={"salary_info"}),
        "synergistic_verified_skills": synergistic_skills,
        "evidence_graph_items": _compact_evidence_items(evidence_graph),
        "candidate_context": dict(candidate_context or {}),
    }
    if english_evidence is not None:
        payload["english_proficiency_evidence"] = {
            "id": english_evidence.id,
            "term": english_evidence.term,
        }
    if evidence_graph.repos_urls:
        payload["project_repositories"] = dict(evidence_graph.repos_urls)
    if gate_errors:
        payload["retry_instructions"] = (
            "A tentativa anterior falhou nos gates de verificação. Corrija TODOS os erros abaixo "
            "(respeite 400-600 chars e <= 5 linhas no summary, 2-5 bullets por experiência, "
            "inclua todas as skills sinérgicas e nível de inglês em skills, preencha URLs GitHub "
            "dos projetos, compacte textos em caso de Overfull/ >1 página, remova termos sem "
            "evidência e respeite <= 150 caracteres em project.summary):"
        )
        payload["gate_errors"] = list(gate_errors)
    if previous_cv_data is not None:
        payload["previous_cv_data"] = previous_cv_data.model_dump(mode="json")

    return system_prompt, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _build_email_classification_prompts(
    *,
    envelope: RawEmailEnvelope,
    thread_context: Sequence[Mapping[str, Any]],
    known_companies: Sequence[str],
) -> tuple[str, str, str]:
    """Monta prompts PII-safe e retorna `(system_prompt, user_prompt, prompt_sha256)`."""
    system_prompt = (
        "Você é um classificador determinístico de e-mails de recrutamento (PT-BR e EN). "
        "Classifique o e-mail exclusivamente em uma das categorias de EmailCategory:\n"
        "- APPLICATION_SENT: confirmação de recebimento de candidatura.\n"
        "- ASSESSMENT: convite ou envio de teste técnico, desafio ou avaliação.\n"
        "- INTERVIEW: convite, agendamento ou confirmação de entrevista/conversa técnica ou RH.\n"
        "- OFFER: proposta formal ou oferta de emprego.\n"
        "- REJECTION: recusa, negativa ou encerramento sem avanço do candidato.\n"
        "- OTHER_UPDATE: atualização operacional relevante (ex.: cancelamento/reagendamento, "
        "dúvida de recrutador, pedido de documentos) sem mudar a etapa para oferta/rejeição.\n"
        "- NOT_RECRUITMENT: alertas genéricos de vagas, newsletters, OTPs, faturas, spam ou "
        "e-mails sem relação com uma candidatura real do usuário.\n\n"
        "REGRAS OBRIGATÓRIAS:\n"
        "1. Para qualquer categoria diferente de NOT_RECRUITMENT, `evidence_quote` DEVE ser "
        "uma citação literal e exata copiada do campo `subject`, `body_sanitized` ou "
        "`calendar_invites` que comprova a classificação. Nunca invente ou parafraseie.\n"
        "2. Seja conservador em `confidence` (0.0 a 1.0). Em caso de dúvida, reduza a confiança.\n"
        "3. Retorne `company`, `role`, `event_date` (ISO-8601 se presente) e `next_step` como "
        "null quando não houver evidência clara."
    )
    prompt_sha256 = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()

    sanitized_thread: list[dict[str, Any]] = []
    for item in thread_context:
        entry: dict[str, Any] = {}
        for key in ("received_at", "sender", "subject", "category", "company", "role", "snippet"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                entry[key] = scrub_pii(val.strip())[:400]
        if entry:
            sanitized_thread.append(entry)

    sanitized_invites = [
        {
            "method": inv.method,
            "summary": scrub_pii(inv.summary) if inv.summary else None,
            "dtstart": inv.dtstart,
            "organizer": inv.organizer,
            "status": inv.status,
        }
        for inv in envelope.calendar_invites
    ]

    payload: dict[str, Any] = {
        "email": {
            "sender": envelope.sender,
            "sender_name": scrub_pii(envelope.sender_name) if envelope.sender_name else None,
            "dkim_domain": envelope.dkim_domain,
            "received_at": envelope.received_at,
            "subject": scrub_pii(envelope.subject),
            "calendar_invites": sanitized_invites,
            "body_sanitized": scrub_pii(envelope.body_sanitized)[:8000],
        },
        "thread_context": sanitized_thread[-5:],
        "known_companies": sorted({c.strip() for c in known_companies if c and c.strip()})[:100],
    }
    user_prompt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return system_prompt, user_prompt, prompt_sha256


def _is_unrecoverable_model_quota_429(response: httpx.Response) -> bool:
    """Detecta 429 de cota zero no modelo (`limit: 0`) ou esgotamento diário/faturamento."""
    text = response.text
    if re.search(r"limit:\s*0\b", text, flags=re.IGNORECASE):
        return True
    if re.search(
        r"(?:PerDay|per_day|insufficient_quota|billing_not_active)",
        text,
        flags=re.IGNORECASE,
    ):
        return True
    return False


def _parse_llm_retry_delay_seconds(
    response: httpx.Response,
    attempt: int,
    max_backoff_seconds: float,
) -> float:
    """Extrai espera de `Retry-After` ou `RetryInfo.retryDelay` do Gemini com teto seguro."""
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(max(0.0, float(retry_after.strip())), max_backoff_seconds)
        except ValueError:
            pass

    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            details = err_obj.get("details")
            if isinstance(details, list):
                for item in details:
                    if isinstance(item, dict) and isinstance(item.get("retryDelay"), str):
                        raw_delay = item["retryDelay"].strip().rstrip("s")
                        try:
                            return min(max(0.0, float(raw_delay)), max_backoff_seconds)
                        except ValueError:
                            pass
            msg = str(err_obj.get("message") or "")
            retry_in_match = re.search(r"retry in\s+([0-9]+(?:\.[0-9]+)?)s", msg, re.IGNORECASE)
            if retry_in_match:
                return min(max(0.0, float(retry_in_match.group(1))), max_backoff_seconds)

    fallback = float(2 ** (attempt + 1))
    return min(fallback, max_backoff_seconds)


class StructuredHTTPLLMClient:
    """Cliente HTTP configurável (`openai`, `gemini`, `claude` ou `ollama`) com JSON estrito."""

    def __init__(
        self,
        *,
        provider: ProviderName | Literal["anthropic"] = "openai",
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        temperature: float = 0.0,
        thinking_level: str | None = DEFAULT_GEMINI_THINKING_LEVEL,
        anthropic_version: str = DEFAULT_ANTHROPIC_VERSION,
        max_tokens: int = DEFAULT_CLAUDE_MAX_TOKENS,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries_429: int = 2,
        max_retries_timeout: int = 1,
        max_backoff_seconds: float = 45.0,
        allow_fallback: bool | None = None,
    ) -> None:
        normalized_provider = normalize_provider_name(provider)
        clean_key = (api_key or "").strip()
        if normalized_provider in ("openai", "gemini", "claude") and not clean_key:
            raise LLMConfigurationError(
                f"Chave de API obrigatória ausente para o provedor {normalized_provider!r}."
            )

        self.provider: ProviderName = normalized_provider
        self._api_key = clean_key
        self.temperature = temperature
        self._max_tokens = max(256, max_tokens)
        cleaned_thinking = (thinking_level or "").strip().upper()
        self.thinking_level: str | None = (
            None if cleaned_thinking in ("", "OFF", "NONE") else cleaned_thinking
        )
        self._sleep_fn = sleep_fn
        self._max_retries_429 = max(0, max_retries_429)
        self._max_retries_timeout = max(0, max_retries_timeout)
        self._max_backoff_seconds = max(0.1, max_backoff_seconds)
        self._explicit_model = bool(model and model.strip())
        self._allow_fallback = (
            (not self._explicit_model) if allow_fallback is None else bool(allow_fallback)
        )
        self._unusable_models: set[str] = set()
        self.last_call_metadata: LLMCallMetadata | None = None
        self.last_job_spec_call: LLMCallMetadata | None = None
        self.last_synthesize_cv_call: LLMCallMetadata | None = None

        default_http_timeout = httpx.Timeout(
            DEFAULT_LLM_READ_TIMEOUT,
            connect=DEFAULT_LLM_CONNECT_TIMEOUT,
        )

        if self.provider == "openai":
            raw_openai_model = (model or DEFAULT_OPENAI_MODEL).strip()
            self.model = resolve_openai_model_name(raw_openai_model)
            resolved_base = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
            resolved_timeout: float | httpx.Timeout = (
                default_http_timeout if timeout is None else timeout
            )
            headers = {
                "Authorization": f"Bearer {clean_key}",
                "Content-Type": "application/json",
            }
        elif self.provider == "gemini":
            raw_model = (model or DEFAULT_GEMINI_MODEL).strip()
            self.model = resolve_gemini_model_name(raw_model)
            resolved_base = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
            resolved_timeout = default_http_timeout if timeout is None else timeout
            headers = {
                "x-goog-api-key": clean_key,
                "Content-Type": "application/json",
            }
        elif self.provider == "claude":
            raw_claude_model = (model or DEFAULT_CLAUDE_MODEL).strip()
            self.model = resolve_claude_model_name(raw_claude_model)
            resolved_base = (base_url or DEFAULT_CLAUDE_BASE_URL).rstrip("/")
            if resolved_base.endswith("/v1"):
                resolved_base = resolved_base[:-3].rstrip("/")
            resolved_timeout = default_http_timeout if timeout is None else timeout
            headers = {
                "x-api-key": clean_key,
                "anthropic-version": anthropic_version.strip() or DEFAULT_ANTHROPIC_VERSION,
                "Content-Type": "application/json",
            }
        else:
            resolved_base = normalize_ollama_base_url(base_url)
            resolved_timeout = (
                httpx.Timeout(DEFAULT_OLLAMA_TIMEOUT, connect=DEFAULT_LLM_CONNECT_TIMEOUT)
                if timeout is None
                else timeout
            )
            raw_ollama_model = (model or "").strip()
            if not raw_ollama_model:
                available = self._discover_ollama_model_names(
                    resolved_base, clean_key, transport
                )
                hint = (
                    f" Modelos encontrados em {resolved_base}: {', '.join(available)}."
                    if available
                    else f" Nenhum modelo listado em {resolved_base} (use 'ollama pull <modelo>')."
                )
                raise LLMConfigurationError(
                    "Modelo Ollama não especificado. Defina FF_JOBS_LLM_MODEL ou passe "
                    f"'--model <nome>'.{hint}"
                )
            self.model = raw_ollama_model
            headers = {"Content-Type": "application/json"}
            if clean_key:
                headers["Authorization"] = f"Bearer {clean_key}"

        self.requested_model: str = self.model
        self.base_url = resolved_base
        self._client = httpx.Client(
            base_url=resolved_base,
            headers=headers,
            timeout=resolved_timeout,
            transport=transport,
        )

    @staticmethod
    def _discover_ollama_model_names(
        base_url: str,
        api_key: str,
        transport: httpx.BaseTransport | None,
    ) -> list[str]:
        try:
            models = fetch_ollama_models(
                base_url=base_url,
                api_key=api_key or None,
                timeout=5.0,
                transport=transport,
            )
            return [str(m["name"]) for m in models if m.get("name")]
        except LLMConfigurationError:
            return []

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> StructuredHTTPLLMClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _post_with_retry_429(
        self,
        path: str,
        json_body: Mapping[str, Any],
    ) -> httpx.Response:
        attempt_429 = 0
        attempt_timeout = 0
        while True:
            try:
                resp = self._client.post(path, json=json_body)
            except httpx.TimeoutException as exc:
                if attempt_timeout < self._max_retries_timeout:
                    attempt_timeout += 1
                    self._sleep_fn(min(2.0 * attempt_timeout, self._max_backoff_seconds))
                    continue
                raise LLMConfigurationError(
                    f"Timeout ao chamar provedor {self.provider!r} "
                    f"em {self.base_url}{path}: {exc} "
                    "(aumente --llm-timeout / FF_JOBS_LLM_TIMEOUT ou troque de modelo)."
                ) from exc
            except httpx.HTTPError as exc:
                raise LLMConfigurationError(
                    f"Falha de conexão ao chamar provedor {self.provider!r} "
                    f"em {self.base_url}{path}: {exc}"
                ) from exc
            if resp.status_code != 429:
                return resp
            if _is_unrecoverable_model_quota_429(resp) or attempt_429 >= self._max_retries_429:
                return resp
            delay = _parse_llm_retry_delay_seconds(
                resp,
                attempt_429,
                self._max_backoff_seconds,
            )
            attempt_429 += 1
            self._sleep_fn(delay)

    def _build_candidate_models(self, fallback_chain: tuple[str, ...]) -> tuple[str, ...]:
        if not self._allow_fallback:
            return (self.model,)
        ordered = (self.model, *(m for m in fallback_chain if m != self.model))
        usable = tuple(m for m in ordered if m not in self._unusable_models)
        return usable or ordered

    def _call_structured(
        self,
        *,
        schema_name: str,
        model_cls: type[TModel],
        system_prompt: str,
        user_prompt: str,
        temperature_override: float | None = None,
        wire_schema_cls: type[BaseModel] | None = None,
    ) -> TModel:
        effective_schema_cls = wire_schema_cls or model_cls
        strict_schema = to_strict_json_schema(effective_schema_cls)
        effective_temperature = (
            self.temperature if temperature_override is None else float(temperature_override)
        )
        actual_model = self.model
        tried_models: list[str] = []

        if self.provider == "openai":
            candidate_models = self._build_candidate_models(DEFAULT_OPENAI_FALLBACK_MODELS)
            response: httpx.Response | None = None
            tried_details: list[str] = []
            last_timeout_err: LLMConfigurationError | None = None
            last_429_response: httpx.Response | None = None

            for candidate_model in candidate_models:
                tried_models.append(candidate_model)
                request_body: dict[str, Any] = {
                    "model": candidate_model,
                    "temperature": effective_temperature,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema_name,
                            "strict": True,
                            "schema": strict_schema,
                        },
                    },
                }
                try:
                    resp = self._post_with_retry_429("/chat/completions", request_body)
                except LLMConfigurationError as exc:
                    if "Timeout ao chamar provedor" in str(exc) and self._allow_fallback:
                        tried_details.append(f"{candidate_model} (timeout)")
                        last_timeout_err = exc
                        continue
                    raise

                # Modelos reasoning da OpenAI podem rejeitar temperature explícito com HTTP 400
                if resp.status_code == 400 and "temperature" in resp.text.lower():
                    no_temp_body = {k: v for k, v in request_body.items() if k != "temperature"}
                    resp = self._post_with_retry_429("/chat/completions", no_temp_body)

                tried_details.append(f"{candidate_model} (HTTP {resp.status_code})")
                response = resp
                if resp.status_code == 429:
                    last_429_response = resp
                    if self._allow_fallback and _is_unrecoverable_model_quota_429(resp):
                        self._unusable_models.add(candidate_model)
                elif resp.status_code == 404 and self._allow_fallback:
                    self._unusable_models.add(candidate_model)
                if resp.status_code in (404, 429, 503, 504) and self._allow_fallback:
                    continue
                self.model = candidate_model
                actual_model = candidate_model
                break

            models_info = ", ".join(tried_details)
            if response is None:
                if last_timeout_err is not None:
                    raise LLMConfigurationError(
                        f"Timeout em toda a cadeia OpenAI ([{models_info}]): {last_timeout_err}"
                    ) from last_timeout_err
                raise LLMConfigurationError("Nenhuma resposta obtida do provedor OpenAI.")
            if response.status_code == 429 or (
                response.status_code == 404
                and self._allow_fallback
                and last_429_response is not None
            ):
                quota_resp = response if response.status_code == 429 else last_429_response
                assert quota_resp is not None
                raise LLMQuotaExceededError(
                    f"Cota/rate limit excedido no provedor OpenAI-compatível (429; modelos "
                    f"tentados: [{models_info}]): {quota_resp.text[:1200]}"
                )
            if response.status_code in (401, 403, 404):
                raise LLMConfigurationError(
                    f"Erro HTTP {response.status_code} de configuração/modelo no provedor "
                    f"OpenAI-compatível (modelos tentados: [{models_info}]): "
                    f"{response.text[:1200]}"
                )
            if response.status_code >= 400:
                raise LLMError(
                    f"Erro HTTP {response.status_code} no provedor OpenAI-compatível "
                    f"(modelos tentados: [{models_info}]): {response.text[:1200]}"
                )
            data = response.json()
            try:
                raw_content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMOutputValidationError(
                    f"Resposta sem choices[0].message.content do provedor LLM: {data!r}"
                ) from exc
        elif self.provider == "claude":
            # Anthropic Messages API (/v1/messages) com Structured Outputs via output_config.format
            claude_schema = to_strict_json_schema(effective_schema_cls)
            candidate_models = self._build_candidate_models(DEFAULT_CLAUDE_FALLBACK_MODELS)
            response = None
            tried_details = []
            last_timeout_err = None
            last_429_response = None

            for candidate_model in candidate_models:
                tried_models.append(candidate_model)
                request_body = {
                    "model": candidate_model,
                    "max_tokens": self._max_tokens,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                    "output_config": {
                        "format": {
                            "type": "json_schema",
                            "schema": claude_schema,
                        }
                    },
                }
                if temperature_override is not None:
                    request_body["temperature"] = effective_temperature
                try:
                    resp = self._post_with_retry_429("/v1/messages", request_body)
                except LLMConfigurationError as exc:
                    if "Timeout ao chamar provedor" in str(exc) and self._allow_fallback:
                        tried_details.append(f"{candidate_model} (timeout)")
                        last_timeout_err = exc
                        continue
                    raise

                tried_details.append(f"{candidate_model} (HTTP {resp.status_code})")
                response = resp
                if resp.status_code == 429:
                    last_429_response = resp
                    if self._allow_fallback and _is_unrecoverable_model_quota_429(resp):
                        self._unusable_models.add(candidate_model)
                elif resp.status_code == 404 and self._allow_fallback:
                    self._unusable_models.add(candidate_model)
                if resp.status_code in (404, 429, 503, 504, 529) and self._allow_fallback:
                    continue
                self.model = candidate_model
                actual_model = candidate_model
                break

            models_info = ", ".join(tried_details)
            if response is None:
                if last_timeout_err is not None:
                    raise LLMConfigurationError(
                        f"Timeout em toda a cadeia Claude ([{models_info}]): {last_timeout_err}"
                    ) from last_timeout_err
                raise LLMConfigurationError("Nenhuma resposta obtida do provedor Claude.")
            if response.status_code == 429 or (
                response.status_code == 404
                and self._allow_fallback
                and last_429_response is not None
            ):
                quota_resp = response if response.status_code == 429 else last_429_response
                assert quota_resp is not None
                raise LLMQuotaExceededError(
                    f"Cota/rate limit excedido no provedor Claude (429; modelos tentados: "
                    f"[{models_info}]): {quota_resp.text[:1200]}"
                )
            if response.status_code in (401, 403, 404):
                raise LLMConfigurationError(
                    f"Erro HTTP {response.status_code} de configuração/modelo no provedor Claude "
                    f"(modelos tentados: [{models_info}]; ajuste FF_JOBS_LLM_MODEL se necessário): "
                    f"{response.text[:1200]}"
                )
            if response.status_code >= 400:
                raise LLMError(
                    f"Erro HTTP {response.status_code} no provedor Claude "
                    f"(modelos tentados: [{models_info}]): {response.text[:1200]}"
                )
            data = response.json()
            try:
                content_blocks = data["content"]
                text_blocks = [
                    block["text"]
                    for block in content_blocks
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
                raw_content = text_blocks[-1]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMOutputValidationError(
                    f"Resposta sem content[*].text do provedor Claude: {data!r}"
                ) from exc
        elif self.provider == "ollama":
            # API nativa do Ollama (/api/chat) com Structured Outputs via campo `format`
            tried_models.append(self.model)
            actual_model = self.model
            ollama_schema = to_gemini_json_schema(effective_schema_cls)
            request_body = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": False,
                "format": ollama_schema,
                "options": {
                    "temperature": effective_temperature,
                },
            }
            response = self._post_with_retry_429("/api/chat", request_body)
            if response.status_code == 429:
                raise LLMQuotaExceededError(
                    f"Cota/rate limit excedido no servidor Ollama ({self.base_url}, "
                    f"model={self.model!r}): {response.text[:1200]}"
                )
            if response.status_code in (401, 403):
                raise LLMConfigurationError(
                    f"Acesso negado pelo servidor Ollama em {self.base_url} "
                    f"(HTTP {response.status_code}). Defina OLLAMA_API_KEY ou "
                    f"FF_JOBS_LLM_API_KEY se sua cloud exigir token Bearer."
                )
            if response.status_code == 404:
                raise LLMConfigurationError(
                    f"Modelo ou rota não encontrada no servidor Ollama em {self.base_url} "
                    f"(model={self.model!r}, HTTP 404): {response.text[:600]}"
                )
            if response.status_code >= 400:
                raise LLMError(
                    f"Erro HTTP {response.status_code} no servidor Ollama ({self.base_url}): "
                    f"{response.text[:1200]}"
                )
            data = response.json()
            try:
                raw_content = data["message"]["content"]
            except (KeyError, TypeError) as exc:
                raise LLMOutputValidationError(
                    f"Resposta sem message.content do servidor Ollama: {data!r}"
                ) from exc
            if isinstance(raw_content, str):
                # Remove eventual bloco <think>...</think> caso modelo de raciocínio o emita
                raw_content = re.sub(
                    r"^\s*<think>.*?</think>\s*",
                    "",
                    raw_content,
                    flags=re.DOTALL,
                )
        else:
            gemini_schema = to_gemini_json_schema(effective_schema_cls)
            base_gen_config: dict[str, Any] = {
                "responseMimeType": "application/json",
                "responseJsonSchema": gemini_schema,
            }
            if temperature_override is not None:
                base_gen_config["temperature"] = effective_temperature
            candidate_models = self._build_candidate_models(DEFAULT_GEMINI_FALLBACK_MODELS)
            response = None
            tried_details = []
            last_timeout_err = None
            last_429_response = None

            for candidate_model in candidate_models:
                tried_models.append(candidate_model)
                gen_config = dict(base_gen_config)
                if self.thinking_level and "gemma" not in candidate_model.lower():
                    gen_config["thinkingConfig"] = {"thinkingLevel": self.thinking_level}

                request_body = {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": gen_config,
                }
                model_path = f"/models/{candidate_model}:generateContent"
                try:
                    resp = self._post_with_retry_429(model_path, request_body)
                except LLMConfigurationError as exc:
                    if "Timeout ao chamar provedor" in str(exc) and self._allow_fallback:
                        tried_details.append(f"{candidate_model} (timeout)")
                        last_timeout_err = exc
                        continue
                    raise

                # Se um modelo não suportar thinkingConfig (HTTP 400), reenvia sem thinkingConfig
                if (
                    resp.status_code == 400
                    and "thinkingConfig" in gen_config
                    and "thinking" in resp.text.lower()
                ):
                    fallback_body = {
                        **request_body,
                        "generationConfig": dict(base_gen_config),
                    }
                    resp = self._post_with_retry_429(model_path, fallback_body)

                tried_details.append(f"{candidate_model} (HTTP {resp.status_code})")
                response = resp
                if resp.status_code == 429:
                    last_429_response = resp
                    if self._allow_fallback and _is_unrecoverable_model_quota_429(resp):
                        self._unusable_models.add(candidate_model)
                elif resp.status_code == 404 and self._allow_fallback:
                    self._unusable_models.add(candidate_model)
                if resp.status_code in (404, 429, 503, 504) and self._allow_fallback:
                    continue
                self.model = candidate_model
                actual_model = candidate_model
                break

            models_info = ", ".join(tried_details)
            if response is None:
                if last_timeout_err is not None:
                    raise LLMConfigurationError(
                        f"Timeout em toda a cadeia Gemini ([{models_info}]): {last_timeout_err}"
                    ) from last_timeout_err
                raise LLMConfigurationError("Nenhuma resposta obtida do provedor Gemini.")
            if response.status_code == 429 or (
                response.status_code == 404
                and self._allow_fallback
                and last_429_response is not None
            ):
                quota_resp = response if response.status_code == 429 else last_429_response
                assert quota_resp is not None
                raise LLMQuotaExceededError(
                    f"Cota/rate limit excedido no provedor Gemini (429; modelos tentados: "
                    f"[{models_info}]): {quota_resp.text[:1200]}"
                )
            if response.status_code in (401, 403, 404):
                raise LLMConfigurationError(
                    f"Erro HTTP {response.status_code} de configuração/modelo no provedor Gemini "
                    f"(modelos tentados: [{models_info}]; ajuste FF_JOBS_LLM_MODEL se necessário): "
                    f"{response.text[:1200]}"
                )
            if response.status_code >= 400:
                raise LLMError(
                    f"Erro HTTP {response.status_code} no provedor Gemini "
                    f"(modelos tentados: [{models_info}]): {response.text[:1200]}"
                )
            data = response.json()
            try:
                parts = data["candidates"][0]["content"]["parts"]
                non_thought_texts = [
                    part["text"]
                    for part in parts
                    if isinstance(part, dict)
                    and not part.get("thought")
                    and isinstance(part.get("text"), str)
                ]
                raw_content = non_thought_texts[-1] if non_thought_texts else parts[-1]["text"]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMOutputValidationError(
                    f"Resposta sem candidates[0].content.parts[*].text do Gemini: {data!r}"
                ) from exc

        try:
            if isinstance(raw_content, str):
                validated = model_cls.model_validate_json(raw_content)
            else:
                validated = model_cls.model_validate(raw_content)
        except ValidationError as exc:
            raise LLMOutputValidationError(
                f"Falha de validação Pydantic em {schema_name}: {exc}"
            ) from exc

        self.last_call_metadata = LLMCallMetadata(
            stage=schema_name,
            provider=self.provider,
            requested_model=self.requested_model,
            actual_model=actual_model,
            fallback_used=actual_model != self.requested_model,
            tried_models=tuple(tried_models),
        )
        return validated

    def extract_job_spec(
        self,
        *,
        job_payload: Mapping[str, Any],
        evidence_graph: EvidenceGraph,
        candidate_context: Mapping[str, Any] | None = None,
    ) -> JobSpec:
        self.last_job_spec_call = None
        sys_prompt, usr_prompt = _build_job_spec_prompts(
            job_payload,
            evidence_graph,
            candidate_context=candidate_context,
        )
        result = self._call_structured(
            schema_name="job_spec",
            model_cls=JobSpec,
            wire_schema_cls=_LLMJobSpecExtraction,
            system_prompt=sys_prompt,
            user_prompt=usr_prompt,
        )
        if self.last_call_metadata is not None:
            self.last_job_spec_call = replace(
                self.last_call_metadata,
                stage="extract_job_spec",
            )
        return result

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
        self.last_synthesize_cv_call = None
        sys_prompt, usr_prompt = _build_cv_synthesis_prompts(
            job_payload=job_payload,
            job_spec=job_spec,
            evidence_graph=evidence_graph,
            candidate_context=candidate_context,
            gate_errors=gate_errors,
            previous_cv_data=previous_cv_data,
        )
        result = self._call_structured(
            schema_name="cv_data",
            model_cls=CVData,
            system_prompt=sys_prompt,
            user_prompt=usr_prompt,
        )
        if self.last_call_metadata is not None:
            self.last_synthesize_cv_call = replace(
                self.last_call_metadata,
                stage="synthesize_cv",
            )
        return result

    def classify_recruitment_email(
        self,
        *,
        envelope: RawEmailEnvelope,
        thread_context: Sequence[Mapping[str, Any]] = (),
        known_companies: Sequence[str] = (),
    ) -> EmailClassification:
        """Classifica e-mail sanitizado via JSON Schema estrito com `temperature=0.0`."""
        sys_prompt, usr_prompt, prompt_sha256 = _build_email_classification_prompts(
            envelope=envelope,
            thread_context=thread_context,
            known_companies=known_companies,
        )
        raw_out = self._call_structured(
            schema_name="email_classification",
            model_cls=LLMEmailClassificationOutput,
            system_prompt=sys_prompt,
            user_prompt=usr_prompt,
            temperature_override=0.0,
        )
        return EmailClassification(
            category=raw_out.category,
            classifier_source="llm",
            classifier_version=f"{EMAIL_CLASSIFIER_PROMPT_VERSION}:{self.provider}/{self.model}",
            evidence_quote=raw_out.evidence_quote,
            confidence=raw_out.confidence,
            company=raw_out.company,
            role=raw_out.role,
            event_date=raw_out.event_date,
            next_step=raw_out.next_step,
            prompt_sha256=prompt_sha256,
        )


def create_llm_client_from_env(
    *,
    environ: Mapping[str, str] | None = None,
    provider_override: str | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
    timeout_override: float | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> StructuredHTTPLLMClient:
    """Instancia `StructuredHTTPLLMClient` via ambiente (`gemini`, `claude`, `openai`, `ollama`)."""
    env = environ if environ is not None else os.environ
    raw_provider = (
        provider_override.strip().lower()
        if provider_override and provider_override.strip()
        else env.get("FF_JOBS_LLM_PROVIDER", "").strip().lower()
    )

    if not raw_provider:
        if env.get("ANTHROPIC_API_KEY") or env.get("CLAUDE_API_KEY"):
            raw_provider = "claude"
        elif env.get("OPENAI_API_KEY") or env.get("FF_JOBS_LLM_API_KEY"):
            raw_provider = "openai"
        elif env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY"):
            raw_provider = "gemini"
        elif env.get("OLLAMA_HOST") or env.get("OLLAMA_API_KEY"):
            raw_provider = "ollama"
        else:
            raw_provider = "openai"

    provider = normalize_provider_name(raw_provider)

    raw_timeout = env.get("FF_JOBS_LLM_TIMEOUT", "").strip()
    timeout_val: float | None = timeout_override
    if timeout_val is None and raw_timeout:
        try:
            timeout_val = float(raw_timeout)
        except ValueError as exc:
            raise LLMConfigurationError(
                f"FF_JOBS_LLM_TIMEOUT inválido: {raw_timeout!r} (esperado número em segundos)."
            ) from exc

    thinking_level = (
        env.get("FF_JOBS_LLM_THINKING_LEVEL", "").strip() or DEFAULT_GEMINI_THINKING_LEVEL
    )
    anthropic_version = env.get("ANTHROPIC_VERSION", "").strip() or DEFAULT_ANTHROPIC_VERSION

    model = (
        model_override.strip()
        if model_override and model_override.strip()
        else env.get("FF_JOBS_LLM_MODEL", "").strip() or None
    )

    if provider == "openai":
        api_key = (env.get("FF_JOBS_LLM_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
        if not api_key:
            raise LLMConfigurationError(
                "Chave de API OpenAI ausente. Defina FF_JOBS_LLM_API_KEY ou OPENAI_API_KEY "
                "(ou use --provider gemini / --provider claude / --provider ollama)."
            )
        base_url = (
            base_url_override.strip()
            if base_url_override and base_url_override.strip()
            else env.get("FF_JOBS_LLM_BASE_URL", "").strip() or None
        )
    elif provider == "claude":
        api_key = (
            env.get("FF_JOBS_LLM_API_KEY")
            or env.get("ANTHROPIC_API_KEY")
            or env.get("CLAUDE_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise LLMConfigurationError(
                "Chave de API Claude ausente. Defina FF_JOBS_LLM_API_KEY, ANTHROPIC_API_KEY "
                "ou CLAUDE_API_KEY."
            )
        base_url = (
            base_url_override.strip()
            if base_url_override and base_url_override.strip()
            else env.get("FF_JOBS_LLM_BASE_URL", "").strip() or None
        )
    elif provider == "gemini":
        api_key = (
            env.get("FF_JOBS_LLM_API_KEY")
            or env.get("GEMINI_API_KEY")
            or env.get("GOOGLE_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise LLMConfigurationError(
                "Chave de API Gemini ausente. Defina FF_JOBS_LLM_API_KEY ou GEMINI_API_KEY."
            )
        base_url = (
            base_url_override.strip()
            if base_url_override and base_url_override.strip()
            else env.get("FF_JOBS_LLM_BASE_URL", "").strip() or None
        )
    else:
        # Provedor Ollama: suporta execução local sem chave ou cloud particular com Bearer token
        api_key = (env.get("FF_JOBS_LLM_API_KEY") or env.get("OLLAMA_API_KEY") or "").strip()
        base_url = (
            base_url_override.strip()
            if base_url_override and base_url_override.strip()
            else (
                env.get("FF_JOBS_LLM_BASE_URL", "").strip()
                or env.get("OLLAMA_HOST", "").strip()
                or DEFAULT_OLLAMA_BASE_URL
            )
        )

    return StructuredHTTPLLMClient(
        provider=provider,
        api_key=api_key or None,
        model=model,
        base_url=base_url,
        timeout=timeout_val,
        thinking_level=thinking_level,
        anthropic_version=anthropic_version,
        transport=transport,
        sleep_fn=sleep_fn,
    )
