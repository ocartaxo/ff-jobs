"""Agregador determinístico offline do relatório de vagas `DISMISSED` (`ff-jobs dismissed`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from ff_jobs.db import JobRecord, JobRepository
from ff_jobs.schemas import (
    CutoffDetails,
    DismissedJobEntry,
    DismissedReport,
    DismissReasonCode,
    DismissSource,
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


def _safe_parse_cutoff_details(job: JobRecord) -> CutoffDetails | None:
    try:
        return job.parse_cutoff_details()
    except (ValidationError, ValueError):
        return None


def _resolve_dismiss_classification(
    job: JobRecord,
    cutoff_details: CutoffDetails | None,
) -> tuple[str, str]:
    """Resolve `(dismiss_source, dismiss_reason_code)` com fallback conservador em legados."""
    if job.dismiss_source:
        effective_source = job.dismiss_source
        if job.dismiss_reason_code:
            effective_reason = job.dismiss_reason_code
        elif cutoff_details is not None and cutoff_details.reason_code is not None:
            effective_reason = cutoff_details.reason_code.value
        elif effective_source == DismissSource.BUILD_EXHAUSTED.value:
            effective_reason = DismissReasonCode.BUILD_FAILED.value
        elif effective_source == DismissSource.REMOTE.value:
            effective_reason = DismissReasonCode.REMOTE_CLOSED.value
        elif effective_source == DismissSource.MANUAL.value:
            effective_reason = DismissReasonCode.MANUAL.value
        else:
            effective_reason = DismissReasonCode.LOW_COVERAGE.value
        return effective_source, effective_reason

    err = job.last_error or ""
    if "Hard blocker:" in err:
        return DismissSource.CUTOFF.value, DismissReasonCode.HARD_BLOCKER.value
    if "Hard exclusion" in err:
        return DismissSource.CUTOFF.value, DismissReasonCode.HARD_EXCLUSION.value
    if "Cobertura de must_haves insuficiente" in err:
        return DismissSource.CUTOFF.value, DismissReasonCode.LOW_COVERAGE.value
    return DismissSource.MANUAL.value, DismissReasonCode.MANUAL.value


def _format_salary_display(job: JobRecord) -> str | None:
    formatted = job.format_monthly_salary()
    if formatted and formatted != "-":
        return formatted
    if job.salary and job.salary.strip():
        return job.salary.strip()
    return None


def _normalize_single_line(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(line.strip() for line in text.strip().splitlines() if line.strip())


def _resolve_artifact_or_reason(
    job: JobRecord,
    cutoff_details: CutoffDetails | None,
    resolved_reason_code: str,
) -> tuple[str | None, str]:
    artifact = job.cv_pdf_path.strip() if job.cv_pdf_path and job.cv_pdf_path.strip() else None

    reason = ""
    if cutoff_details is not None and cutoff_details.reasons:
        reason = "; ".join(
            _normalize_single_line(r) for r in cutoff_details.reasons if _normalize_single_line(r)
        )
    elif job.last_error:
        reason = _normalize_single_line(job.last_error)

    if artifact and reason:
        return artifact, f"{artifact} | {reason}"
    if artifact:
        return artifact, artifact
    if reason:
        return None, reason
    return None, (resolved_reason_code or "-")


def _validate_filters(
    *,
    source: str | None,
    since_days: int | None,
    limit: int | None,
) -> str | None:
    norm_source: str | None = None
    if source is not None and source.strip():
        try:
            norm_source = DismissSource(source.strip().lower()).value
        except ValueError as exc:
            valid = ", ".join(s.value for s in DismissSource)
            raise ValueError(
                f"Origem de descarte inválida: {source!r} (válidas: {valid})."
            ) from exc

    if since_days is not None and since_days < 1:
        raise ValueError("O parâmetro 'since_days' deve ser >= 1.")
    if limit is not None and limit < 1:
        raise ValueError("O parâmetro 'limit' deve ser >= 1.")

    return norm_source


def compute_dismissed_report(
    repo: JobRepository,
    *,
    source: str | None = None,
    since_days: int | None = None,
    limit: int | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> DismissedReport:
    """Computa `DismissedReport` determinístico sobre vagas `dismissed = 1` em `jobs.db`."""
    norm_source = _validate_filters(source=source, since_days=since_days, limit=limit)
    reference_now = (now if now is not None else clock()).astimezone(UTC)
    cutoff_dt = reference_now - timedelta(days=since_days) if since_days is not None else None

    entries: list[DismissedJobEntry] = []
    for job in repo.list_dismissed_jobs():
        if not job.dismissed:
            continue

        if cutoff_dt is not None:
            ref_dt = _parse_iso_dt(job.updated_at) or _parse_iso_dt(job.created_at)
            if ref_dt is None or ref_dt < cutoff_dt:
                continue

        cutoff_details = _safe_parse_cutoff_details(job)
        resolved_source, resolved_reason = _resolve_dismiss_classification(job, cutoff_details)

        if norm_source is not None and resolved_source != norm_source:
            continue

        if job.match_score is not None:
            match_score: float | None = job.match_score
        elif cutoff_details is not None:
            match_score = cutoff_details.weighted_score
        else:
            match_score = None

        salary_display = _format_salary_display(job)
        cv_pdf_path, artifact_or_reason = _resolve_artifact_or_reason(
            job,
            cutoff_details,
            resolved_reason,
        )

        entries.append(
            DismissedJobEntry(
                slug=job.slug,
                company=job.company,
                title=job.title,
                match_score=match_score,
                salary_display=salary_display,
                artifact_or_reason=artifact_or_reason,
                cv_pdf_path=cv_pdf_path,
                dismiss_source=resolved_source,
                dismiss_reason_code=resolved_reason,
                updated_at=job.updated_at,
                job_source="rebase_external" if job.source == "rebase_external" else "catalog",
            )
        )

    # Ordenação determinística: updated_at DESC, slug ASC.
    entries.sort(key=lambda item: item.slug)
    entries.sort(key=lambda item: item.updated_at, reverse=True)

    total_dismissed = len(entries)
    sliced = entries[:limit] if limit is not None else entries

    return DismissedReport(
        total_dismissed=total_dismissed,
        source_filter=norm_source,
        since_days=since_days,
        items=sliced,
        computed_at=reference_now.isoformat(),
    )


def _escape_md_cell(value: str) -> str:
    cleaned = " ".join(value.splitlines()).strip()
    return cleaned.replace("|", "\\|")


def format_dismissed_report_markdown(report: DismissedReport) -> str:
    """Formata `DismissedReport` em Markdown tabular com as 5 colunas solicitadas."""
    lines = [
        "# Relatório de Vagas DISMISSED (`ff-jobs dismissed`)",
        "",
        f"- **Total de vagas DISMISSED:** {report.total_dismissed}",
    ]
    if report.source_filter is not None:
        lines.append(f"- **Filtro de origem (`--source`):** `{report.source_filter}`")
    if report.since_days is not None:
        lines.append(f"- **Janela (`--since-days`):** últimos {report.since_days} dias")
    if report.computed_at:
        lines.append(f"- **Gerado em:** `{report.computed_at}`")

    lines.append("")
    if not report.items:
        lines.append("_Nenhuma vaga em estado DISMISSED._")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "| Slug | Empresa | Score | Faixa de Valor Estimado | Artefato / Motivo |",
            "| --- | --- | ---: | --- | --- |",
        ]
    )
    for item in report.items:
        slug_cell = f"`{_escape_md_cell(item.slug)}`"
        company_cell = _escape_md_cell(item.company) or "-"
        score_cell = f"{item.match_score:.2f}" if item.match_score is not None else "-"
        salary_cell = _escape_md_cell(item.salary_display or "-")
        artifact_cell = _escape_md_cell(item.artifact_or_reason or "-")
        lines.append(
            f"| {slug_cell} | {company_cell} | {score_cell} | "
            f"{salary_cell} | {artifact_cell} |"
        )

    return "\n".join(lines) + "\n"


def format_dismissed_report_json(report: DismissedReport) -> str:
    """Serializa `DismissedReport` em JSON formatado e determinístico."""
    return report.model_dump_json(indent=2) + "\n"


def export_dismissed_report(
    report: DismissedReport,
    output_path: Path | str,
    *,
    as_json: bool = False,
) -> Path:
    """Exporta `DismissedReport` para arquivo Markdown ou JSON."""
    target = Path(output_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    use_json = as_json or target.suffix.lower() == ".json"
    content = (
        format_dismissed_report_json(report)
        if use_json
        else format_dismissed_report_markdown(report)
    )
    target.write_text(content, encoding="utf-8")
    return target
