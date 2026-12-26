"""Orquestrador fail-closed do pipeline de build por vaga (`NEW` -> `READY_TO_APPLY`)."""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from ff_jobs.config import DEFAULT_OUTPUT_DIR
from ff_jobs.db import JobRecord, JobRepository, JobStatus
from ff_jobs.llm import (
    LLMCallMetadata,
    LLMClient,
    LLMConfigurationError,
    LLMError,
    LLMQuotaExceededError,
    compute_synergistic_skills,
    resolve_llm_call_metadata,
)
from ff_jobs.render import enrich_cv_highlights, write_cv_tex
from ff_jobs.salary import format_salary_info, resolve_job_salary
from ff_jobs.schemas import CVData, CVProject, DismissSource, EvidenceGraph, SalaryInfo
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH
from ff_jobs.verify import DEFAULT_BASELINE_PATH, verify_cv

MAX_BUILD_CYCLES = 3

OutcomeKind = Literal["READY_TO_APPLY", "DISMISSED", "FAILED"]


@dataclass(frozen=True, slots=True)
class JobBuildOutcome:
    """Resultado auditável do processamento de uma vaga `NEW`."""

    slug: str
    company: str
    title: str
    outcome: OutcomeKind
    match_score: float
    must_have_coverage: float
    cycles_used: int
    pdf_path: Path | None = None
    pdf_sha256: str | None = None
    reason: str | None = None
    llm_provider: str | None = None
    extract_requested_model: str | None = None
    extract_actual_model: str | None = None
    synth_requested_model: str | None = None
    synth_actual_model: str | None = None
    salary_info: SalaryInfo | None = None

    def format_monthly_salary(self) -> str:
        """Formata a faixa salarial mensal normalizada/estimada para exibição na CLI."""
        return format_salary_info(self.salary_info)

    def format_model_usage(self) -> str:
        """Formata o resumo de modelo requisitado vs. efetivo para exibição no CLI."""
        if not self.llm_provider:
            return "-"

        def _fmt_pair(req: str | None, act: str | None) -> str | None:
            if not act:
                return None
            if req and req != act:
                return f"{req}->{act}"
            return act

        ext_str = _fmt_pair(self.extract_requested_model, self.extract_actual_model)
        syn_str = _fmt_pair(self.synth_requested_model, self.synth_actual_model)

        if ext_str and syn_str:
            if ext_str == syn_str:
                return f"{self.llm_provider}/{syn_str}"
            return f"{self.llm_provider}: spec={ext_str} | cv={syn_str}"
        chosen = syn_str or ext_str
        return f"{self.llm_provider}/{chosen}" if chosen else self.llm_provider


def _build_llm_usage_payload(
    extract_meta: LLMCallMetadata | None,
    synth_meta: LLMCallMetadata | None,
) -> dict[str, Any] | None:
    if extract_meta is None and synth_meta is None:
        return None
    provider = (
        synth_meta.provider
        if synth_meta is not None
        else (extract_meta.provider if extract_meta is not None else None)
    )
    payload: dict[str, Any] = {"provider": provider}
    if extract_meta is not None:
        payload["extract_job_spec"] = extract_meta.to_json_dict()
    if synth_meta is not None:
        payload["synthesize_cv"] = synth_meta.to_json_dict()
    return payload


def _compose_job_payload(job: JobRecord) -> dict[str, Any]:
    payload = dict(job.raw_payload)
    payload.setdefault("slug", job.slug)
    payload.setdefault("company", job.company)
    payload.setdefault("title", job.title)
    payload.setdefault("apply_url", job.apply_url)
    payload.setdefault("rebase_url", job.rebase_url)
    if job.salary is not None:
        payload.setdefault("salary", job.salary)
    if job.hiring_models:
        payload.setdefault("hiring_models", list(job.hiring_models))
    if job.published_at is not None:
        payload.setdefault("published_at", job.published_at)
    return payload


def _extract_searchable_job_text(job: JobRecord, payload: Mapping[str, Any]) -> str:
    pieces = [
        job.title,
        job.company,
        str(payload.get("description") or ""),
        str(payload.get("description_md") or ""),
    ]
    return "\n".join(p for p in pieces if p)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _resolve_project_repo_url(proj: CVProject, evidence_graph: EvidenceGraph) -> str | None:
    if not evidence_graph.repos_urls:
        return None
    urls_by_lower = {name.lower(): url for name, url in evidence_graph.repos_urls.items()}
    ev = evidence_graph.get_by_id(proj.evidence_ref)
    if ev is not None and ev.repo and ev.repo.lower() in urls_by_lower:
        return urls_by_lower[ev.repo.lower()]
    if proj.name.strip().lower() in urls_by_lower:
        return urls_by_lower[proj.name.strip().lower()]
    return None


