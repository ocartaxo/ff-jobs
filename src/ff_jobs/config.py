"""Carregamento tipado dos arquivos YAML de configuração (`filters.yaml` e `sources.yaml`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field

from ff_jobs.schemas import NonBlankStr, StrictSchema
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH

DEFAULT_FILTERS_CONFIG_PATH = Path("config/filters.yaml")
DEFAULT_SOURCES_CONFIG_PATH = Path("config/sources.yaml")
DEFAULT_DB_PATH = Path("data/jobs.db")
DEFAULT_OUTPUT_DIR = Path("output")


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
