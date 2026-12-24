"""Carregamento tipado de `filters.yaml`, `sources.yaml` e `email.yaml`."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field, field_validator

from ff_jobs.schemas import NonBlankStr, StrictSchema
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH

DEFAULT_FILTERS_CONFIG_PATH = Path("config/filters.yaml")
DEFAULT_SOURCES_CONFIG_PATH = Path("config/sources.yaml")
DEFAULT_EMAIL_CONFIG_PATH = Path("config/email.yaml")
DEFAULT_DB_PATH = Path("data/jobs.db")
DEFAULT_OUTPUT_DIR = Path("output")

DEFAULT_ATS_DOMAINS: tuple[str, ...] = (
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "ashbyhq.com",
    "workablemail.com",
    "gupy.io",
    "bamboohr.com",
    "smartrecruiters.com",
    "icims.com",
    "myworkday.com",
    "jobvite.com",
    "jazzhr.com",
    "recruitee.com",
    "breezy.hr",
    "rippling.com",
    "pinpointhq.com",
    "dover.com",
    "teamtailor.com",
    "comeet-notifications.com",
    "inhire.com.br",
    "solides.com.br",
    "kenoby.com",
)

DEFAULT_IGNORE_SENDER_PATTERNS: tuple[str, ...] = (
    "jobalerts-noreply@linkedin.com",
    "jobs-listings@linkedin.com",
    "messages-noreply@linkedin.com",
    "newsletters-noreply@linkedin.com",
    "alert@indeed.com",
    "noreply@glassdoor.com",
    "no-reply@substack.com",
    "digest@",
    "newsletter@",
    "marketing@",
    "promotions@",
)


class FiltersConfig(StrictSchema):
    """Configuração de busca na API do Rebase Jobs e corte do Hard-Blocker Gate."""

    target_stack: list[str] = Field(default_factory=list)
    skills_modo: str = "ou"
    nivel: list[str] = Field(default_factory=list)
    modelo: list[str] = Field(default_factory=list)
    q: str = ""
    onde: str = ""
    empresa: str = ""
    minhas_skills: bool = False
    por_pagina: int | None = None
    hard_exclusions: list[str] = Field(default_factory=list)
    min_must_have_score: float = Field(default=0.60, ge=0.0, le=1.0)


class SourcesConfig(StrictSchema):
    """Configuração das fontes primárias do candidato e caminho do template LaTeX."""

    git_author: NonBlankStr
    repos: list[NonBlankStr] = Field(default_factory=list)
    business_metrics_path: str | None = None
    template_path: str = str(DEFAULT_TEMPLATE_RELPATH)


class EmailConfig(StrictSchema):
    """Configuração do rastreador de candidaturas por e-mail (sem credenciais em arquivo)."""

    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    folders: list[NonBlankStr] = Field(default_factory=lambda: ["INBOX"], min_length=1)
    default_since_days: int = Field(default=30, ge=1, le=3650)
    min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    ats_domains: list[NonBlankStr] = Field(default_factory=lambda: list(DEFAULT_ATS_DOMAINS))
    ignore_sender_patterns: list[NonBlankStr] = Field(
        default_factory=lambda: list(DEFAULT_IGNORE_SENDER_PATTERNS)
    )

    @field_validator("imap_host")
    @classmethod
    def _strip_imap_host(cls, value: str) -> str:
        return value.strip()

    @field_validator("folders")
    @classmethod
    def _dedup_folders(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for folder in value:
            if folder not in seen:
                seen.add(folder)
                ordered.append(folder)
        return ordered

    @field_validator("ats_domains", "ignore_sender_patterns")
    @classmethod
    def _normalize_lower_list(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for item in value:
            lowered = item.strip().lower()
            if lowered and lowered not in seen:
                seen.add(lowered)
                ordered.append(lowered)
        return ordered


def _expand_path(path: Path | str) -> Path:
    return Path(os.path.expandvars(str(path).strip())).expanduser()


def load_filters_config(path: Path | str = DEFAULT_FILTERS_CONFIG_PATH) -> FiltersConfig:
    """Lê e valida `config/filters.yaml`."""
    resolved = _expand_path(path)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Arquivo de filtros não encontrado em {resolved}. "
            "Copie 'config/filters.example.yaml' para 'config/filters.yaml' e ajuste sua stack."
        )
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Estrutura YAML inválida em {resolved}: esperado mapeamento.")
    return FiltersConfig.model_validate(raw)


def load_sources_config(path: Path | str = DEFAULT_SOURCES_CONFIG_PATH) -> SourcesConfig:
    """Lê e valida `config/sources.yaml`."""
    resolved = _expand_path(path)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Arquivo de fontes não encontrado em {resolved}. "
            "Copie 'config/sources.example.yaml' para 'config/sources.yaml' e configure seus repos."
        )
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Estrutura YAML inválida em {resolved}: esperado mapeamento.")
    return SourcesConfig.model_validate(raw)


def load_candidate_context(business_metrics_path: Path | str | None) -> dict[str, Any]:
    """Carrega metadados declarados do candidato (contatos, cargos, formação, métricas)."""
    if business_metrics_path is None or not str(business_metrics_path).strip():
        return {}
    resolved = _expand_path(business_metrics_path)
    if not resolved.is_file():
        return {}
    raw_text = resolved.read_text(encoding="utf-8")
    if resolved.suffix.lower() == ".json":
        parsed = json.loads(raw_text)
    else:
        parsed = yaml.safe_load(raw_text)
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, list):
        return {"metrics": parsed}
    return {}


def _parse_csv_env(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _first_non_blank_env(env: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        value = env.get(key)
        if value is not None and value.strip():
            return value.strip()
    return None


def load_email_config(
    path: Path | str | None = DEFAULT_EMAIL_CONFIG_PATH,
    *,
    env: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
    require_file: bool = False,
) -> EmailConfig:
    """Carrega `EmailConfig` com precedência `defaults < YAML < FF_JOBS_EMAIL_* < CLI`."""
    merged: dict[str, Any] = {}

    if path is not None and str(path).strip():
        resolved = _expand_path(path)
        if resolved.is_file():
            raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                raise ValueError(f"Estrutura YAML inválida em {resolved}: esperado mapeamento.")
            merged.update(raw)
        elif require_file:
            raise FileNotFoundError(
                f"Arquivo de configuração de e-mail não encontrado em {resolved}. "
                "Copie 'config/email.example.yaml' para 'config/email.yaml'."
            )

    source_env = os.environ if env is None else env

    if (host := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_IMAP_HOST", "FF_JOBS_EMAIL_HOST")):
        merged["imap_host"] = host

    if (port := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_IMAP_PORT", "FF_JOBS_EMAIL_PORT")):
        try:
            merged["imap_port"] = int(port)
        except ValueError as exc:
            raise ValueError(
                f"Valor inválido para FF_JOBS_EMAIL_IMAP_PORT: {port!r} (esperado inteiro)."
            ) from exc

    if (folders_raw := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_FOLDERS")):
        merged["folders"] = _parse_csv_env(folders_raw)

    if (
        since_raw := _first_non_blank_env(
            source_env, "FF_JOBS_EMAIL_DEFAULT_SINCE_DAYS", "FF_JOBS_EMAIL_SINCE_DAYS"
        )
    ):
        try:
            merged["default_since_days"] = int(since_raw)
        except ValueError as exc:
            raise ValueError(
                "Valor inválido para FF_JOBS_EMAIL_DEFAULT_SINCE_DAYS: "
                f"{since_raw!r} (esperado inteiro)."
            ) from exc

    if (min_conf_raw := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_MIN_CONFIDENCE")):
        try:
            merged["min_confidence"] = float(min_conf_raw)
        except ValueError as exc:
            raise ValueError(
                "Valor inválido para FF_JOBS_EMAIL_MIN_CONFIDENCE: "
                f"{min_conf_raw!r} (esperado float entre 0.0 e 1.0)."
            ) from exc

    if (ats_raw := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_ATS_DOMAINS")):
        merged["ats_domains"] = _parse_csv_env(ats_raw)

    if (ignore_raw := _first_non_blank_env(source_env, "FF_JOBS_EMAIL_IGNORE_SENDER_PATTERNS")):
        merged["ignore_sender_patterns"] = _parse_csv_env(ignore_raw)

    if cli_overrides:
        for key, value in cli_overrides.items():
            if value is not None:
                merged[key] = value

    return EmailConfig.model_validate(merged)


def load_email_credentials(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Lê credenciais IMAP exclusivamente das variáveis de ambiente `FF_JOBS_EMAIL_*`."""
    source_env = os.environ if env is None else env
    user = _first_non_blank_env(source_env, "FF_JOBS_EMAIL_USER")
    password = _first_non_blank_env(source_env, "FF_JOBS_EMAIL_PASSWORD")
    if not user or not password:
        raise ValueError(
            "Credenciais IMAP ausentes. Defina FF_JOBS_EMAIL_USER e FF_JOBS_EMAIL_PASSWORD "
            "no ambiente (nunca armazene credenciais em arquivos YAML)."
        )
    return user, password