def _hydrate_project_urls(cv_data: CVData, evidence_graph: EvidenceGraph) -> CVData:
    """Preenche deterministicamente URLs de repositórios GitHub conhecidas no grafo."""
    if not cv_data.projects or not evidence_graph.repos_urls:
        return cv_data
    updated_projects: list[CVProject] = []
    changed = False
    for proj in cv_data.projects:
        resolved_url = _resolve_project_repo_url(proj, evidence_graph)
        if resolved_url and not proj.url.strip():
            updated_projects.append(
                proj.model_copy(update={"url": resolved_url, "link_label": "GitHub"})
            )
            changed = True
        else:
            updated_projects.append(proj)
    if not changed:
        return cv_data
    return cv_data.model_copy(update={"projects": updated_projects})


def _extract_job_spec_with_optional_context(
    llm_client: LLMClient,
    *,
    job_payload: Mapping[str, Any],
    evidence_graph: EvidenceGraph,
    candidate_context: Mapping[str, Any] | None,
) -> Any:
    sig = inspect.signature(llm_client.extract_job_spec)
    accepts_context = "candidate_context" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_context:
        return llm_client.extract_job_spec(
            job_payload=job_payload,
            evidence_graph=evidence_graph,
            candidate_context=candidate_context,
        )
    return llm_client.extract_job_spec(
        job_payload=job_payload,
        evidence_graph=evidence_graph,
    )


