"""Reavaliação local determinística de vagas barradas no corte (`ff-jobs reevaluate`).

Este módulo é estritamente offline e em memória: jamais importa ou invoca `llm.py`,
`rebase.py` ou clientes HTTP.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field, StrictBool, ValidationError

from ff_jobs.db import JobNotFoundError, JobRecord, JobRepository, JobStatus
from ff_jobs.schemas import (
    CutoffDetails,
    DismissSource,
    EvidenceGraph,
    JobSource,
    NonBlankStr,
    StrictSchema,
    normalize_term,
)

DEFAULT_MAX_BUILD_ATTEMPTS = 3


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


def _extract_searchable_text(job: JobRecord) -> str:
    payload = job.raw_payload
    pieces = [
        job.title,
        job.company,
        str(payload.get("description") or ""),
        str(payload.get("description_md") or ""),
    ]
    return "\n".join(p for p in pieces if p)


def _looks_like_legacy_cutoff(job: JobRecord) -> bool:
    if not job.dismissed or job.dismiss_source is not None:
        return False
    err = job.last_error or ""
    return (
        "Cobertura de must_haves insuficiente" in err
        or "Hard blocker:" in err
        or "Hard exclusion" in err
    )


def _safe_parse_cutoff_details(job: JobRecord) -> CutoffDetails | None:
    try:
        return job.parse_cutoff_details()
    except (ValidationError, ValueError):
        return None


class ReevaluationCandidate(StrictSchema):
    """Resultado comparativo da reavaliação de uma vaga `cutoff` elegível."""

    slug: NonBlankStr
    company: str = ""
    title: str = ""
    old_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    new_coverage: float = Field(ge=0.0, le=1.0)
    old_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    new_min_score: float = Field(ge=0.0, le=1.0)
    new_weighted_score: float = Field(ge=0.0, le=1.0)
    newly_matched_must_haves: list[str] = Field(default_factory=list)
    remaining_missing_must_haves: list[str] = Field(default_factory=list)
    old_reason_code: str | None = None
    new_reason_code: str | None = None
    approved: StrictBool
    transition: Literal["REPROVADA -> APROVADA", "REPROVADA -> REPROVADA"]
    applied: StrictBool = False
    job_source: JobSource = "catalog"


class ReevaluationSkippedItem(StrictSchema):
    """Vaga ignorada com motivo explícito de proteção ou legado."""

    slug: NonBlankStr
    reason: NonBlankStr


class RetryFailedCandidate(StrictSchema):
    """Vaga `build_exhausted` elegível para zerar `attempts` via `--retry-failed`."""

    slug: NonBlankStr
    company: str = ""
    title: str = ""
    previous_attempts: int = Field(ge=0)
    last_error: str = ""
    reset_applied: StrictBool = False


class ReevaluationReport(StrictSchema):
    """Relatório consolidado de `ff-jobs reevaluate` (modo `cutoff` ou `retry_failed`)."""

    mode: Literal["cutoff", "retry_failed"]
    dry_run: StrictBool
    evaluated_count: int = Field(default=0, ge=0)
    approved_count: int = Field(default=0, ge=0)
    still_rejected_count: int = Field(default=0, ge=0)
    applied_count: int = Field(default=0, ge=0)
    skipped_legacy_count: int = Field(default=0, ge=0)
    skipped_protected_count: int = Field(default=0, ge=0)
    min_must_have_score: float = Field(default=0.60, ge=0.0, le=1.0)
    candidates: list[ReevaluationCandidate] = Field(default_factory=list)
    retry_candidates: list[RetryFailedCandidate] = Field(default_factory=list)
    skipped: list[ReevaluationSkippedItem] = Field(default_factory=list)


def reevaluate_cutoff_jobs(
    repo: JobRepository,
    *,
    evidence_graph: EvidenceGraph,
    min_must_have_score: float = 0.60,
    hard_exclusions: Sequence[str] = (),
    since_days: int | None = None,
    slug: str | None = None,
    apply: bool = False,
    now: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> ReevaluationReport:
    """Reexecuta `evaluate_cutoff` em memória sobre vagas `dismiss_source='cutoff'`."""
    if not 0.0 <= min_must_have_score <= 1.0:
        raise ValueError("O parâmetro 'min_must_have_score' deve estar entre 0.0 e 1.0.")
    if since_days is not None and since_days < 1:
        raise ValueError("O parâmetro 'since_days' deve ser >= 1.")

    reference_now = (now if now is not None else clock()).astimezone(UTC)
    cutoff_dt = reference_now - timedelta(days=since_days) if since_days is not None else None

    explicit_slug = slug.strip() if slug is not None and slug.strip() else None
    if explicit_slug is not None:
        target = repo.get_job(explicit_slug)
        if target is None:
            raise JobNotFoundError(f"Vaga não encontrada no SQLite: {explicit_slug!r}")
        jobs = [target]
    else:
        jobs = repo.list_jobs()

    candidates: list[ReevaluationCandidate] = []
    skipped: list[ReevaluationSkippedItem] = []
    approved_count = 0
    still_rejected_count = 0
    applied_count = 0
    skipped_legacy_count = 0
    skipped_protected_count = 0

    for job in jobs:
        if explicit_slug is None and cutoff_dt is not None:
            ref_dt = _parse_iso_dt(job.updated_at) or _parse_iso_dt(job.created_at)
            if ref_dt is None or ref_dt < cutoff_dt:
                continue

        if job.status != JobStatus.NEW:
            if explicit_slug is not None:
                skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="non_new_status"))
                skipped_protected_count += 1
            continue

        if not job.dismissed:
            continue

        if job.dismiss_source == DismissSource.MANUAL.value:
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="protected_manual"))
            skipped_protected_count += 1
            continue

        if job.dismiss_source == DismissSource.REMOTE.value:
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="protected_remote"))
            skipped_protected_count += 1
            continue

        if job.dismiss_source == DismissSource.CUTOFF.value and not job.job_spec_json:
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="legacy_no_job_spec"))
            skipped_legacy_count += 1
            continue

        if _looks_like_legacy_cutoff(job) and not job.job_spec_json:
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="legacy_no_job_spec"))
            skipped_legacy_count += 1
            continue

        if job.dismiss_source != DismissSource.CUTOFF.value:
            continue

        try:
            job_spec = job.parse_job_spec()
        except (ValidationError, ValueError):
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="invalid_job_spec_json"))
            skipped_legacy_count += 1
            continue

        if job_spec is None:
            skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="legacy_no_job_spec"))
            skipped_legacy_count += 1
            continue

        old_details = _safe_parse_cutoff_details(job)
        old_matched_norms = (
            {normalize_term(t) for t in old_details.matched_must_haves if normalize_term(t)}
            if old_details is not None
            else set()
        )

        decision = job_spec.evaluate_cutoff(
            evidence_graph,
            min_must_have_score=min_must_have_score,
            hard_exclusions=hard_exclusions,
            job_text=_extract_searchable_text(job),
        )
        new_details = decision.to_cutoff_details()

        newly_matched = [
            term
            for term in decision.matched_must_haves
            if normalize_term(term) not in old_matched_norms
        ]

        was_applied = False
        if decision.approved:
            approved_count += 1
            transition: Literal["REPROVADA -> APROVADA", "REPROVADA -> REPROVADA"] = (
                "REPROVADA -> APROVADA"
            )
            if apply:
                repo.reactivate_cutoff_job(
                    job.slug,
                    cutoff_details=new_details,
                    match_score=round(decision.weighted_score, 4),
                )
                was_applied = True
                applied_count += 1
        else:
            still_rejected_count += 1
            transition = "REPROVADA -> REPROVADA"

        candidates.append(
            ReevaluationCandidate(
                slug=job.slug,
                company=job.company,
                title=job.title,
                old_coverage=old_details.must_have_coverage if old_details else None,
                new_coverage=decision.must_have_coverage,
                old_min_score=old_details.min_must_have_score if old_details else None,
                new_min_score=min_must_have_score,
                new_weighted_score=decision.weighted_score,
                newly_matched_must_haves=newly_matched,
                remaining_missing_must_haves=list(decision.missing_must_haves),
                old_reason_code=(
                    old_details.reason_code.value
                    if old_details is not None and old_details.reason_code is not None
                    else job.dismiss_reason_code
                ),
                new_reason_code=decision.reason_code.value if decision.reason_code else None,
                approved=decision.approved,
                transition=transition,
                applied=was_applied,
                job_source="rebase_external" if job.source == "rebase_external" else "catalog",
            )
        )

    candidates.sort(key=lambda c: (0 if c.approved else 1, -c.new_coverage, c.slug))
    skipped.sort(key=lambda s: (s.reason, s.slug))

    return ReevaluationReport(
        mode="cutoff",
        dry_run=not apply,
        evaluated_count=len(candidates),
        approved_count=approved_count,
        still_rejected_count=still_rejected_count,
        applied_count=applied_count,
        skipped_legacy_count=skipped_legacy_count,
        skipped_protected_count=skipped_protected_count,
        min_must_have_score=min_must_have_score,
        candidates=candidates,
        skipped=skipped,
    )


def retry_failed_builds(
    repo: JobRepository,
    *,
    max_attempts: int = DEFAULT_MAX_BUILD_ATTEMPTS,
    since_days: int | None = None,
    slug: str | None = None,
    apply: bool = False,
    now: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> ReevaluationReport:
    """Lista ou reseta `attempts = 0` exclusivamente em vagas `build_exhausted`."""
    if max_attempts < 1:
        raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
    if since_days is not None and since_days < 1:
        raise ValueError("O parâmetro 'since_days' deve ser >= 1.")

    reference_now = (now if now is not None else clock()).astimezone(UTC)
    cutoff_dt = reference_now - timedelta(days=since_days) if since_days is not None else None

    explicit_slug = slug.strip() if slug is not None and slug.strip() else None
    if explicit_slug is not None:
        target = repo.get_job(explicit_slug)
        if target is None:
            raise JobNotFoundError(f"Vaga não encontrada no SQLite: {explicit_slug!r}")
        jobs = [target]
    else:
        jobs = repo.list_jobs()

    retry_candidates: list[RetryFailedCandidate] = []
    skipped: list[ReevaluationSkippedItem] = []
    applied_count = 0
    skipped_protected_count = 0

    for job in jobs:
        if explicit_slug is None and cutoff_dt is not None:
            ref_dt = _parse_iso_dt(job.updated_at) or _parse_iso_dt(job.created_at)
            if ref_dt is None or ref_dt < cutoff_dt:
                continue

        if job.status != JobStatus.NEW:
            if explicit_slug is not None:
                skipped.append(ReevaluationSkippedItem(slug=job.slug, reason="non_new_status"))
                skipped_protected_count += 1
            continue

        if job.dismissed:
            if explicit_slug is not None:
                if job.dismiss_source == DismissSource.MANUAL.value:
                    skipped.append(
                        ReevaluationSkippedItem(slug=job.slug, reason="protected_manual")
                    )
                elif job.dismiss_source == DismissSource.REMOTE.value:
                    skipped.append(
                        ReevaluationSkippedItem(slug=job.slug, reason="protected_remote")
                    )
                else:
                    skipped.append(
                        ReevaluationSkippedItem(slug=job.slug, reason="not_build_exhausted")
                    )
                skipped_protected_count += 1
            continue

        is_exhausted = (
            job.attempts >= max_attempts
            or job.dismiss_source == DismissSource.BUILD_EXHAUSTED.value
        )
        if not is_exhausted:
            if explicit_slug is not None:
                skipped.append(
                    ReevaluationSkippedItem(slug=job.slug, reason="not_build_exhausted")
                )
            continue

        reset_applied = False
        if apply:
            repo.reset_exhausted_build_job(job.slug, max_attempts=max_attempts)
            reset_applied = True
            applied_count += 1

        retry_candidates.append(
            RetryFailedCandidate(
                slug=job.slug,
                company=job.company,
                title=job.title,
                previous_attempts=job.attempts,
                last_error=(job.last_error or "").strip().splitlines()[0]
                if job.last_error
                else "",
                reset_applied=reset_applied,
            )
        )

    retry_candidates.sort(key=lambda c: c.slug)
    skipped.sort(key=lambda s: (s.reason, s.slug))

    return ReevaluationReport(
        mode="retry_failed",
        dry_run=not apply,
        evaluated_count=len(retry_candidates),
        approved_count=len(retry_candidates),
        still_rejected_count=0,
        applied_count=applied_count,
        skipped_legacy_count=0,
        skipped_protected_count=skipped_protected_count,
        retry_candidates=retry_candidates,
        skipped=skipped,
    )
