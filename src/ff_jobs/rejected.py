"""Agregador analítico determinístico de vagas ignoradas (`ff-jobs rejected`)."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from ff_jobs.db import JobRecord, JobRepository
from ff_jobs.schemas import (
    CutoffDetails,
    DismissReasonCode,
    DismissSource,
    EvidenceGraph,
    GapClassification,
    MissingMustHaveStat,
    NearMissJob,
    RejectedCountBucket,
    RejectedJobEntry,
    RejectedReport,
    normalize_term,
)

DEFAULT_NEAR_MISS_DELTA = 0.15
DEFAULT_REJECTED_LIMIT = 20
DEFAULT_MAX_BUILD_ATTEMPTS = 3

_CLI_OR_PRACTICE_GAPS: frozenset[str] = frozenset(
    {
        "git",
        "ci-cd",
        "github-actions",
        "gitlab-ci",
        "linux",
        "bash",
        "rest-api",
        "microservices",
        "unit-testing",
        "automated-testing",
        "integration-testing",
        "e2e-testing",
        "tdd",
        "solid",
        "clean-architecture",
        "design-patterns",
        "agile",
        "scrum",
        "code-review",
        "sql",
        "docker-compose",
        "devops",
        "observability",
        "ddd",
        "event-driven",
    }
)

_TEST_EVIDENCE_TERMS: frozenset[str] = frozenset(
    {
        "pytest",
        "junit",
        "mockito",
        "mockk",
        "testcontainers",
        "wiremock",
        "archunit",
    }
)

_GENERIC_TESTING_TERMS: frozenset[str] = frozenset(
    {
        "testing",
        "unit-testing",
        "automated-testing",
        "integration-testing",
        "e2e-testing",
        "tdd",
    }
)

_LEGACY_COVERAGE_RE = re.compile(
    r"Cobertura de must_haves insuficiente:\s*([0-9.]+)\s*<\s*([0-9.]+)"
    r"(?:\s*\(([^)]*)\))?"
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_salary_display(job: JobRecord) -> str | None:
    formatted = job.format_monthly_salary()
    if formatted and formatted != "-":
        return formatted
    if job.salary and job.salary.strip():
        return job.salary.strip()
    return None


@dataclass(frozen=True, slots=True)
class _ParsedLegacyCutoff:
    coverage: float
    min_must_have_score: float
    matched_must_haves: tuple[str, ...]
    missing_must_haves: tuple[str, ...]


def _parse_legacy_low_coverage(last_error: str | None) -> _ParsedLegacyCutoff | None:
    """Extrai cobertura, corte e `must_haves` de `last_error` em registros legados."""
    if not last_error:
        return None
    match = _LEGACY_COVERAGE_RE.search(last_error)
    if match is None:
        return None
    try:
        coverage = max(0.0, min(1.0, float(match.group(1))))
        min_score = max(0.0, min(1.0, float(match.group(2))))
    except ValueError:
        return None

    matched: list[str] = []
    missing: list[str] = []
    details_block = match.group(3)
    if details_block:
        for segment in details_block.split(";"):
            seg = segment.strip()
            if seg.lower().startswith("matched:"):
                raw_items = seg.split(":", 1)[1]
                matched.extend(item.strip() for item in raw_items.split(",") if item.strip())
            elif seg.lower().startswith("missing:"):
                raw_items = seg.split(":", 1)[1]
                missing.extend(item.strip() for item in raw_items.split(",") if item.strip())

    return _ParsedLegacyCutoff(
        coverage=coverage,
        min_must_have_score=min_score,
        matched_must_haves=tuple(matched),
        missing_must_haves=tuple(missing),
    )


@dataclass(frozen=True, slots=True)
class _ResolvedRejection:
    source: str
    reason_code: str
    is_legacy: bool
    cutoff_details: CutoffDetails | None
    legacy_cutoff: _ParsedLegacyCutoff | None


def _safe_parse_cutoff_details(job: JobRecord) -> CutoffDetails | None:
    try:
        return job.parse_cutoff_details()
    except (ValidationError, ValueError):
        return None


def _resolve_rejected_classification(
    job: JobRecord,
    *,
    max_build_attempts: int,
) -> _ResolvedRejection | None:
    """Classifica se a vaga está ignorada/reprovada/esgotada e resolve origem e motivo."""
    is_exhausted = (
        job.attempts >= max_build_attempts
        or job.dismiss_source == DismissSource.BUILD_EXHAUSTED.value
    )
    if not job.dismissed and not is_exhausted:
        return None

    details = _safe_parse_cutoff_details(job)
    legacy_cutoff = _parse_legacy_low_coverage(job.last_error) if details is None else None

    if job.dismiss_source:
        effective_source = job.dismiss_source
        if job.dismiss_reason_code:
            effective_reason = job.dismiss_reason_code
        elif details is not None and details.reason_code is not None:
            effective_reason = details.reason_code.value
        elif effective_source == DismissSource.BUILD_EXHAUSTED.value:
            effective_reason = DismissReasonCode.BUILD_FAILED.value
        elif effective_source == DismissSource.REMOTE.value:
            effective_reason = DismissReasonCode.REMOTE_CLOSED.value
        elif effective_source == DismissSource.MANUAL.value:
            effective_reason = DismissReasonCode.MANUAL.value
        else:
            effective_reason = DismissReasonCode.LOW_COVERAGE.value
        is_legacy = effective_source == DismissSource.CUTOFF.value and details is None
        return _ResolvedRejection(
            source=effective_source,
            reason_code=effective_reason,
            is_legacy=is_legacy,
            cutoff_details=details,
            legacy_cutoff=legacy_cutoff,
        )

    # Registro legado sem `dismiss_source`: inferência conservadora via `last_error` / `attempts`.
    err = job.last_error or ""
    if "Hard blocker:" in err:
        inferred_source = DismissSource.CUTOFF.value
        inferred_reason = DismissReasonCode.HARD_BLOCKER.value
    elif "Hard exclusion" in err:
        inferred_source = DismissSource.CUTOFF.value
        inferred_reason = DismissReasonCode.HARD_EXCLUSION.value
    elif legacy_cutoff is not None or "Cobertura de must_haves insuficiente" in err:
        inferred_source = DismissSource.CUTOFF.value
        inferred_reason = DismissReasonCode.LOW_COVERAGE.value
    elif is_exhausted:
        inferred_source = DismissSource.BUILD_EXHAUSTED.value
        inferred_reason = DismissReasonCode.BUILD_FAILED.value
    else:
        inferred_source = DismissSource.MANUAL.value
        inferred_reason = DismissReasonCode.MANUAL.value

    return _ResolvedRejection(
        source=inferred_source,
        reason_code=inferred_reason,
        is_legacy=True,
        cutoff_details=details,
        legacy_cutoff=legacy_cutoff,
    )


def _normalize_repo_path(raw_path: str) -> str:
    return str(Path(os.path.expandvars(raw_path.strip())).expanduser().resolve()).rstrip("/")


def classify_missing_must_have(
    raw_term: str,
    *,
    evidence_graph: EvidenceGraph | None = None,
    sources_repos: Sequence[str] | None = None,
) -> tuple[GapClassification, str]:
    """Classifica um `must_have` ausente separando gap de indexação/sinônimo de gap real.

    Política anti-alucinação: nunca sugere adicionar tecnologia não comprovada ao CV.
    """
    cleaned = raw_term.strip()
    norm = normalize_term(cleaned)

    if evidence_graph is not None:
        if evidence_graph.has_term(cleaned):
            return (
                "potential_indexing_or_synonym_gap",
                "Já coberto no EvidenceGraph atual — candidato a reavaliação com "
                "'ff-jobs reevaluate'",
            )

        graph_norms = {normalize_term(item.term) for item in evidence_graph.items}
        if norm in _GENERIC_TESTING_TERMS and (graph_norms & _TEST_EVIDENCE_TERMS):
            return (
                "potential_indexing_or_synonym_gap",
                "Evidência de testes automatizados já existe no grafo (ex.: JUnit/pytest), "
                "mas o termo genérico não está mapeado como sinônimo",
            )

        # Raiz lexical (ex.: ReactJS -> react) e menções literais em prosa de métricas declaradas.
        candidate_roots: list[str] = []
        if cleaned:
            candidate_roots.append(cleaned.lower())
        if norm and norm != cleaned.lower():
            candidate_roots.append(norm)
        stripped_js = re.sub(r"\.?js$", "", cleaned.strip(), flags=re.IGNORECASE).strip()
        if len(stripped_js) >= 3 and stripped_js.lower() not in candidate_roots:
            candidate_roots.append(stripped_js.lower())

        for item in evidence_graph.items:
            item_term_lower = item.term.lower()
            for root in candidate_roots:
                if len(root) < 3:
                    continue
                if re.search(rf"(?<![a-z0-9]){re.escape(root)}(?![a-z0-9])", item_term_lower):
                    return (
                        "potential_indexing_or_synonym_gap",
                        "Variante lexical ou menção textual encontrada no EvidenceGraph "
                        "(possível gap de sinônimo/indexação)",
                    )

        if sources_repos:
            indexed_paths = {
                _normalize_repo_path(repo_path) for repo_path in evidence_graph.repos_head_sha
            }
            for raw_repo in sources_repos:
                norm_repo_path = _normalize_repo_path(raw_repo)
                if norm_repo_path in indexed_paths:
                    continue
                repo_name = Path(norm_repo_path).name.lower()
                if repo_name and norm and (repo_name == norm or norm in repo_name):
                    return (
                        "potential_indexing_or_synonym_gap",
                        "Termo corresponde a repositório listado em sources.yaml ainda não "
                        "indexado — execute 'ff-jobs index'",
                    )

    if norm in _CLI_OR_PRACTICE_GAPS:
        return (
            "potential_indexing_or_synonym_gap",
            "Ferramenta CLI ou prática sem import estático — declare em "
            "config/business_metrics.yaml somente se possuir experiência comprovada",
        )

    return (
        "portfolio_gap",
        "Sem evidência comprovada no EvidenceGraph "
        "(gap real de competência — não adicionar ao CV sem prova autoral)",
    )


def _build_buckets(counts: dict[str, int], total: int) -> list[RejectedCountBucket]:
    if total <= 0:
        return []
    return [
        RejectedCountBucket(
            key=key,
            count=count,
            share=round(count / total, 4),
        )
        for key, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _validate_filters(
    *,
    source: str | None,
    reason: str | None,
    since_days: int | None,
    near_miss_delta: float,
    limit: int,
) -> tuple[str | None, str | None]:
    norm_source: str | None = None
    if source is not None and source.strip():
        try:
            norm_source = DismissSource(source.strip().lower()).value
        except ValueError as exc:
            valid = ", ".join(s.value for s in DismissSource)
            raise ValueError(
                f"Origem de descarte inválida: {source!r} (válidas: {valid})."
            ) from exc

    norm_reason: str | None = None
    if reason is not None and reason.strip():
        try:
            norm_reason = DismissReasonCode(reason.strip().lower()).value
        except ValueError as exc:
            valid = ", ".join(r.value for r in DismissReasonCode)
            raise ValueError(
                f"Código de motivo inválido: {reason!r} (válidos: {valid})."
            ) from exc

    if since_days is not None and since_days < 1:
        raise ValueError("O parâmetro 'since_days' deve ser >= 1.")
    if not 0.0 <= near_miss_delta <= 1.0:
        raise ValueError("O parâmetro 'near_miss_delta' deve estar entre 0.0 e 1.0.")
    if limit < 1:
        raise ValueError("O parâmetro 'limit' deve ser >= 1.")

    return norm_source, norm_reason


def compute_rejected_report(
    repo: JobRepository,
    *,
    source: str | None = None,
    reason: str | None = None,
    since_days: int | None = None,
    near_miss_delta: float = DEFAULT_NEAR_MISS_DELTA,
    limit: int = DEFAULT_REJECTED_LIMIT,
    max_build_attempts: int = DEFAULT_MAX_BUILD_ATTEMPTS,
    evidence_graph: EvidenceGraph | None = None,
    sources_repos: Sequence[str] | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> RejectedReport:
    """Computa `RejectedReport` determinístico sobre `jobs.db` sem chamadas HTTP ou LLM."""
    norm_source, norm_reason = _validate_filters(
        source=source,
        reason=reason,
        since_days=since_days,
        near_miss_delta=near_miss_delta,
        limit=limit,
    )
    if max_build_attempts < 1:
        raise ValueError("O parâmetro 'max_build_attempts' deve ser >= 1.")

    reference_now = (now if now is not None else clock()).astimezone(UTC)
    cutoff_dt = reference_now - timedelta(days=since_days) if since_days is not None else None

    source_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    missing_counts: dict[str, dict[str, object]] = {}
    near_misses: list[NearMissJob] = []
    entries: list[RejectedJobEntry] = []

    cutoff_count = 0
    build_exhausted_count = 0
    manual_count = 0
    remote_count = 0
    legacy_count = 0

    for job in repo.list_jobs():
        resolved = _resolve_rejected_classification(job, max_build_attempts=max_build_attempts)
        if resolved is None:
            continue

        if cutoff_dt is not None:
            ref_dt = _parse_iso_dt(job.updated_at) or _parse_iso_dt(job.created_at)
            if ref_dt is None or ref_dt < cutoff_dt:
                continue

        if norm_source is not None and resolved.source != norm_source:
            continue
        if norm_reason is not None and resolved.reason_code != norm_reason:
            continue

        source_counts[resolved.source] = source_counts.get(resolved.source, 0) + 1
        reason_counts[resolved.reason_code] = reason_counts.get(resolved.reason_code, 0) + 1

        if resolved.source == DismissSource.CUTOFF.value:
            cutoff_count += 1
        elif resolved.source == DismissSource.BUILD_EXHAUSTED.value:
            build_exhausted_count += 1
        elif resolved.source == DismissSource.MANUAL.value:
            manual_count += 1
        elif resolved.source == DismissSource.REMOTE.value:
            remote_count += 1

        if resolved.is_legacy:
            legacy_count += 1

        coverage: float | None = None
        min_score: float | None = None
        weighted_score: float | None = job.match_score
        matched_list: list[str] = []
        missing_list: list[str] = []

        if resolved.cutoff_details is not None:
            coverage = resolved.cutoff_details.must_have_coverage
            min_score = resolved.cutoff_details.min_must_have_score
            weighted_score = resolved.cutoff_details.weighted_score
            matched_list = list(resolved.cutoff_details.matched_must_haves)
            missing_list = list(resolved.cutoff_details.missing_must_haves)
        elif resolved.legacy_cutoff is not None:
            coverage = resolved.legacy_cutoff.coverage
            min_score = resolved.legacy_cutoff.min_must_have_score
            matched_list = list(resolved.legacy_cutoff.matched_must_haves)
            missing_list = list(resolved.legacy_cutoff.missing_must_haves)

        salary_display = _format_salary_display(job)

        if (
            resolved.source == DismissSource.CUTOFF.value
            and resolved.reason_code == DismissReasonCode.LOW_COVERAGE.value
        ):
            seen_in_job: set[str] = set()
            for raw_term in missing_list:
                cleaned_term = raw_term.strip()
                norm_term = normalize_term(cleaned_term)
                if not norm_term or norm_term in seen_in_job:
                    continue
                seen_in_job.add(norm_term)
                bucket = missing_counts.get(norm_term)
                if bucket is None:
                    missing_counts[norm_term] = {
                        "display_term": cleaned_term,
                        "count": 1,
                        "slugs": [job.slug],
                    }
                else:
                    bucket["count"] = int(bucket["count"]) + 1  # type: ignore[arg-type]
                    slugs_list = bucket["slugs"]
                    assert isinstance(slugs_list, list)
                    slugs_list.append(job.slug)

            if coverage is not None and min_score is not None:
                gap = round(min_score - coverage, 6)
                if 0.0 < gap <= near_miss_delta:
                    bounded_weighted = (
                        max(0.0, min(1.0, weighted_score))
                        if weighted_score is not None
                        else None
                    )
                    near_misses.append(
                        NearMissJob(
                            slug=job.slug,
                            company=job.company,
                            title=job.title,
                            coverage=coverage,
                            min_must_have_score=min_score,
                            gap_to_cutoff=gap,
                            weighted_score=bounded_weighted,
                            missing_must_haves=missing_list,
                            matched_must_haves=matched_list,
                            salary_display=salary_display,
                            is_legacy=resolved.is_legacy,
                            updated_at=job.updated_at,
                        )
                    )

        reason_summary = ""
        if resolved.cutoff_details is not None and resolved.cutoff_details.reasons:
            reason_summary = "; ".join(resolved.cutoff_details.reasons)
        elif job.last_error:
            reason_summary = job.last_error.strip().splitlines()[0]

        entries.append(
            RejectedJobEntry(
                slug=job.slug,
                company=job.company,
                title=job.title,
                dismiss_source=resolved.source,
                dismiss_reason_code=resolved.reason_code,
                match_score=job.match_score,
                must_have_coverage=coverage,
                attempts=job.attempts,
                salary_display=salary_display,
                reason_summary=reason_summary,
                is_legacy=resolved.is_legacy,
                updated_at=job.updated_at,
                job_source="rebase_external" if job.source == "rebase_external" else "catalog",
            )
        )

    total_rejected = len(entries)

    missing_stats: list[MissingMustHaveStat] = []
    for norm_term, data in sorted(
        missing_counts.items(),
        key=lambda kv: (-int(kv[1]["count"]), kv[0]),  # type: ignore[arg-type]
    )[:limit]:
        display_term = str(data["display_term"])
        slugs_raw = data["slugs"]
        assert isinstance(slugs_raw, list)
        gap_type, gap_hint = classify_missing_must_have(
            display_term,
            evidence_graph=evidence_graph,
            sources_repos=sources_repos,
        )
        missing_stats.append(
            MissingMustHaveStat(
                canonical_term=norm_term,
                display_term=display_term,
                count=int(data["count"]),  # type: ignore[arg-type]
                job_slugs=sorted(str(s) for s in slugs_raw),
                gap_type=gap_type,
                gap_hint=gap_hint,
            )
        )

    near_misses.sort(
        key=lambda nm: (
            nm.gap_to_cutoff,
            -nm.coverage,
            -(nm.weighted_score if nm.weighted_score is not None else 0.0),
            nm.slug,
        )
    )
    entries.sort(key=lambda item: (item.updated_at, item.slug), reverse=True)
    # Desempate determinístico crescente por slug quando updated_at coincide.
    entries.sort(key=lambda item: item.slug)
    entries.sort(key=lambda item: item.updated_at, reverse=True)

    return RejectedReport(
        total_rejected=total_rejected,
        cutoff_count=cutoff_count,
        build_exhausted_count=build_exhausted_count,
        manual_count=manual_count,
        remote_count=remote_count,
        legacy_count=legacy_count,
        near_miss_delta=near_miss_delta,
        since_days=since_days,
        source_filter=norm_source,
        reason_filter=norm_reason,
        by_source=_build_buckets(source_counts, total_rejected),
        by_reason_code=_build_buckets(reason_counts, total_rejected),
        missing_must_haves=missing_stats,
        near_misses=near_misses[:limit],
        items=entries[:limit],
        computed_at=reference_now.isoformat(),
    )


def format_rejected_report_markdown(report: RejectedReport) -> str:
    """Formata `RejectedReport` em Markdown com separação explícita anti-alucinação."""
    lines = [
        "# Relatório de Vagas Ignoradas (`ff-jobs rejected`)",
        "",
        "> **Política anti-alucinação:** nunca adicione tecnologias não comprovadas ao CV. "
        "Itens marcados como `potential_indexing_or_synonym_gap` indicam apenas possíveis "
        "gaps de indexação/sinônimo ou práticas CLI sem `import` estático.",
        "",
        "## Resumo",
        "",
        "| Categoria | Quantidade |",
        "| --- | ---: |",
        f"| Total de vagas ignoradas | {report.total_rejected} |",
        f"| Reprovações de perfil (`cutoff`) | {report.cutoff_count} |",
        f"| Falhas técnicas de build (`build_exhausted`) | {report.build_exhausted_count} |",
        f"| Descartes manuais (`manual`) | {report.manual_count} |",
        f"| Encerradas remotamente (`remote`) | {report.remote_count} |",
        f"| Registros legados (inferidos via `last_error`) | {report.legacy_count} |",
    ]
    if report.computed_at:
        lines.append(f"\n- **Gerado em:** `{report.computed_at}`")
    lines.append(f"- **Janela near-miss:** `delta <= {report.near_miss_delta:.2f}`")

    lines.extend(["", "## Distribuição por Origem (`dismiss_source`)", ""])
    if not report.by_source:
        lines.append("_Nenhum registro._")
    else:
        lines.extend(["| Origem | Qtd | % |", "| --- | ---: | ---: |"])
        for bucket in report.by_source:
            lines.append(f"| `{bucket.key}` | {bucket.count} | {bucket.share * 100:.1f}% |")

    lines.extend(["", "## Distribuição por Motivo (`dismiss_reason_code`)", ""])
    if not report.by_reason_code:
        lines.append("_Nenhum registro._")
    else:
        lines.extend(["| Motivo | Qtd | % |", "| --- | ---: | ---: |"])
        for bucket in report.by_reason_code:
            lines.append(f"| `{bucket.key}` | {bucket.count} | {bucket.share * 100:.1f}% |")

    lines.extend(["", "## Ranking de `must_haves` Ausentes (`low_coverage`)", ""])
    if not report.missing_must_haves:
        lines.append("_Nenhum `must_have` ausente registrado._")
    else:
        lines.extend(
            [
                "| Termo | Ocorrências | Tipo de Gap | Diagnóstico |",
                "| --- | ---: | --- | --- |",
            ]
        )
        for stat in report.missing_must_haves:
            lines.append(
                f"| {stat.display_term} | {stat.count} | `{stat.gap_type}` | {stat.gap_hint} |"
            )

    lines.extend(["", "## Near-Misses", ""])
    if not report.near_misses:
        lines.append("_Nenhuma vaga dentro da janela near-miss._")
    else:
        lines.extend(
            [
                "| Slug | Empresa | Cargo | Cobertura / Corte | Faltantes | Faixa | Legado |",
                "| --- | --- | --- | :---: | --- | --- | :---: |",
            ]
        )
        for nm in report.near_misses:
            missing_str = ", ".join(nm.missing_must_haves[:4]) or "-"
            salary_str = nm.salary_display or "-"
            legacy_str = "sim" if nm.is_legacy else "não"
            lines.append(
                f"| `{nm.slug}` | {nm.company} | {nm.title} | "
                f"{nm.coverage:.2f} / {nm.min_must_have_score:.2f} | "
                f"{missing_str} | {salary_str} | {legacy_str} |"
            )

    lines.extend(["", "## Vagas Ignoradas", ""])
    if not report.items:
        lines.append("_Nenhuma vaga ignorada._")
    else:
        lines.extend(
            [
                "| Slug | Origem | Motivo | Cobertura | Tentativas | Legado | Resumo |",
                "| --- | --- | --- | ---: | ---: | :---: | --- |",
            ]
        )
        for item in report.items:
            cov_str = (
                f"{item.must_have_coverage:.2f}"
                if item.must_have_coverage is not None
                else "-"
            )
            legacy_str = "sim" if item.is_legacy else "não"
            lines.append(
                f"| `{item.slug}` | `{item.dismiss_source}` | `{item.dismiss_reason_code}` | "
                f"{cov_str} | {item.attempts} | {legacy_str} | {item.reason_summary[:90]} |"
            )

    return "\n".join(lines) + "\n"


def format_rejected_report_json(report: RejectedReport) -> str:
    """Serializa `RejectedReport` em JSON formatado e determinístico."""
    return report.model_dump_json(indent=2) + "\n"


def export_rejected_report(
    report: RejectedReport,
    output_path: Path | str,
    *,
    as_json: bool = False,
) -> Path:
    """Exporta `RejectedReport` para arquivo Markdown ou JSON."""
    target = Path(output_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    use_json = as_json or target.suffix.lower() == ".json"
    content = (
        format_rejected_report_json(report)
        if use_json
        else format_rejected_report_markdown(report)
    )
    target.write_text(content, encoding="utf-8")
    return target