def process_new_job(
    *,
    job: JobRecord,
    repository: JobRepository,
    llm_client: LLMClient,
    evidence_graph: EvidenceGraph,
    output_dir: Path | str = DEFAULT_OUTPUT_DIR,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
    baseline_path: Path | str = DEFAULT_BASELINE_PATH,
    min_must_have_score: float = 0.60,
    hard_exclusions: Sequence[str] = (),
    candidate_context: Mapping[str, Any] | None = None,
    max_cycles: int = MAX_BUILD_CYCLES,
) -> JobBuildOutcome:
    """Processa uma vaga `NEW` aplicando Hard-Blocker Gate e loop fail-closed de até 3 ciclos."""
    if job.status != JobStatus.NEW:
        raise ValueError(
            f"A vaga {job.slug!r} está em estado {job.status.value} (esperado NEW)."
        )

    resolved_output_root = Path(output_dir)
    job_dir = resolved_output_root / job.slug
    job_payload = _compose_job_payload(job)

    try:
        job_spec = _extract_job_spec_with_optional_context(
            llm_client,
            job_payload=job_payload,
            evidence_graph=evidence_graph,
            candidate_context=candidate_context,
        )
    except (LLMConfigurationError, LLMQuotaExceededError):
        raise
    except (LLMError, ValidationError, ValueError) as exc:
        err_msg = f"Falha ao extrair JobSpec via LLM: {exc}"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "build_failure.log").write_text(err_msg + "\n", encoding="utf-8")
        repository.record_build_failure(job.slug, err_msg[:1000])
        return JobBuildOutcome(
            slug=job.slug,
            company=job.company,
            title=job.title,
            outcome="FAILED",
            match_score=0.0,
            must_have_coverage=0.0,
            cycles_used=0,
            reason=err_msg,
        )

    searchable_text = _extract_searchable_job_text(job, job_payload)
    extract_meta = resolve_llm_call_metadata(llm_client, "extract_job_spec")
    salary_info = resolve_job_salary(
        job_payload,
        detected_language=job_spec.detected_language,
    )
    job_spec = job_spec.model_copy(update={"salary_info": salary_info})
    decision = job_spec.evaluate_cutoff(
        evidence_graph,
        min_must_have_score=min_must_have_score,
        hard_exclusions=hard_exclusions,
        job_text=searchable_text,
    )
    cutoff_details = decision.to_cutoff_details()

    # Hard-Blocker Gate: descarta imediatamente sem gastar tokens gerando CV
    if not decision.approved:
        reason = "; ".join(decision.reasons)
        score = round(decision.weighted_score, 4)
        repository.mark_dismissed(
            job.slug,
            reason=reason,
            match_score=score,
            llm_provider=extract_meta.provider if extract_meta else None,
            extract_requested_model=extract_meta.requested_model if extract_meta else None,
            extract_actual_model=extract_meta.actual_model if extract_meta else None,
            salary_info=salary_info,
            dismiss_source=DismissSource.CUTOFF,
            dismiss_reason_code=cutoff_details.reason_code,
            cutoff_details=cutoff_details,
            job_spec=job_spec,
        )
        return JobBuildOutcome(
            slug=job.slug,
            company=job.company,
            title=job.title,
            outcome="DISMISSED",
            match_score=score,
            must_have_coverage=round(decision.must_have_coverage, 4),
            cycles_used=0,
            reason=reason,
            llm_provider=extract_meta.provider if extract_meta else None,
            extract_requested_model=extract_meta.requested_model if extract_meta else None,
            extract_actual_model=extract_meta.actual_model if extract_meta else None,
            salary_info=salary_info,
        )

    job_dir.mkdir(parents=True, exist_ok=True)
    _write_json(job_dir / "vaga.json", job_payload)
    _write_json(job_dir / "job_spec.json", job_spec.model_dump(mode="json"))

    tex_path = job_dir / f"cv_{job.slug}.tex"
    pdf_path = job_dir / f"cv_{job.slug}.pdf"
    report_path = job_dir / "verification_report.json"

    gate_errors: list[str] = []
    previous_cv: CVData | None = None
    cycle_logs: list[dict[str, Any]] = []
    synth_meta: LLMCallMetadata | None = None
    required_skills = compute_synergistic_skills(job_payload, job_spec, evidence_graph)

    for cycle in range(1, max_cycles + 1):
        try:
            cv_data = llm_client.synthesize_cv(
                job_payload=job_payload,
                job_spec=job_spec,
                evidence_graph=evidence_graph,
                candidate_context=candidate_context,
                gate_errors=gate_errors,
                previous_cv_data=previous_cv,
            )
        except (LLMConfigurationError, LLMQuotaExceededError):
            raise
        except (LLMError, ValidationError, ValueError) as exc:
            err_line = f"Ciclo {cycle}: falha na síntese/schema de CVData: {exc}"
            gate_errors = [err_line]
            cycle_logs.append({"cycle": cycle, "stage": "synthesize_cv", "errors": gate_errors})
            continue

        synth_meta = resolve_llm_call_metadata(llm_client, "synthesize_cv")
        llm_usage_payload = _build_llm_usage_payload(extract_meta, synth_meta)

        cv_data = _hydrate_project_urls(cv_data, evidence_graph)
        cv_data = enrich_cv_highlights(
            cv_data,
            evidence_graph=evidence_graph,
            job_keywords=[*job_spec.must_haves, *job_spec.nice_to_haves, *required_skills],
        )
        previous_cv = cv_data
        _write_json(job_dir / "cv_data.json", cv_data.model_dump(mode="json"))

        try:
            write_cv_tex(cv_data, tex_path, template_path=template_path)
        except ValueError as exc:
            err_line = f"Ciclo {cycle}: falha ao renderizar .tex: {exc}"
            gate_errors = [err_line]
            cycle_logs.append({"cycle": cycle, "stage": "render_cv_tex", "errors": gate_errors})
            continue

        report = verify_cv(
            cv_data=cv_data,
            tex_path=tex_path,
            evidence_graph=evidence_graph,
            template_path=template_path,
            baseline_path=baseline_path,
            output_pdf_path=pdf_path,
            report_path=report_path,
            required_skills=required_skills,
            llm_usage=llm_usage_payload,
        )

        if report.passed:
            pdf_sha256 = report.sha256.get("cv_pdf")
            if not pdf_sha256 or not pdf_path.is_file():
                raise RuntimeError("Invariante violado: 5/5 PASS sem PDF ou sha256 gerado.")

            effective_provider = (
                synth_meta.provider
                if synth_meta is not None
                else (extract_meta.provider if extract_meta is not None else None)
            )
            score = round(decision.weighted_score, 4)
            repository.mark_ready_to_apply(
                slug=job.slug,
                match_score=score,
                tex_path=tex_path,
                pdf_path=pdf_path,
                sha256=pdf_sha256,
                llm_provider=effective_provider,
                extract_requested_model=extract_meta.requested_model if extract_meta else None,
                extract_actual_model=extract_meta.actual_model if extract_meta else None,
                synth_requested_model=synth_meta.requested_model if synth_meta else None,
                synth_actual_model=synth_meta.actual_model if synth_meta else None,
                salary_info=salary_info,
                cutoff_details=cutoff_details,
                job_spec=job_spec,
            )
            return JobBuildOutcome(
                slug=job.slug,
                company=job.company,
                title=job.title,
                outcome="READY_TO_APPLY",
                match_score=score,
                must_have_coverage=round(decision.must_have_coverage, 4),
                cycles_used=cycle,
                pdf_path=pdf_path,
                pdf_sha256=pdf_sha256,
                llm_provider=effective_provider,
                extract_requested_model=extract_meta.requested_model if extract_meta else None,
                extract_actual_model=extract_meta.actual_model if extract_meta else None,
                synth_requested_model=synth_meta.requested_model if synth_meta else None,
                synth_actual_model=synth_meta.actual_model if synth_meta else None,
                salary_info=salary_info,
            )

        gate_errors = [
            f"Gate {gate.gate} ({gate.name}): {err}"
            for gate in report.gates
            if not gate.passed
            for err in gate.errors
        ]
        cycle_logs.append(
            {
                "cycle": cycle,
                "stage": "verify_cv",
                "passed_gates": report.passed_gates,
                "errors": gate_errors,
            }
        )
        _write_json(job_dir / f"verification_cycle_{cycle}.json", report.to_json_dict())

    effective_fail_provider = (
        synth_meta.provider
        if synth_meta is not None
        else (extract_meta.provider if extract_meta is not None else None)
    )
    failure_summary = "; ".join(gate_errors)[:1000] or f"Falha nos gates após {max_cycles} ciclos."
    _write_json(job_dir / "build_failure.log.json", {"slug": job.slug, "cycles": cycle_logs})
    (job_dir / "build_failure.log").write_text(
        json.dumps({"slug": job.slug, "cycles": cycle_logs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    repository.record_build_failure(
        job.slug,
        failure_summary,
        llm_provider=effective_fail_provider,
        extract_requested_model=extract_meta.requested_model if extract_meta else None,
        extract_actual_model=extract_meta.actual_model if extract_meta else None,
        synth_requested_model=synth_meta.requested_model if synth_meta else None,
        synth_actual_model=synth_meta.actual_model if synth_meta else None,
        salary_info=salary_info,
        cutoff_details=cutoff_details,
        job_spec=job_spec,
    )
    return JobBuildOutcome(
        slug=job.slug,
        company=job.company,
        title=job.title,
        outcome="FAILED",
        match_score=round(decision.weighted_score, 4),
        must_have_coverage=round(decision.must_have_coverage, 4),
        cycles_used=max_cycles,
        reason=failure_summary,
        llm_provider=effective_fail_provider,
        extract_requested_model=extract_meta.requested_model if extract_meta else None,
        extract_actual_model=extract_meta.actual_model if extract_meta else None,
        synth_requested_model=synth_meta.requested_model if synth_meta else None,
        synth_actual_model=synth_meta.actual_model if synth_meta else None,
        salary_info=salary_info,
    )


def build_pending_jobs(
    *,
    jobs: Sequence[JobRecord],
    repository: JobRepository,
    llm_client: LLMClient,
    evidence_graph: EvidenceGraph,
    output_dir: Path | str = DEFAULT_OUTPUT_DIR,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
    baseline_path: Path | str = DEFAULT_BASELINE_PATH,
    min_must_have_score: float = 0.60,
    hard_exclusions: Sequence[str] = (),
    candidate_context: Mapping[str, Any] | None = None,
    max_cycles: int = MAX_BUILD_CYCLES,
) -> list[JobBuildOutcome]:
    """Processa um lote de vagas `NEW` isolando falhas por vaga sem interromper o lote."""
    outcomes: list[JobBuildOutcome] = []
    for job in jobs:
        try:
            outcome = process_new_job(
                job=job,
                repository=repository,
                llm_client=llm_client,
                evidence_graph=evidence_graph,
                output_dir=output_dir,
                template_path=template_path,
                baseline_path=baseline_path,
                min_must_have_score=min_must_have_score,
                hard_exclusions=hard_exclusions,
                candidate_context=candidate_context,
                max_cycles=max_cycles,
            )
        except (LLMConfigurationError, LLMQuotaExceededError):
            raise
        except Exception as exc:
            err_msg = f"Erro inesperado no pipeline para {job.slug!r}: {exc}"
            job_dir = Path(output_dir) / job.slug
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "build_failure.log").write_text(err_msg + "\n", encoding="utf-8")
            repository.record_build_failure(job.slug, err_msg[:1000])
            outcome = JobBuildOutcome(
                slug=job.slug,
                company=job.company,
                title=job.title,
                outcome="FAILED",
                match_score=0.0,
                must_have_coverage=0.0,
                cycles_used=0,
                reason=err_msg,
            )
        outcomes.append(outcome)
    return outcomes
