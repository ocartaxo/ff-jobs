"""Métricas do funil de candidaturas deduplicadas por `application_key` e exportadores."""

from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ff_jobs.db import JobRecord, JobRepository, JobStatus
from ff_jobs.schemas import (
    ApplicationStage,
    CompanyFunnelMetrics,
    EmailCategory,
    FunnelMetrics,
    canonical_external_application_key,
    validate_uuid4,
)

DEFAULT_GHOSTED_DAYS = 30
_RESPONSE_CATEGORIES = frozenset(
    {
        EmailCategory.ASSESSMENT,
        EmailCategory.INTERVIEW,
        EmailCategory.OFFER,
        EmailCategory.REJECTION,
        EmailCategory.OTHER_UPDATE,
    }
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


@dataclass
class _ApplicationAccumulator:
    application_key: str
    company: str = ""
    start_ts: datetime | None = None
    first_response_ts: datetime | None = None
    first_rejection_ts: datetime | None = None
    has_response: bool = False
    has_assessment: bool = False
    has_interview: bool = False
    has_offer: bool = False
    has_rejection: bool = False
    has_withdrawn: bool = False
    earliest_any_ts: datetime | None = None
    categories: set[EmailCategory] = field(default_factory=set)

    def observe_start(self, dt: datetime | None) -> None:
        if dt is None:
            return
        if self.start_ts is None or dt < self.start_ts:
            self.start_ts = dt

    def observe_any_ts(self, dt: datetime | None) -> None:
        if dt is None:
            return
        if self.earliest_any_ts is None or dt < self.earliest_any_ts:
            self.earliest_any_ts = dt

    def observe_response(self, dt: datetime | None) -> None:
        self.has_response = True
        if dt is not None and (self.first_response_ts is None or dt < self.first_response_ts):
            self.first_response_ts = dt

    def observe_rejection(self, dt: datetime | None) -> None:
        self.has_rejection = True
        self.observe_response(dt)
        if dt is not None and (self.first_rejection_ts is None or dt < self.first_rejection_ts):
            self.first_rejection_ts = dt


def _is_ext_uuid_slug(slug: str) -> bool:
    if not slug.lower().startswith("ext-"):
        return False
    try:
        validate_uuid4(slug[4:])
        return True
    except ValueError:
        return False


def _canonical_app_key_for_slug(
    slug: str,
    job: JobRecord | None = None,
) -> str:
    if job is not None and (job.source == "rebase_external" or job.external_id):
        return canonical_external_application_key(job.external_id or job.slug)
    if _is_ext_uuid_slug(slug):
        return canonical_external_application_key(slug)
    return f"job:{slug}"


def compute_funnel_metrics(
    repo: JobRepository,
    *,
    ghosted_after_days: int = DEFAULT_GHOSTED_DAYS,
    now: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> FunnelMetrics:
    """Computa `FunnelMetrics` agregado por `application_key` distinto.

    Deduplicação estrita: múltiplos eventos (ex.: 2 e-mails de rejeição na mesma thread)
    com o mesmo `application_key` são contabilizados apenas uma vez.
    Classificações com `needs_review == True` nunca inflam contadores de funil.
    """
    if ghosted_after_days < 1:
        raise ValueError("O parâmetro 'ghosted_after_days' deve ser >= 1.")

    reference_now = (now if now is not None else clock()).astimezone(UTC)
    ghost_cutoff = timedelta(days=ghosted_after_days)

    jobs_by_slug = {job.slug: job for job in repo.list_jobs()}
    messages_by_mid = {msg.message_id: msg for msg in repo.list_email_messages()}
    latest_classifications = repo.list_email_classifications(latest_only=True)

    apps: dict[str, _ApplicationAccumulator] = {}

    def _get_acc(app_key: str) -> _ApplicationAccumulator:
        acc = apps.get(app_key)
        if acc is None:
            acc = _ApplicationAccumulator(application_key=app_key)
            apps[app_key] = acc
        return acc

    # 1. Inclui vagas marcadas como APPLIED no SQLite local
    for job in jobs_by_slug.values():
        if job.status != JobStatus.APPLIED:
            continue
        acc = _get_acc(_canonical_app_key_for_slug(job.slug, job))
        if job.company.strip():
            acc.company = job.company.strip()
        applied_dt = _parse_iso_dt(job.applied_at) or _parse_iso_dt(job.created_at)
        acc.observe_start(applied_dt)
        acc.observe_any_ts(applied_dt)

        stage_dt = _parse_iso_dt(job.stage_updated_at)
        if job.stage == ApplicationStage.ASSESSMENT:
            acc.has_assessment = True
            acc.observe_response(stage_dt)
        elif job.stage == ApplicationStage.INTERVIEW:
            acc.has_interview = True
            acc.observe_response(stage_dt)
        elif job.stage == ApplicationStage.OFFER:
            acc.has_offer = True
            acc.observe_response(stage_dt)
        elif job.stage == ApplicationStage.REJECTED:
            acc.observe_rejection(stage_dt)
        elif job.stage == ApplicationStage.WITHDRAWN:
            acc.has_withdrawn = True

    # 2. Agrega classificações de e-mail válidas (`needs_review == False`) por `application_key`
    needs_review_count = 0
    for cls in latest_classifications:
        if cls.needs_review:
            needs_review_count += 1
            continue
        if cls.category == EmailCategory.NOT_RECRUITMENT:
            continue

        msg = messages_by_mid.get(cls.message_id)
        received_dt = _parse_iso_dt(msg.received_at if msg is not None else cls.created_at)

        if cls.application_key:
            app_key = cls.application_key
        elif cls.job_slug:
            app_key = _canonical_app_key_for_slug(cls.job_slug, jobs_by_slug.get(cls.job_slug))
        elif msg is not None:
            app_key = f"thread:{msg.thread_root_id}"
        else:
            app_key = f"msg:{cls.message_id}"

        acc = _get_acc(app_key)
        acc.categories.add(cls.category)
        acc.observe_any_ts(received_dt)

        if not acc.company:
            if cls.job_slug and cls.job_slug in jobs_by_slug:
                job_co = jobs_by_slug[cls.job_slug].company.strip()
                if job_co:
                    acc.company = job_co
            if not acc.company and cls.company and cls.company.strip():
                acc.company = cls.company.strip()

        if cls.category == EmailCategory.APPLICATION_SENT:
            acc.observe_start(received_dt)
        elif cls.category == EmailCategory.ASSESSMENT:
            acc.has_assessment = True
            acc.observe_response(received_dt)
        elif cls.category == EmailCategory.INTERVIEW:
            acc.has_interview = True
            acc.observe_response(received_dt)
        elif cls.category == EmailCategory.OFFER:
            acc.has_offer = True
            acc.observe_response(received_dt)
        elif cls.category == EmailCategory.REJECTION:
            acc.observe_rejection(received_dt)
        elif cls.category == EmailCategory.OTHER_UPDATE:
            acc.observe_response(received_dt)

    # 3. Consolida contadores globais, medianas e quebra por empresa
    total_applications = len(apps)
    total_responses = 0
    total_assessments = 0
    total_interviews = 0
    total_offers = 0
    rejection_count = 0
    withdrawn_count = 0
    ghosted_count = 0

    days_to_response: list[float] = []
    days_to_rejection: list[float] = []

    company_buckets: dict[str, dict[str, Any]] = {}

    for acc in apps.values():
        company_name = acc.company.strip() or "Desconhecida"
        bucket_key = company_name.lower()
        bucket = company_buckets.get(bucket_key)
        if bucket is None:
            bucket = {
                "company": company_name,
                "applications": 0,
                "responses": 0,
                "assessments": 0,
                "interviews": 0,
                "offers": 0,
                "rejections": 0,
                "ghosted": 0,
            }
            company_buckets[bucket_key] = bucket

        bucket["applications"] += 1

        effective_start = acc.start_ts or acc.earliest_any_ts

        if acc.has_response:
            total_responses += 1
            bucket["responses"] += 1
            if (
                effective_start is not None
                and acc.first_response_ts is not None
                and acc.first_response_ts >= effective_start
            ):
                delta_days = (acc.first_response_ts - effective_start).total_seconds() / 86400.0
                days_to_response.append(delta_days)

        if acc.has_assessment:
            total_assessments += 1
            bucket["assessments"] += 1
        if acc.has_interview:
            total_interviews += 1
            bucket["interviews"] += 1
        if acc.has_offer:
            total_offers += 1
            bucket["offers"] += 1
        if acc.has_rejection:
            rejection_count += 1
            bucket["rejections"] += 1
            if (
                effective_start is not None
                and acc.first_rejection_ts is not None
                and acc.first_rejection_ts >= effective_start
            ):
                rej_days = (acc.first_rejection_ts - effective_start).total_seconds() / 86400.0
                days_to_rejection.append(rej_days)
        if acc.has_withdrawn:
            withdrawn_count += 1

        if (
            not acc.has_response
            and not acc.has_withdrawn
            and effective_start is not None
            and (reference_now - effective_start) > ghost_cutoff
        ):
            ghosted_count += 1
            bucket["ghosted"] += 1

    if total_applications > 0:
        response_rate = round(total_responses / total_applications, 4)
        interview_rate = round(total_interviews / total_applications, 4)
        offer_rate = round(total_offers / total_applications, 4)
        rejection_rate = round(rejection_count / total_applications, 4)
    else:
        response_rate = 0.0
        interview_rate = 0.0
        offer_rate = 0.0
        rejection_rate = 0.0

    median_response = (
        round(float(statistics.median(days_to_response)), 2) if days_to_response else None
    )
    median_rejection = (
        round(float(statistics.median(days_to_rejection)), 2) if days_to_rejection else None
    )

    by_company = [
        CompanyFunnelMetrics(
            company=str(item["company"]),
            applications=int(item["applications"]),
            responses=int(item["responses"]),
            assessments=int(item["assessments"]),
            interviews=int(item["interviews"]),
            offers=int(item["offers"]),
            rejections=int(item["rejections"]),
            ghosted=int(item["ghosted"]),
        )
        for item in sorted(
            company_buckets.values(),
            key=lambda b: (
                -int(b["applications"]),
                -int(b["rejections"]),
                str(b["company"]).lower(),
            ),
        )
    ]

    return FunnelMetrics(
        total_applications=total_applications,
        total_responses=total_responses,
        total_assessments=total_assessments,
        total_interviews=total_interviews,
        total_offers=total_offers,
        rejection_count=rejection_count,
        withdrawn_count=withdrawn_count,
        ghosted_count=ghosted_count,
        needs_review_count=needs_review_count,
        response_rate=response_rate,
        interview_rate=interview_rate,
        offer_rate=offer_rate,
        rejection_rate=rejection_rate,
        median_days_to_response=median_response,
        median_days_to_rejection=median_rejection,
        by_company=by_company,
        computed_at=reference_now.isoformat(),
    )


def format_funnel_metrics_markdown(metrics: FunnelMetrics) -> str:
    """Formata `FunnelMetrics` em relatório Markdown destacando o Contador de Rejeições."""
    med_resp = (
        f"{metrics.median_days_to_response:.2f} dias"
        if metrics.median_days_to_response is not None
        else "N/A"
    )
    med_rej = (
        f"{metrics.median_days_to_rejection:.2f} dias"
        if metrics.median_days_to_rejection is not None
        else "N/A"
    )

    lines = [
        "# Relatório do Funil de Candidaturas (`ff-jobs`)",
        "",
        f"> **Contador de Rejeições:** **{metrics.rejection_count}** "
        f"({metrics.rejection_rate * 100:.1f}% das {metrics.total_applications} candidaturas)",
        "",
        "## Resumo do Funil",
        "",
        "| Métrica | Valor | Taxa |",
        "| --- | ---: | ---: |",
        f"| Candidaturas distintas (`application_key`) | {metrics.total_applications} | 100.0% |",
        f"| Respostas recebidas | {metrics.total_responses} | {metrics.response_rate * 100:.1f}% |",
        f"| Testes / Avaliações | {metrics.total_assessments} | — |",
        f"| Entrevistas | {metrics.total_interviews} | {metrics.interview_rate * 100:.1f}% |",
        f"| Ofertas | {metrics.total_offers} | {metrics.offer_rate * 100:.1f}% |",
        (
            f"| **Rejeições** | **{metrics.rejection_count}** | "
            f"**{metrics.rejection_rate * 100:.1f}%** |"
        ),
        f"| Desistências (`WITHDRAWN`) | {metrics.withdrawn_count} | — |",
        f"| Ghosted (> 30 dias sem retorno) | {metrics.ghosted_count} | — |",
        f"| Eventos aguardando revisão (`needs_review`) | {metrics.needs_review_count} | — |",
        "",
        "## Tempos de Resposta",
        "",
        f"- **Mediana até 1ª resposta:** {med_resp}",
        f"- **Mediana até rejeição:** {med_rej}",
    ]

    if metrics.computed_at:
        lines.append(f"- **Gerado em:** `{metrics.computed_at}`")

    lines.extend(["", "## Quebra por Empresa", ""])
    if not metrics.by_company:
        lines.append("_Nenhuma candidatura registrada._")
    else:
        lines.extend(
            [
                (
                    "| Empresa | Candidaturas | Respostas | Testes | "
                    "Entrevistas | Ofertas | Rejeições | Ghosted |"
                ),
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in metrics.by_company:
            lines.append(
                f"| {row.company} | {row.applications} | {row.responses} | "
                f"{row.assessments} | {row.interviews} | {row.offers} | "
                f"{row.rejections} | {row.ghosted} |"
            )

    return "\n".join(lines) + "\n"


def format_funnel_metrics_json(metrics: FunnelMetrics) -> str:
    """Serializa `FunnelMetrics` em JSON formatado e determinístico."""
    return metrics.model_dump_json(indent=2) + "\n"


def export_funnel_metrics(
    metrics: FunnelMetrics,
    output_path: Path | str,
    *,
    as_json: bool = False,
) -> Path:
    """Exporta `FunnelMetrics` para arquivo Markdown ou JSON."""
    target = Path(output_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    use_json = as_json or target.suffix.lower() == ".json"
    content = (
        format_funnel_metrics_json(metrics) if use_json else format_funnel_metrics_markdown(metrics)
    )
    target.write_text(content, encoding="utf-8")
    return target
