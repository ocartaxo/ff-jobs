"""Interface de linha de comando completa do `ff-jobs` (`typer` + `rich`)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.table import Table

from ff_jobs import __version__
from ff_jobs.config import (
    DEFAULT_DB_PATH,
    DEFAULT_EMAIL_CONFIG_PATH,
    DEFAULT_FILTERS_CONFIG_PATH,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_SOURCES_CONFIG_PATH,
    EmailConfig,
    load_candidate_context,
    load_email_config,
    load_email_credentials,
    load_filters_config,
    load_sources_config,
)
from ff_jobs.db import (
    FFJobsDBError,
    JobRepository,
    JobStatus,
    ReadyQueueItem,
)
from ff_jobs.dismissed import (
    compute_dismissed_report,
    export_dismissed_report,
    format_dismissed_report_json,
)
from ff_jobs.email_client import (
    EmailClientError,
    EmailProvider,
    IMAPEmailClient,
)
from ff_jobs.email_tracker import (
    inbox_replay,
    sync_inbox,
)
from ff_jobs.enrichment import (
    EnrichmentQueue,
    ExternalJobCollector,
    SQLiteEnrichmentQueue,
)
from ff_jobs.evidence import (
    DEFAULT_EVIDENCE_GRAPH_PATH,
    build_evidence_graph_with_status,
)
from ff_jobs.external_collector import (
    DEFAULT_ENRICH_TIMEOUT,
    CollectorNeedsManualError,
    CollectorTerminalError,
    CollectorTransientError,
    HTTPExternalJobCollector,
    normalize_enriched_job,
    parse_hiring_models_override,
    parse_manual_markdown_jd,
    resolve_enrich_timeout,
    validate_manual_jd_file_path,
)
from ff_jobs.llm import (
    LLMClient,
    LLMConfigurationError,
    LLMError,
    create_llm_client_from_env,
    fetch_ollama_models,
    list_supported_models,
    normalize_ollama_base_url,
    normalize_provider_name,
)
from ff_jobs.metrics import (
    compute_funnel_metrics,
    export_funnel_metrics,
    format_funnel_metrics_json,
)
from ff_jobs.pipeline import build_pending_jobs
from ff_jobs.rebase import (
    DEFAULT_META_CACHE_PATH,
    RebaseClient,
    RebaseError,
    RebaseInCatalogError,
    RebaseInvalidParamsError,
    TrackedJob,
    load_or_refresh_meta_cache,
)
from ff_jobs.reevaluate import reevaluate_cutoff_jobs, retry_failed_builds
from ff_jobs.rejected import (
    DEFAULT_NEAR_MISS_DELTA,
    DEFAULT_REJECTED_LIMIT,
    compute_rejected_report,
    export_rejected_report,
    format_rejected_report_json,
)
from ff_jobs.salary import format_salary_info
from ff_jobs.schemas import (
    EXTERNAL_CLEARABLE_FIELDS,
    DismissReasonCode,
    DismissSource,
    EmailCategory,
    EnrichmentQueueItem,
    EvidenceGraph,
    ExternalJobRemote,
    ExternalJobUpsertPayload,
    external_slug_from_id,
    validate_uuid4,
)
from ff_jobs.verify import DEFAULT_BASELINE_PATH


def _print_error(err_console: Console, title: str, detail: object) -> None:
    """Imprime erro em destaque sem interpretar `[...]` da mensagem como markup Rich."""
    err_console.print(f"[bold red]{escape_markup(title)}:[/bold red] {escape_markup(str(detail))}")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ff-jobs {__version__}")
        raise typer.Exit()


def _extract_job_metadata(raw_job: dict[str, Any]) -> dict[str, Any]:
    slug = str(raw_job.get("slug") or "").strip()
    company_field = raw_job.get("company")
    if isinstance(company_field, dict):
        company = str(company_field.get("name") or "")
    else:
        company = str(company_field or "")
    title = str(raw_job.get("title") or "")
    apply_url = str(raw_job.get("apply_url") or "")
    fallback_rebase_url = f"https://rebasedev.com.br/jobs/{slug}" if slug else ""
    rebase_url = str(raw_job.get("url") or fallback_rebase_url)
    salary = str(raw_job["salary"]) if raw_job.get("salary") is not None else None
    raw_models = raw_job.get("hiring_models")
    hiring_models = [str(m) for m in raw_models] if isinstance(raw_models, list) else []
    published_at = (
        str(raw_job["published_at"]) if raw_job.get("published_at") is not None else None
    )
    return {
        "slug": slug,
        "company": company,
        "title": title,
        "apply_url": apply_url,
        "rebase_url": rebase_url,
        "salary": salary,
        "hiring_models": hiring_models,
        "published_at": published_at,
    }


def _render_queue_markdown(items: list[ReadyQueueItem]) -> str:
    lines = [
        "# Fila de Candidaturas Prontas (`ff-jobs`)",
        "",
    ]
    if not items:
        lines.append("_Nenhuma vaga em `READY_TO_APPLY` no momento._")
        return "\n".join(lines) + "\n"

    for item in items:
        score_str = f"{item.match_score:.2f}" if item.match_score is not None else "n/a"
        salary_str = item.format_monthly_salary()
        salary_segment = f" | Faixa: `{salary_str}`" if salary_str != "-" else ""
        dup_badge = (
            f" ⚠️ **URL DUPLICADA com {', '.join(item.duplicate_slugs)}**"
            if item.duplicate_apply_url
            else ""
        )
        lines.append(
            f"- [ ] **{item.company} — {item.title}** (`{item.slug}`) | "
            f"Score: `{score_str}`{salary_segment} | PDF: `{item.cv_pdf_path}` | "
            f"[Aplicar]({item.apply_url}){dup_badge}"
        )
    lines.append("")
    return "\n".join(lines)


def _managed_ctx(obj: Any) -> AbstractContextManager[Any]:
    if hasattr(obj, "__enter__") and hasattr(obj, "__exit__"):
        return obj  # type: ignore[return-value]
    return nullcontext(obj)


def _default_email_client_factory(email_config: EmailConfig) -> EmailProvider:
    user, password = load_email_credentials()
    return IMAPEmailClient(
        host=email_config.imap_host,
        port=email_config.imap_port,
        user=user,
        password=password,
    )


def _normalize_external_slug_arg(raw_slug: str) -> str:
    cleaned = raw_slug.strip()
    try:
        return external_slug_from_id(validate_uuid4(cleaned))
    except ValueError:
        return cleaned


def _load_contacts_json_arg(raw_value: str) -> list[dict[str, Any]]:
    cleaned = raw_value.strip()
    if cleaned.startswith("@"):
        path_str = cleaned[1:].strip()
        if not path_str:
            raise ValueError("Caminho vazio após '@' em --contatos-json.")
        file_path = Path(path_str).expanduser()
        if not file_path.is_file():
            raise ValueError(f"Arquivo de contatos não encontrado: {file_path}")
        raw_text = file_path.read_text(encoding="utf-8")
    else:
        raw_text = cleaned
    parsed = json.loads(raw_text)
    if not isinstance(parsed, list):
        raise ValueError("--contatos-json deve representar uma lista JSON de contatos.")
    return parsed


def _run_enrichment_batch(
    *,
    repository: JobRepository,
    queue: EnrichmentQueue,
    collector: ExternalJobCollector,
    meta_cache_path: Path,
    refresh_meta: bool,
    limit: int,
    slug: str | None,
    retry_failed: bool,
    re_enrich: bool,
    all_done: bool,
    jd_file: Path | None,
    jd_stdin: bool,
    local_override: str | None,
    modelo_override: str | None,
    salario_override: str | None,
    seniority_override: str | None,
    timeout: float | None,
    dry_run: bool,
    console: Console,
    err_console: Console,
    rebase_factory: Callable[[], Any],
    clock: Callable[[], datetime],
) -> None:
    if modelo_override is not None:
        parse_hiring_models_override(modelo_override)

    meta, meta_warnings = load_or_refresh_meta_cache(
        cache_path=meta_cache_path,
        force_refresh=refresh_meta,
        rebase_factory=rebase_factory,
        clock=clock,
    )
    for warn in meta_warnings:
        console.print(f"[yellow]Aviso:[/yellow] {escape_markup(warn)}")

    normalized_slug = _normalize_external_slug_arg(slug) if slug is not None else None
    effective_timeout = resolve_enrich_timeout(timeout)

    # Modo manual: --jd-file ou --jd-stdin
    if jd_file is not None or jd_stdin:
        assert normalized_slug is not None
        job = repository.get_job(normalized_slug)
        if job is None:
            raise ValueError(f"Slug {normalized_slug!r} não encontrado no banco SQLite.")
        if job.source != "rebase_external" or not job.external_id:
            raise ValueError(
                f"A vaga {normalized_slug!r} possui source={job.source!r} "
                "(esperado 'rebase_external')."
            )

        if jd_file is not None:
            validate_manual_jd_file_path(jd_file)
            if not jd_file.is_file():
                raise FileNotFoundError(f"Arquivo de descrição não encontrado: {jd_file}")
            raw_jd = jd_file.read_text(encoding="utf-8-sig")
        else:
            raw_jd = sys.stdin.read()

        collected_manual = parse_manual_markdown_jd(raw_jd)
        manual_text = collected_manual.description_md
        if len(manual_text) < 100:
            console.print(
                "[yellow]Aviso:[/yellow] Descrição manual possui menos de 100 caracteres; "
                "aceita por ser entrada manual explícita."
            )

        normalized = normalize_enriched_job(
            job_slug=job.slug,
            external_id=job.external_id,
            remote_company=job.company,
            remote_title=job.title,
            remote_link=job.apply_url or None,
            existing_raw_payload=job.raw_payload,
            collected=collected_manual,
            catalog_meta=meta,
            local_override=local_override,
            modelo_override=modelo_override,
            salario_override=salario_override,
            seniority_override=seniority_override,
            collected_at=clock().astimezone(UTC).isoformat(),
        )
        if dry_run:
            console.print(
                f"[bold yellow]DRY-RUN[/bold yellow] ({escape_markup(job.slug)}): "
                f"método={normalized.collection_method} | "
                f"local={escape_markup(str(normalized.raw_payload.get('location') or '-'))} | "
                f"modelos={escape_markup(','.join(normalized.hiring_models))} | "
                f"salário={escape_markup(format_salary_info(normalized.salary_info))} | "
                f"skills={len(normalized.raw_payload['skills'])} | "
                f"desc_chars={len(manual_text)} | "
                f"warnings={len(normalized.warnings)}"
            )
            return

        queue.upsert_manual_done(
            job.slug,
            job.apply_url or None,
            normalized.raw_payload,
            salary_info=normalized.salary_info,
            hiring_models=normalized.hiring_models,
            apply_url=normalized.apply_url,
            published_at=normalized.published_at,
            salary_raw=normalized.salary_raw,
            title=normalized.title,
            company=normalized.company,
        )
        table = Table(title="Enriquecimento Manual (ff-jobs)")
        table.add_column("Slug", style="cyan")
        table.add_column("Método")
        table.add_column("Status")
        table.add_column("Skills", justify="right")
        table.add_column("Salário", style="green")
        table.add_column("Erro")
        table.add_row(
            escape_markup(job.slug),
            "manual",
            "[bold green]DONE[/bold green]",
            str(len(normalized.raw_payload["skills"])),
            escape_markup(format_salary_info(normalized.salary_info)),
            "-",
        )
        console.print(table)
        console.print("Resumo: 1 DONE, 0 PENDING/retry, 0 NEEDS_MANUAL, 0 FAILED.")
        return

    # Modo automático via fila
    if re_enrich and not dry_run:
        queue.reset_for_re_enrich(slug=normalized_slug, all_done=all_done)

    lease_seconds = max(180, int(effective_timeout * 2))
    if dry_run:
        with repository.transaction() as conn:
            where_clauses: list[str] = []
            params: list[Any] = []
            if re_enrich:
                where_clauses.append("state = 'DONE' AND url IS NOT NULL")
            elif retry_failed:
                where_clauses.append(
                    "(state = 'PENDING' OR (state = 'FAILED' AND url IS NOT NULL))"
                )
            else:
                now_iso = clock().astimezone(UTC).isoformat()
                where_clauses.append(
                    "state = 'PENDING' AND (next_retry_at IS NULL OR next_retry_at <= ?)"
                )
                params.append(now_iso)
            if normalized_slug is not None:
                where_clauses.append("job_slug = ?")
                params.append(normalized_slug)
            params.append(limit)
            raw_rows = conn.execute(
                f"""
                SELECT * FROM external_enrichment_queue
                WHERE {' AND '.join(where_clauses)}
                ORDER BY updated_at ASC, job_slug ASC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        claimed = [
            EnrichmentQueueItem(
                job_slug=str(r["job_slug"]),
                url=str(r["url"]) if r["url"] is not None else None,
                state=str(r["state"]),  # type: ignore[arg-type]
                attempts=int(r["attempts"]),
                next_retry_at=str(r["next_retry_at"]) if r["next_retry_at"] is not None else None,
                collection_method=(
                    str(r["collection_method"])  # type: ignore[arg-type]
                    if r["collection_method"] is not None
                    else None
                ),
                last_error=str(r["last_error"]) if r["last_error"] is not None else None,
                updated_at=str(r["updated_at"]),
                completed_at=str(r["completed_at"]) if r["completed_at"] is not None else None,
            )
            for r in raw_rows
        ]
    else:
        claimed = queue.claim_pending(
            limit,
            slug=normalized_slug,
            include_failed=retry_failed,
            lease_seconds=lease_seconds,
        )

    if not claimed:
        console.print("[dim]Nenhum item elegível na fila de enriquecimento.[/dim]")
        return

    rows_summary: list[tuple[str, str, str, str, str, str]] = []
    counts = {"DONE": 0, "PENDING/retry": 0, "NEEDS_MANUAL": 0, "FAILED": 0}

    for item in claimed:
        job = repository.get_job(item.job_slug)
        if job is None or not job.external_id:
            if not dry_run:
                queue.mark_failed(item.job_slug, "Registro de vaga externa ausente no SQLite.")
            counts["FAILED"] += 1
            rows_summary.append((item.job_slug, "-", "FAILED", "0", "-", "Vaga não encontrada"))
            continue

        if not item.url:
            if not dry_run:
                queue.mark_needs_manual(
                    item.job_slug,
                    "Vaga sem URL para coleta automática; use --jd-file/--jd-stdin.",
                )
            counts["NEEDS_MANUAL"] += 1
            rows_summary.append(
                (item.job_slug, "-", "NEEDS_MANUAL", "0", "-", "Sem URL; usar --jd-file")
            )
            continue

        try:
            collected = collector.collect(item.url, timeout=effective_timeout)
            normalized = normalize_enriched_job(
                job_slug=job.slug,
                external_id=job.external_id,
                remote_company=job.company,
                remote_title=job.title,
                remote_link=job.apply_url or item.url,
                existing_raw_payload=job.raw_payload,
                collected=collected,
                catalog_meta=meta,
                local_override=local_override,
                modelo_override=modelo_override,
                salario_override=salario_override,
                seniority_override=seniority_override,
                collected_at=clock().astimezone(UTC).isoformat(),
            )
            sal_disp = format_salary_info(normalized.salary_info)
            skills_count = len(normalized.raw_payload["skills"])
            if dry_run:
                console.print(
                    f"[bold yellow]DRY-RUN[/bold yellow] ({escape_markup(job.slug)}): "
                    f"método={normalized.collection_method} | "
                    f"local={escape_markup(str(normalized.raw_payload.get('location') or '-'))} | "
                    f"modelos={escape_markup(','.join(normalized.hiring_models))} | "
                    f"salário={escape_markup(sal_disp)} | "
                    f"skills={skills_count} | "
                    f"desc_chars={len(collected.description_md)} | "
                    f"warnings={escape_markup(str(list(normalized.warnings)))}"
                )
            else:
                queue.mark_done(
                    job.slug,
                    normalized.collection_method,
                    normalized.raw_payload,
                    salary_info=normalized.salary_info,
                    hiring_models=normalized.hiring_models,
                    apply_url=normalized.apply_url,
                    published_at=normalized.published_at,
                    salary_raw=normalized.salary_raw,
                    title=normalized.title,
                    company=normalized.company,
                )
            counts["DONE"] += 1
            rows_summary.append(
                (job.slug, normalized.collection_method, "DONE", str(skills_count), sal_disp, "-")
            )
        except CollectorTransientError as exc:
            if dry_run:
                status_lbl = "PENDING/retry"
                counts["PENDING/retry"] += 1
            else:
                updated_item = queue.mark_retry(
                    item.job_slug,
                    str(exc),
                    retry_after_seconds=exc.retry_after_seconds,
                )
                if updated_item.state == "FAILED":
                    status_lbl = "FAILED"
                    counts["FAILED"] += 1
                else:
                    status_lbl = "PENDING/retry"
                    counts["PENDING/retry"] += 1
            rows_summary.append((item.job_slug, "-", status_lbl, "0", "-", str(exc)[:70]))
        except CollectorNeedsManualError as exc:
            if not dry_run:
                queue.mark_needs_manual(item.job_slug, str(exc))
            counts["NEEDS_MANUAL"] += 1
            rows_summary.append((item.job_slug, "-", "NEEDS_MANUAL", "0", "-", str(exc)[:70]))
        except CollectorTerminalError as exc:
            if not dry_run:
                queue.mark_failed(item.job_slug, str(exc))
            counts["FAILED"] += 1
            rows_summary.append((item.job_slug, "-", "FAILED", "0", "-", str(exc)[:70]))
        except Exception as exc:
            _print_error(err_console, f"Falha inesperada ao enriquecer {item.job_slug}", exc)
            if dry_run:
                status_lbl = "PENDING/retry"
                counts["PENDING/retry"] += 1
            else:
                updated_item = queue.mark_retry(item.job_slug, f"Erro inesperado: {exc}")
                status_lbl = "FAILED" if updated_item.state == "FAILED" else "PENDING/retry"
                counts[status_lbl] += 1
            rows_summary.append((item.job_slug, "-", status_lbl, "0", "-", str(exc)[:70]))

    table = Table(title=f"Enriquecimento de Vagas Externas ({len(rows_summary)})")
    table.add_column("Slug", style="cyan")
    table.add_column("Método")
    table.add_column("Status")
    table.add_column("Skills", justify="right")
    table.add_column("Salário", style="green")
    table.add_column("Erro")
    for s_slug, s_method, s_status, s_skills, s_sal, s_err in rows_summary:
        table.add_row(
            escape_markup(s_slug),
            escape_markup(s_method),
            escape_markup(s_status),
            escape_markup(s_skills),
            escape_markup(s_sal),
            escape_markup(s_err),
        )
    console.print(table)
    console.print(
        f"Resumo: {counts['DONE']} DONE, {counts['PENDING/retry']} PENDING/retry, "
        f"{counts['NEEDS_MANUAL']} NEEDS_MANUAL, {counts['FAILED']} FAILED."
    )


def create_app(
    *,
    rebase_factory: Callable[[], Any] | None = None,
    llm_factory: Callable[[], LLMClient] | None = None,
    email_client_factory: Callable[[EmailConfig], EmailProvider] | None = None,
    enrichment_queue_factory: Callable[[JobRepository], EnrichmentQueue] | None = None,
    external_collector_factory: Callable[[], ExternalJobCollector] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> typer.Typer:
    """Cria a aplicação Typer com injeção explícita de dependências (sem estado global)."""
    cli_app = typer.Typer(
        name="ff-jobs",
        help=(
            "Serviço CLI local para coleta de vagas no Rebase Jobs, geração determinística "
            "e fail-closed de currículos em LaTeX/PDF e rastreamento de candidaturas por e-mail."
        ),
        no_args_is_help=True,
        add_completion=False,
    )
    console = Console()
    err_console = Console(stderr=True)

    resolved_clock = clock or (lambda: datetime.now(UTC))
    resolved_rebase_factory = rebase_factory or (lambda: RebaseClient())
    resolved_llm_factory = llm_factory or (lambda: create_llm_client_from_env())
    resolved_email_factory = email_client_factory or _default_email_client_factory
    resolved_queue_factory = enrichment_queue_factory or (
        lambda repo: SQLiteEnrichmentQueue(repo, clock=resolved_clock)
    )
    resolved_collector_factory = external_collector_factory or (
        lambda: HTTPExternalJobCollector(clock=resolved_clock)
    )

    @cli_app.callback()
    def main(
        version: Annotated[
            bool,
            typer.Option(
                "--version",
                "-V",
                help="Exibe a versão do ff-jobs e encerra.",
                callback=_version_callback,
                is_eager=True,
            ),
        ] = False,
    ) -> None:
        """Ponto de entrada raiz da CLI `ff-jobs`."""

    @cli_app.command("index")
    def cmd_index(
        force: Annotated[
            bool,
            typer.Option(
                "--force",
                help="Força a reconstrução do grafo mesmo se os hashes não mudaram.",
            ),
        ] = False,
        sources_config: Annotated[
            Path,
            typer.Option(
                "--sources-config",
                envvar="FF_JOBS_SOURCES_CONFIG",
                help="Caminho para config/sources.yaml.",
            ),
        ] = DEFAULT_SOURCES_CONFIG_PATH,
        evidence_path: Annotated[
            Path,
            typer.Option(
                "--evidence-path",
                envvar="FF_JOBS_EVIDENCE_PATH",
                help="Caminho de saída do evidence_graph.json.",
            ),
        ] = DEFAULT_EVIDENCE_GRAPH_PATH,
    ) -> None:
        """Constrói ou atualiza o cache `data/evidence_graph.json` a partir dos repositórios."""
        try:
            sources = load_sources_config(sources_config)
            result = build_evidence_graph_with_status(
                git_author=sources.git_author,
                repos=sources.repos,
                business_metrics_path=sources.business_metrics_path,
                output_path=evidence_path,
                force=force,
            )
        except (FileNotFoundError, ValueError) as exc:
            _print_error(err_console, "Erro no index", exc)
            raise typer.Exit(code=1) from exc

        code_count = sum(1 for item in result.graph.items if item.source_type == "code_authored")
        metric_count = sum(
            1 for item in result.graph.items if item.source_type == "declared_metric"
        )
        mode_str = "cache reutilizado" if result.cache_hit else "reindexado"
        console.print(
            f"[bold green]Grafo de evidências pronto[/bold green] ({mode_str}): "
            f"{len(result.graph.items)} itens ({code_count} código autoral, "
            f"{metric_count} métricas declaradas) -> {result.output_path}"
        )

    @cli_app.command("add-external")
    def cmd_add_external(
        url: Annotated[
            str | None,
            typer.Argument(
                help="URL da vaga externa (opcional com --id ou --allow-no-link)."
            ),
        ] = None,
        external_id: Annotated[
            str | None,
            typer.Option("--id", help="UUID v4 de vaga externa existente (edição)."),
        ] = None,
        clear_link: Annotated[
            bool,
            typer.Option("--clear-link", help="Remove o link remoto (envia link: null)."),
        ] = False,
        empresa: Annotated[str | None, typer.Option("--empresa", help="Nome da empresa.")] = None,
        cargo: Annotated[str | None, typer.Option("--cargo", help="Título/cargo da vaga.")] = None,
        etapa: Annotated[
            str | None,
            typer.Option(
                "--etapa",
                help="Etapa (guardada, aplicada, processo, oferta, encerrada).",
            ),
        ] = None,
        nota: Annotated[
            str | None,
            typer.Option("--nota", help="Nota registrada em nota_no_historico."),
        ] = None,
        data_do_evento: Annotated[
            str | None,
            typer.Option("--data-do-evento", help="Data/timestamp ISO-8601 do evento."),
        ] = None,
        tipo: Annotated[str | None, typer.Option("--tipo", help="Tipo do evento.")] = None,
        desfecho: Annotated[
            str | None,
            typer.Option("--desfecho", help="Desfecho (permitido apenas com --etapa encerrada)."),
        ] = None,
        proximo_passo: Annotated[
            str | None,
            typer.Option("--proximo-passo", help="Próximo passo (<= 200 chars)."),
        ] = None,
        prazo: Annotated[
            str | None,
            typer.Option("--prazo", help="Prazo no formato YYYY-MM-DD."),
        ] = None,
        vez: Annotated[
            str | None,
            typer.Option("--vez", help="De quem é a vez ('minha' ou 'empresa')."),
        ] = None,
        salario_do_processo: Annotated[
            str | None,
            typer.Option("--salario-do-processo", help="Salário do processo (<= 120 chars)."),
        ] = None,
        titulo_do_processo: Annotated[
            str | None,
            typer.Option("--titulo-do-processo", help="Título real do processo."),
        ] = None,
        contatos_json: Annotated[
            str | None,
            typer.Option(
                "--contatos-json",
                help="Lista JSON inline ou @arquivo.json de contatos (<= 10 itens).",
            ),
        ] = None,
        fixada: Annotated[
            bool | None,
            typer.Option("--fixada/--no-fixada", help="Fixa ou desafixa no topo da etapa."),
        ] = None,
        clear_fields: Annotated[
            list[str] | None,
            typer.Option(
                "--clear",
                help=(
                    "Limpa campo anulável (prazo, vez, salario_do_processo, "
                    "titulo_do_processo, proximo_passo)."
                ),
            ),
        ] = None,
        allow_no_link: Annotated[
            bool,
            typer.Option(
                "--allow-no-link",
                help="Permite criar vaga sem URL (exige --empresa e --cargo).",
            ),
        ] = False,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
        dry_run: Annotated[
            bool,
            typer.Option(
                "--dry-run",
                help="Valida e imprime UUID e payload JSON sem HTTP nem escrita no SQLite.",
            ),
        ] = False,
    ) -> None:
        """Cadastra ou edita uma vaga externa no Rebase Jobs e enfileira enriquecimento."""
        is_creation = external_id is None
        try:
            target_id = validate_uuid4(external_id) if external_id is not None else str(uuid4())
        except ValueError as exc:
            _print_error(err_console, "Validação pré-voo (--id)", exc)
            raise typer.Exit(code=2) from exc

        if url is not None and clear_link:
            _print_error(
                err_console,
                "Validação pré-voo",
                "Não combine URL posicional com --clear-link.",
            )
            raise typer.Exit(code=2)

        if is_creation and url is None and not clear_link:
            if (
                not allow_no_link
                or not (empresa and empresa.strip())
                or not (cargo and cargo.strip())
            ):
                _print_error(
                    err_console,
                    "Validação pré-voo",
                    "Criação sem URL exige --allow-no-link, --empresa e --cargo.",
                )
                raise typer.Exit(code=2)

        if is_creation and fixada is not None and etapa is None:
            _print_error(
                err_console,
                "Validação pré-voo",
                "--fixada/--no-fixada na criação exige --etapa explícita.",
            )
            raise typer.Exit(code=2)

        body_dict: dict[str, Any] = {}
        if url is not None:
            body_dict["link"] = url
        elif clear_link:
            body_dict["link"] = None

        field_pairs = (
            ("empresa", empresa),
            ("cargo", cargo),
            ("etapa", etapa.strip().lower() if etapa is not None else None),
            ("nota_no_historico", nota),
            ("data_do_evento", data_do_evento),
            ("tipo", tipo),
            ("desfecho", desfecho),
            ("proximo_passo", proximo_passo),
            ("prazo", prazo),
            ("vez", vez.strip().lower() if vez is not None else None),
            ("salario_do_processo", salario_do_processo),
            ("titulo_do_processo", titulo_do_processo),
            ("fixada", fixada),
        )
        for key, val in field_pairs:
            if val is not None:
                body_dict[key] = val

        if contatos_json is not None:
            try:
                body_dict["contatos"] = _load_contacts_json_arg(contatos_json)
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                _print_error(err_console, "Validação pré-voo (--contatos-json)", exc)
                raise typer.Exit(code=2) from exc

        if clear_fields:
            for field_name in clear_fields:
                norm_field = field_name.strip().lower()
                if norm_field not in EXTERNAL_CLEARABLE_FIELDS:
                    _print_error(
                        err_console,
                        "Validação pré-voo (--clear)",
                        f"Campo não anulável via --clear: {field_name!r} "
                        f"(permitidos: {sorted(EXTERNAL_CLEARABLE_FIELDS)!r}).",
                    )
                    raise typer.Exit(code=2)
                if norm_field in body_dict:
                    _print_error(
                        err_console,
                        "Validação pré-voo (--clear)",
                        f"Conflito: '--clear {norm_field}' combinado com valor explícito.",
                    )
                    raise typer.Exit(code=2)
                body_dict[norm_field] = None

        if not body_dict:
            _print_error(
                err_console,
                "Validação pré-voo",
                "Nenhum campo ou URL informado para enviar ao Rebase.",
            )
            raise typer.Exit(code=2)

        try:
            payload_obj = ExternalJobUpsertPayload.model_validate(body_dict)
        except ValidationError as exc:
            _print_error(err_console, "Validação pré-voo", exc)
            raise typer.Exit(code=2) from exc

        if dry_run:
            serialized = json.dumps(
                payload_obj.model_dump(exclude_unset=True),
                ensure_ascii=False,
                indent=2,
            )
            console.print(
                f"[bold yellow]DRY-RUN[/bold yellow] UUID={escape_markup(target_id)} "
                f"slug={escape_markup(external_slug_from_id(target_id))}"
            )
            typer.echo(serialized)
            return

        try:
            repository = JobRepository(db_path, clock=resolved_clock)
        except (FFJobsDBError, OSError, ValueError) as exc:
            _print_error(err_console, "Erro ao abrir SQLite", exc)
            raise typer.Exit(code=1) from exc

        try:
            with _managed_ctx(resolved_rebase_factory()) as rebase_client:
                remote_job: ExternalJobRemote = rebase_client.upsert_external_job(
                    target_id, payload_obj
                )
                ignored = getattr(rebase_client, "last_ignored_params", ())
                if ignored:
                    console.print(
                        "[yellow]Aviso:[/yellow] Parâmetros ignorados pelo Rebase: "
                        f"{escape_markup(repr(list(ignored)))}"
                    )
        except RebaseInCatalogError as exc:
            _print_error(err_console, "Vaga já presente no catálogo (409 in_catalog)", exc)
            raise typer.Exit(code=1) from exc
        except RebaseInvalidParamsError as exc:
            hint = ""
            if "empresa" not in body_dict or "cargo" not in body_dict:
                hint = " Informe --empresa e --cargo explicitamente."
            _print_error(err_console, "Parâmetros rejeitados pelo Rebase (422)", f"{exc}{hint}")
            raise typer.Exit(code=1) from exc
        except (RebaseError, ValueError) as exc:
            _print_error(err_console, "Erro em add-external", exc)
            raise typer.Exit(code=1) from exc

        try:
            sync_res = repository.upsert_external_skeleton(remote_job)
        except Exception as exc:
            expected_slug = external_slug_from_id(target_id)
            _print_error(
                err_console,
                "PUT remoto concluído, mas falhou persistência SQLite local",
                f"{exc} | external_id={target_id} | slug={expected_slug}. "
                f"Reconcilie executando 'ff-jobs fetch --include-externals' ou "
                f"'ff-jobs add-external --id {target_id}'.",
            )
            raise typer.Exit(code=1) from exc

        action_lbl = "criada" if sync_res.created else "atualizada"
        queue_lbl = sync_res.queue_state or "sem fila (sem link)"
        console.print(
            f"[bold green]Vaga externa {action_lbl}:[/bold green] "
            f"slug={escape_markup(sync_res.slug)} | "
            f"empresa={escape_markup(remote_job.empresa)} | "
            f"cargo={escape_markup(remote_job.cargo)} | "
            f"fila={escape_markup(queue_lbl)}"
        )

    @cli_app.command("enrich-externals")
    def cmd_enrich_externals(
        limit: Annotated[
            int,
            typer.Option("--limit", min=1, help="Máximo de itens processados por execução."),
        ] = 10,
        slug: Annotated[
            str | None,
            typer.Option("--slug", help="Processa apenas uma vaga (ext-<uuid> ou <uuid>)."),
        ] = None,
        retry_failed: Annotated[
            bool,
            typer.Option(
                "--retry-failed",
                help="Reseta itens FAILED elegíveis antes da coleta.",
            ),
        ] = False,
        re_enrich: Annotated[
            bool,
            typer.Option(
                "--re-enrich",
                help="Reexecuta coleta sobre itens DONE (exige --slug ou --all).",
            ),
        ] = False,
        all_items: Annotated[
            bool,
            typer.Option("--all", help="Confirmação explícita para --re-enrich sem --slug."),
        ] = False,
        jd_file: Annotated[
            Path | None,
            typer.Option(
                "--jd-file",
                help=(
                    "Descrição manual em arquivo Markdown UTF-8 "
                    "(.md/.markdown, com frontmatter YAML opcional; exige --slug)."
                ),
            ),
        ] = None,
        jd_stdin: Annotated[
            bool,
            typer.Option(
                "--jd-stdin",
                help="Descrição manual em Markdown UTF-8 via stdin (exige --slug).",
            ),
        ] = False,
        local: Annotated[
            str | None,
            typer.Option("--local", help="Override manual para location."),
        ] = None,
        modelo: Annotated[
            str | None,
            typer.Option(
                "--modelo",
                help="Override manual para hiring_models (CSV: clt,pj,eor,nao-informado).",
            ),
        ] = None,
        salario: Annotated[
            str | None,
            typer.Option("--salario", help="Override textual de salário anunciado."),
        ] = None,
        seniority: Annotated[
            str | None,
            typer.Option("--seniority", help="Override manual para seniority."),
        ] = None,
        timeout: Annotated[
            float | None,
            typer.Option(
                "--timeout",
                min=1.0,
                envvar="FF_JOBS_ENRICH_TIMEOUT",
                help="Timeout de leitura HTTP em segundos.",
            ),
        ] = None,
        meta_cache_path: Annotated[
            Path,
            typer.Option(
                "--meta-cache-path",
                envvar="FF_JOBS_META_CACHE_PATH",
                help="Caminho do cache TTL de GET /api/v1/meta.",
            ),
        ] = DEFAULT_META_CACHE_PATH,
        refresh_meta: Annotated[
            bool,
            typer.Option("--refresh-meta", help="Ignora TTL e força nova leitura de /meta."),
        ] = False,
        dry_run: Annotated[
            bool,
            typer.Option("--dry-run", help="Exibe dados extraídos sem gravar no banco."),
        ] = False,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Consome `external_enrichment_queue` e normaliza vagas externas em `jobs.db`."""
        if jd_file is not None and jd_stdin:
            _print_error(
                err_console,
                "Validação pré-voo",
                "Não combine --jd-file com --jd-stdin.",
            )
            raise typer.Exit(code=2)
        if (jd_file is not None or jd_stdin) and slug is None:
            _print_error(
                err_console,
                "Validação pré-voo",
                "--jd-file e --jd-stdin exigem --slug.",
            )
            raise typer.Exit(code=2)
        if jd_file is not None:
            try:
                validate_manual_jd_file_path(jd_file)
            except ValueError as exc:
                _print_error(err_console, "Validação pré-voo (--jd-file)", exc)
                raise typer.Exit(code=2) from exc
        if re_enrich and slug is None and not all_items:
            _print_error(
                err_console,
                "Validação pré-voo",
                "--re-enrich exige --slug ou --all.",
            )
            raise typer.Exit(code=2)
        if modelo is not None:
            try:
                parse_hiring_models_override(modelo)
            except ValueError as exc:
                _print_error(err_console, "Validação pré-voo (--modelo)", exc)
                raise typer.Exit(code=2) from exc

        try:
            repository = JobRepository(db_path, clock=resolved_clock)
            queue = resolved_queue_factory(repository)
            meta_rebase_factory = (
                rebase_factory
                if rebase_factory is not None
                else (lambda: RebaseClient(require_token=False))
            )
            with _managed_ctx(resolved_collector_factory()) as collector:
                _run_enrichment_batch(
                    repository=repository,
                    queue=queue,
                    collector=collector,
                    meta_cache_path=meta_cache_path,
                    refresh_meta=refresh_meta,
                    limit=limit,
                    slug=slug,
                    retry_failed=retry_failed,
                    re_enrich=re_enrich,
                    all_done=all_items,
                    jd_file=jd_file,
                    jd_stdin=jd_stdin,
                    local_override=local,
                    modelo_override=modelo,
                    salario_override=salario,
                    seniority_override=seniority,
                    timeout=timeout if timeout is not None else DEFAULT_ENRICH_TIMEOUT,
                    dry_run=dry_run,
                    console=console,
                    err_console=err_console,
                    rebase_factory=meta_rebase_factory,
                    clock=resolved_clock,
                )
        except (FileNotFoundError, ValueError, RebaseError, FFJobsDBError, OSError) as exc:
            _print_error(err_console, "Erro em enrich-externals", exc)
            raise typer.Exit(code=1) from exc

    @cli_app.command("fetch")
    def cmd_fetch(
        max_pages: Annotated[
            int,
            typer.Option(
                "--max-pages",
                min=1,
                max=50,
                help="Número máximo de páginas para coletar em GET /api/v1/agent/jobs.",
            ),
        ] = 1,
        refresh: Annotated[
            bool,
            typer.Option(
                "--refresh",
                help=(
                    "Re-sincroniza campos mutáveis de vagas existentes e detecta vagas "
                    "NEW/READY_TO_APPLY encerradas ou ocultas remotamente."
                ),
            ),
        ] = False,
        refresh_max_pages: Annotated[
            int | None,
            typer.Option(
                "--refresh-max-pages",
                min=1,
                max=50,
                help=(
                    "Número máximo de páginas em GET /api/v1/agent/jobs quando --refresh "
                    "está ativo (padrão: --max-pages)."
                ),
            ),
        ] = None,
        include_externals: Annotated[
            bool,
            typer.Option(
                "--include-externals/--no-externals",
                envvar="FF_JOBS_FETCH_INCLUDE_EXTERNALS",
                help="Sincroniza vagas externas via GET /api/v1/eu/externas.",
            ),
        ] = True,
        enrich_externals: Annotated[
            bool,
            typer.Option(
                "--enrich-externals",
                help="Executa enrich-externals automaticamente sobre itens PENDING após o fetch.",
            ),
        ] = False,
        enrich_limit: Annotated[
            int,
            typer.Option(
                "--enrich-limit",
                min=1,
                help="Limite de itens processados quando --enrich-externals está ativo.",
            ),
        ] = 10,
        filters_config: Annotated[
            Path,
            typer.Option(
                "--filters-config",
                envvar="FF_JOBS_FILTERS_CONFIG",
                help="Caminho para config/filters.yaml.",
            ),
        ] = DEFAULT_FILTERS_CONFIG_PATH,
        db_path: Annotated[
            Path,
            typer.Option(
                "--db-path",
                envvar="FF_JOBS_DB_PATH",
                help="Caminho do banco SQLite.",
            ),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Coleta vagas no Rebase Jobs deduplicando com `eu/vagas` e `eu/externas`."""
        try:
            filters = load_filters_config(filters_config)
            repository = JobRepository(db_path, clock=resolved_clock)

            synced_applied = 0
            inserted_new = 0
            refreshed_existing = 0
            remote_closed_count = 0
            ready_changed_slugs: list[str] = []
            skipped_existing_or_hidden = 0

            ext_created = 0
            ext_updated = 0
            ext_applied = 0
            ext_closed = 0

            effective_pages = (
                refresh_max_pages if refresh and refresh_max_pages is not None else max_pages
            )

            with _managed_ctx(resolved_rebase_factory()) as rebase_client:
                if include_externals:
                    for raw_ext in rebase_client.get_external_jobs():
                        try:
                            remote_ext = ExternalJobRemote.from_api_dict(raw_ext)
                        except (ValidationError, ValueError):
                            continue
                        ext_res = repository.upsert_external_skeleton(
                            remote_ext,
                            allow_refresh_ready_closed=refresh,
                            enqueue=True,
                            enqueue_http_only=True,
                        )
                        if ext_res.created:
                            ext_created += 1
                        elif ext_res.updated_remote:
                            ext_updated += 1
                        if ext_res.synced_applied:
                            ext_applied += 1
                        if ext_res.remote_closed:
                            ext_closed += 1

                tracked_list: list[TrackedJob] = rebase_client.get_tracked_jobs()
                skip_slugs: set[str] = set()

                for tracked in tracked_list:
                    if tracked.is_already_applied:
                        meta = _extract_job_metadata(tracked.vaga)
                        repository.sync_already_applied(
                            tracked.slug,
                            company=meta["company"],
                            title=meta["title"],
                            apply_url=meta["apply_url"],
                            rebase_url=meta["rebase_url"],
                            salary=meta["salary"],
                            hiring_models=meta["hiring_models"],
                            published_at=meta["published_at"],
                            raw_payload=tracked.raw,
                        )
                        synced_applied += 1
                        skip_slugs.add(tracked.slug)
                    elif tracked.etapa == "encerrada" or tracked.oculta:
                        skip_slugs.add(tracked.slug)
                        existing = repository.get_job(tracked.slug)
                        eligible_statuses = (
                            (JobStatus.NEW, JobStatus.READY_TO_APPLY)
                            if refresh
                            else (JobStatus.NEW,)
                        )
                        if (
                            existing is not None
                            and existing.status in eligible_statuses
                            and existing.dismiss_source != DismissSource.MANUAL.value
                            and not existing.dismissed
                        ):
                            repository.mark_dismissed(
                                tracked.slug,
                                reason="Vaga encerrada ou oculta no catálogo Rebase",
                                dismiss_source=DismissSource.REMOTE,
                                dismiss_reason_code=DismissReasonCode.REMOTE_CLOSED,
                            )
                            remote_closed_count += 1

                filter_mapping = filters.model_dump()
                for page_num in range(1, effective_pages + 1):
                    page_res = rebase_client.fetch_agent_jobs(filter_mapping, page=page_num)
                    for raw_job in page_res.jobs:
                        meta = _extract_job_metadata(raw_job)
                        slug = meta["slug"]
                        if not slug:
                            skipped_existing_or_hidden += 1
                            continue
                        if raw_job.get("oculta") is True:
                            if refresh:
                                existing = repository.get_job(slug)
                                if (
                                    existing is not None
                                    and existing.status in (JobStatus.NEW, JobStatus.READY_TO_APPLY)
                                    and existing.dismiss_source != DismissSource.MANUAL.value
                                    and not existing.dismissed
                                ):
                                    repository.mark_dismissed(
                                        slug,
                                        reason="Vaga oculta no catálogo Rebase",
                                        dismiss_source=DismissSource.REMOTE,
                                        dismiss_reason_code=DismissReasonCode.REMOTE_CLOSED,
                                    )
                                    remote_closed_count += 1
                            skipped_existing_or_hidden += 1
                            continue
                        if slug in skip_slugs:
                            skipped_existing_or_hidden += 1
                            continue

                        was_inserted = repository.upsert_new_job(
                            slug=slug,
                            company=meta["company"],
                            title=meta["title"],
                            apply_url=meta["apply_url"],
                            rebase_url=meta["rebase_url"],
                            salary=meta["salary"],
                            hiring_models=meta["hiring_models"],
                            published_at=meta["published_at"],
                            raw_payload=raw_job,
                        )
                        if was_inserted:
                            inserted_new += 1
                        elif refresh:
                            refresh_res = repository.refresh_existing_job(
                                slug=slug,
                                company=meta["company"],
                                title=meta["title"],
                                apply_url=meta["apply_url"],
                                rebase_url=meta["rebase_url"],
                                salary=meta["salary"],
                                hiring_models=meta["hiring_models"],
                                published_at=meta["published_at"],
                                raw_payload=raw_job,
                            )
                            if refresh_res.updated:
                                refreshed_existing += 1
                            else:
                                skipped_existing_or_hidden += 1
                            if refresh_res.ready_content_changed:
                                ready_changed_slugs.append(slug)
                        else:
                            skipped_existing_or_hidden += 1
                    if not page_res.has_next:
                        break
        except (FileNotFoundError, ValueError, RebaseError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro no fetch", exc)
            raise typer.Exit(code=1) from exc

        if refresh:
            console.print(
                f"[bold green]Coleta (--refresh) concluída:[/bold green] "
                f"{inserted_new} novas (NEW), "
                f"{refreshed_existing} atualizadas, "
                f"{remote_closed_count} encerradas remotamente, "
                f"{synced_applied} sincronizadas como APPLIED, "
                f"{skipped_existing_or_hidden} ignoradas/sem alteração."
            )
            for changed_slug in ready_changed_slugs:
                console.print(
                    f"[yellow]Aviso (--refresh): conteúdo alterado em READY_TO_APPLY "
                    f"({escape_markup(changed_slug)}) — cv_pdf_path e cv_sha256 preservados."
                    f"[/yellow]"
                )
        else:
            console.print(
                f"[bold green]Coleta concluída:[/bold green] "
                f"{inserted_new} novas (NEW), "
                f"{synced_applied} sincronizadas como APPLIED, "
                f"{skipped_existing_or_hidden} ignoradas/já existentes."
            )

        if include_externals:
            queue = resolved_queue_factory(repository)
            q_counts = queue.count_by_state()
            console.print(
                f"[cyan]Externas:[/cyan] {ext_created} novas, "
                f"{ext_updated} atualizadas, "
                f"{ext_applied} sincronizadas como APPLIED, "
                f"{ext_closed} encerradas remotamente | "
                f"Fila de enriquecimento: {q_counts['PENDING']} PENDING, "
                f"{q_counts['NEEDS_MANUAL']} NEEDS_MANUAL."
            )

        if enrich_externals:
            try:
                queue = resolved_queue_factory(repository)
                with _managed_ctx(resolved_collector_factory()) as collector:
                    _run_enrichment_batch(
                        repository=repository,
                        queue=queue,
                        collector=collector,
                        meta_cache_path=DEFAULT_META_CACHE_PATH,
                        refresh_meta=False,
                        limit=enrich_limit,
                        slug=None,
                        retry_failed=False,
                        re_enrich=False,
                        all_done=False,
                        jd_file=None,
                        jd_stdin=False,
                        local_override=None,
                        modelo_override=None,
                        salario_override=None,
                        seniority_override=None,
                        timeout=None,
                        dry_run=False,
                        console=console,
                        err_console=err_console,
                        rebase_factory=resolved_rebase_factory,
                        clock=resolved_clock,
                    )
            except (FileNotFoundError, ValueError, RebaseError, FFJobsDBError, OSError) as exc:
                _print_error(err_console, "Erro ao enriquecer externas no fetch", exc)
                raise typer.Exit(code=1) from exc

    @cli_app.command("build")
    def cmd_build(
        limit: Annotated[
            int,
            typer.Option(
                "--limit",
                min=1,
                help="Quantidade máxima de vagas NEW pendentes para processar.",
            ),
        ] = 5,
        slug: Annotated[
            str | None,
            typer.Option(
                "--slug",
                help="Processa exclusivamente um slug específico em estado NEW.",
            ),
        ] = None,
        provider: Annotated[
            str | None,
            typer.Option(
                "--provider",
                help=(
                    "Provedor LLM ('gemini', 'claude', 'openai' ou 'ollama'; "
                    "sobrepõe FF_JOBS_LLM_PROVIDER)."
                ),
            ),
        ] = None,
        model: Annotated[
            str | None,
            typer.Option(
                "--model",
                help=(
                    "Modelo LLM (ex.: 'helium', 'hydrogen', '3.8-flash', 'sonnet', 'haiku', "
                    "'gpt-6.2-sol', 'qwen3:14b'; sobrepõe FF_JOBS_LLM_MODEL)."
                ),
            ),
        ] = None,
        llm_base_url: Annotated[
            str | None,
            typer.Option(
                "--llm-base-url",
                help=(
                    "URL base do provedor LLM/Ollama local ou cloud privada "
                    "(sobrepõe FF_JOBS_LLM_BASE_URL / OLLAMA_HOST)."
                ),
            ),
        ] = None,
        llm_timeout: Annotated[
            float | None,
            typer.Option(
                "--llm-timeout",
                min=5.0,
                help="Timeout de leitura HTTP do LLM em segundos (padrão: 180s).",
            ),
        ] = None,
        sources_config: Annotated[
            Path,
            typer.Option("--sources-config", envvar="FF_JOBS_SOURCES_CONFIG"),
        ] = DEFAULT_SOURCES_CONFIG_PATH,
        filters_config: Annotated[
            Path,
            typer.Option("--filters-config", envvar="FF_JOBS_FILTERS_CONFIG"),
        ] = DEFAULT_FILTERS_CONFIG_PATH,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
        evidence_path: Annotated[
            Path,
            typer.Option("--evidence-path", envvar="FF_JOBS_EVIDENCE_PATH"),
        ] = DEFAULT_EVIDENCE_GRAPH_PATH,
        baseline_path: Annotated[
            Path,
            typer.Option("--baseline-path", envvar="FF_JOBS_BASELINE_PATH"),
        ] = DEFAULT_BASELINE_PATH,
        output_dir: Annotated[
            Path,
            typer.Option("--output-dir", envvar="FF_JOBS_OUTPUT_DIR"),
        ] = DEFAULT_OUTPUT_DIR,
    ) -> None:
        """Gera e verifica currículos LaTeX/PDF (5 gates fail-closed) para vagas `NEW`."""
        try:
            sources = load_sources_config(sources_config)
            filters = load_filters_config(filters_config)
            if not evidence_path.is_file():
                raise FileNotFoundError(
                    f"Grafo de evidências ausente em {evidence_path}. "
                    "Execute 'ff-jobs index' antes do build."
                )
            evidence_graph = EvidenceGraph.model_validate_json(
                evidence_path.read_text(encoding="utf-8")
            )
            candidate_context = load_candidate_context(sources.business_metrics_path)
            repository = JobRepository(db_path)

            if slug is not None:
                job = repository.get_job(slug)
                if job is None:
                    raise ValueError(f"Slug {slug!r} não encontrado no banco SQLite.")
                if job.status != JobStatus.NEW:
                    raise ValueError(
                        f"Vaga {slug!r} está em estado {job.status.value} (esperado NEW)."
                    )
                if job.source == "rebase_external" and not job.enriched_at:
                    raise ValueError(
                        f"Vaga externa {slug!r} ainda não foi enriquecida. "
                        f"Execute 'ff-jobs enrich-externals --slug {slug}' antes do build."
                    )
                target_jobs = [job]
            else:
                target_jobs = repository.list_pending_for_build(limit=limit, max_attempts=3)

            if not target_jobs:
                console.print("[yellow]Nenhuma vaga NEW elegível para build.[/yellow]")
                return

            active_llm_factory = (
                (
                    lambda: create_llm_client_from_env(
                        provider_override=provider,
                        model_override=model,
                        base_url_override=llm_base_url,
                        timeout_override=llm_timeout,
                    )
                )
                if llm_factory is None
                else resolved_llm_factory
            )

            with _managed_ctx(active_llm_factory()) as llm_client:
                outcomes = build_pending_jobs(
                    jobs=target_jobs,
                    repository=repository,
                    llm_client=llm_client,
                    evidence_graph=evidence_graph,
                    output_dir=output_dir,
                    template_path=sources.template_path,
                    baseline_path=baseline_path,
                    min_must_have_score=filters.min_must_have_score,
                    hard_exclusions=filters.hard_exclusions,
                    candidate_context=candidate_context,
                )
        except (FileNotFoundError, ValueError, LLMError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro no build", exc)
            raise typer.Exit(code=1) from exc

        table = Table(title="Resultado do Build (ff-jobs)")
        table.add_column("Slug", style="cyan")
        table.add_column("Empresa")
        table.add_column("Cargo")
        table.add_column("Resultado", no_wrap=True)
        table.add_column("Score", justify="right", no_wrap=True)
        table.add_column("Faixa Mensal", style="green")
        table.add_column("Ciclos", justify="right", no_wrap=True)
        table.add_column("Modelo", style="magenta")
        table.add_column("Artefato / Motivo")

        for item in outcomes:
            detail = str(item.pdf_path) if item.pdf_path is not None else (item.reason or "")
            table.add_row(
                item.slug,
                item.company,
                item.title,
                item.outcome,
                f"{item.match_score:.2f}",
                item.format_monthly_salary(),
                str(item.cycles_used),
                item.format_model_usage(),
                detail,
            )
        console.print(table)

        for item in outcomes:
            if item.salary_info is not None:
                console.print(
                    f"[dim]Faixa Mensal ({escape_markup(item.slug)}): "
                    f"{escape_markup(item.format_monthly_salary())} | "
                    f"conf={item.salary_info.confidence:.2f} | "
                    f"{escape_markup(item.salary_info.rationale)}[/dim]"
                )

        tracked_outcomes = [item for item in outcomes if item.llm_provider]
        for item in tracked_outcomes:
            parts: list[str] = []
            if item.extract_actual_model:
                if (
                    item.extract_requested_model
                    and item.extract_requested_model != item.extract_actual_model
                ):
                    parts.append(
                        f"extract_job_spec={item.extract_requested_model}->"
                        f"{item.extract_actual_model} (fallback)"
                    )
                else:
                    parts.append(f"extract_job_spec={item.extract_actual_model}")
            if item.synth_actual_model:
                if (
                    item.synth_requested_model
                    and item.synth_requested_model != item.synth_actual_model
                ):
                    parts.append(
                        f"synthesize_cv={item.synth_requested_model}->"
                        f"{item.synth_actual_model} (fallback)"
                    )
                else:
                    parts.append(f"synthesize_cv={item.synth_actual_model}")
            if parts:
                console.print(
                    f"[dim]LLM ({escape_markup(item.slug)} | "
                    f"{escape_markup(item.llm_provider or '')}): "
                    f"{escape_markup(', '.join(parts))}[/dim]"
                )

    @cli_app.command("queue")
    def cmd_queue(
        export_path: Annotated[
            Path | None,
            typer.Option(
                "--export",
                help=(
                    "Exporta a fila READY_TO_APPLY em Markdown com checkboxes "
                    "(ex.: output/fila.md)."
                ),
            ),
        ] = None,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Exibe e opcionalmente exporta a fila de candidaturas prontas (`READY_TO_APPLY`)."""
        repository = JobRepository(db_path)
        items = repository.list_ready_queue()

        table = Table(title=f"Fila Pronta para Aplicação ({len(items)})")
        table.add_column("Slug", style="cyan")
        table.add_column("Origem", no_wrap=True)
        table.add_column("Empresa")
        table.add_column("Cargo")
        table.add_column("Score", justify="right", no_wrap=True)
        table.add_column("Faixa Mensal", style="green")
        table.add_column("Caminho do PDF")
        table.add_column("Apply URL")

        for item in items:
            score_str = f"{item.match_score:.2f}" if item.match_score is not None else "-"
            sal_str = item.format_monthly_salary()
            origem_str = "external" if item.source == "rebase_external" else "catalog"
            url_display = (
                f"{item.apply_url} [bold yellow](DUPLICADA: "
                f"{', '.join(item.duplicate_slugs)})[/bold yellow]"
                if item.duplicate_apply_url
                else item.apply_url
            )
            table.add_row(
                item.slug,
                origem_str,
                item.company,
                item.title,
                score_str,
                sal_str,
                item.cv_pdf_path or "",
                url_display,
            )
        console.print(table)

        for item in items:
            sal_str = item.format_monthly_salary()
            if sal_str != "-":
                console.print(
                    f"[dim]Fila ({escape_markup(item.slug)}): "
                    f"{escape_markup(sal_str)}[/dim]"
                )

        if export_path is not None:
            export_path.parent.mkdir(parents=True, exist_ok=True)
            export_path.write_text(_render_queue_markdown(items), encoding="utf-8")
            console.print(f"[green]Fila exportada em Markdown:[/green] {export_path}")

    @cli_app.command("mark-applied")
    def cmd_mark_applied(
        slug: Annotated[
            str,
            typer.Argument(help="Slug da vaga já submetida manualmente."),
        ],
        no_sync: Annotated[
            bool,
            typer.Option(
                "--no-sync",
                help="Atualiza apenas o SQLite local sem sincronizar com a API do Rebase Jobs.",
            ),
        ] = False,
        allow_from_new: Annotated[
            bool,
            typer.Option(
                "--allow-from-new",
                help="Permite transição direta NEW -> APPLIED caso tenha aplicado fora do build.",
            ),
        ] = False,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Marca vaga como `APPLIED` no SQLite e sincroniza `etapa='aplicada'` no Rebase Jobs."""
        repository = JobRepository(db_path)
        try:
            updated = repository.mark_applied(slug, allow_from_new=allow_from_new)
            if not no_sync:
                score_str = (
                    f"{updated.match_score:.2f}" if updated.match_score is not None else "n/a"
                )
                sha_str = updated.cv_sha256 or "n/a"
                nota = f"Aplicada via ff-jobs | score={score_str} | cv_sha256={sha_str}"
                with _managed_ctx(resolved_rebase_factory()) as rebase_client:
                    if updated.source == "rebase_external" and updated.external_id:
                        ext_payload = ExternalJobUpsertPayload(
                            etapa="aplicada",
                            vez="empresa",
                            nota_no_historico=nota,
                            proximo_passo="Aguardar retorno da empresa",
                        )
                        rebase_client.upsert_external_job(updated.external_id, ext_payload)
                    else:
                        rebase_client.mark_job_applied(
                            slug=updated.slug,
                            nota=nota,
                            proximo_passo="Aguardar retorno da empresa",
                        )
        except (FFJobsDBError, RebaseError, ValueError) as exc:
            _print_error(err_console, "Erro em mark-applied", exc)
            raise typer.Exit(code=1) from exc

        sync_msg = "apenas SQLite (--no-sync)" if no_sync else "SQLite + Rebase sincronizados"
        console.print(f"[bold green]Vaga {slug!r} marcada como APPLIED[/bold green] ({sync_msg}).")

    @cli_app.command("dismiss")
    def cmd_dismiss(
        slug: Annotated[
            str,
            typer.Argument(help="Slug da vaga a descartar."),
        ],
        hide_remote: Annotated[
            bool,
            typer.Option(
                "--hide-remote",
                help=(
                    "Também oculta a vaga remotamente no Rebase Jobs "
                    "(PUT /api/v1/eu/ocultas/{slug})."
                ),
            ),
        ] = False,
        reason: Annotated[
            str | None,
            typer.Option("--reason", help="Motivo opcional do descarte."),
        ] = None,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Marca `dismissed = 1` preservando `status` e opcionalmente oculta no Rebase Jobs."""
        repository = JobRepository(db_path)
        try:
            existing_job = repository.get_job(slug)
            if (
                hide_remote
                and existing_job is not None
                and existing_job.source == "rebase_external"
            ):
                raise ValueError(
                    f"A vaga {slug!r} é externa (source='rebase_external'): "
                    "PUT /api/v1/eu/ocultas/{slug} é exclusivo de vagas do catálogo; "
                    "execute 'dismiss' sem --hide-remote."
                )
            repository.mark_dismissed(
                slug,
                reason=reason,
                dismiss_source=DismissSource.MANUAL,
                dismiss_reason_code=DismissReasonCode.MANUAL,
            )
            if hide_remote:
                with _managed_ctx(resolved_rebase_factory()) as rebase_client:
                    rebase_client.hide_job(slug)
        except (FFJobsDBError, RebaseError, ValueError) as exc:
            _print_error(err_console, "Erro em dismiss", exc)
            raise typer.Exit(code=1) from exc

        remote_msg = " + ocultada no Rebase" if hide_remote else ""
        console.print(f"[bold green]Vaga {slug!r} descartada localmente{remote_msg}.[/bold green]")

    @cli_app.command("dismissed")
    def cmd_dismissed(
        source: Annotated[
            str | None,
            typer.Option(
                "--source",
                help="Filtra por dismiss_source (cutoff, manual, remote, build_exhausted).",
            ),
        ] = None,
        since_days: Annotated[
            int | None,
            typer.Option(
                "--since-days",
                min=1,
                help="Considera apenas vagas atualizadas nos últimos N dias.",
            ),
        ] = None,
        limit: Annotated[
            int | None,
            typer.Option(
                "--limit",
                min=1,
                help="Limite máximo de vagas exibidas no relatório.",
            ),
        ] = None,
        export_path: Annotated[
            Path | None,
            typer.Option(
                "--export",
                help="Exporta relatório em Markdown ou JSON (ex.: output/dismissed.md).",
            ),
        ] = None,
        as_json: Annotated[
            bool,
            typer.Option(
                "--json",
                help="Emite `DismissedReport` em JSON puro na saída padrão.",
            ),
        ] = False,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Gera relatório determinístico de vagas em estado DISMISSED (`dismissed = 1`)."""
        try:
            repository = JobRepository(db_path, clock=resolved_clock)
            report = compute_dismissed_report(
                repository,
                source=source,
                since_days=since_days,
                limit=limit,
                clock=resolved_clock,
            )
            if export_path is not None:
                export_dismissed_report(report, export_path, as_json=as_json)
        except (ValueError, FFJobsDBError, OSError) as exc:
            _print_error(err_console, "Erro em dismissed", exc)
            raise typer.Exit(code=1) from exc

        if as_json:
            typer.echo(format_dismissed_report_json(report), nl=False)
            return

        console.print(f"[bold]Vagas DISMISSED:[/bold] {report.total_dismissed}")

        if not report.items:
            console.print("[dim]Nenhuma vaga em estado DISMISSED encontrada.[/dim]")
        else:
            table = Table(title=f"Relatório de Vagas DISMISSED ({len(report.items)})")
            table.add_column("Slug", style="cyan")
            table.add_column("Empresa")
            table.add_column("Score", justify="right", no_wrap=True)
            table.add_column("Faixa de Valor Estimado", style="green")
            table.add_column("Artefato / Motivo")

            for item in report.items:
                score_str = f"{item.match_score:.2f}" if item.match_score is not None else "-"
                table.add_row(
                    escape_markup(item.slug),
                    escape_markup(item.company or "-"),
                    score_str,
                    escape_markup(item.salary_display or "-"),
                    escape_markup(item.artifact_or_reason or "-"),
                )
            console.print(table)

        if export_path is not None:
            console.print(f"[green]Relatório exportado em:[/green] {export_path}")

    @cli_app.command("reevaluate")
    def cmd_reevaluate(
        apply: Annotated[
            bool,
            typer.Option(
                "--apply",
                help="Aplica alterações no SQLite (reativa somente vagas cutoff aprovadas).",
            ),
        ] = False,
        dry_run: Annotated[
            bool,
            typer.Option(
                "--dry-run",
                help="Modo seguro (padrão): exibe o diff sem alterar jobs.db.",
            ),
        ] = False,
        retry_failed: Annotated[
            bool,
            typer.Option(
                "--retry-failed",
                help="Zera attempts=0 apenas de vagas build_exhausted (fluxo separado).",
            ),
        ] = False,
        since_days: Annotated[
            int | None,
            typer.Option(
                "--since-days",
                min=1,
                help="Restringe às vagas atualizadas nos últimos N dias.",
            ),
        ] = None,
        slug: Annotated[
            str | None,
            typer.Option(
                "--slug",
                help="Reavalia exclusivamente um slug específico.",
            ),
        ] = None,
        filters_config: Annotated[
            Path,
            typer.Option("--filters-config", envvar="FF_JOBS_FILTERS_CONFIG"),
        ] = DEFAULT_FILTERS_CONFIG_PATH,
        evidence_path: Annotated[
            Path,
            typer.Option("--evidence-path", envvar="FF_JOBS_EVIDENCE_PATH"),
        ] = DEFAULT_EVIDENCE_GRAPH_PATH,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Reavalia localmente vagas `cutoff` (0 HTTP/LLM) ou reseta falhas `build_exhausted`."""
        if apply and dry_run:
            _print_error(
                err_console,
                "Erro em reevaluate",
                "Não combine --apply com --dry-run na mesma execução.",
            )
            raise typer.Exit(code=1)

        try:
            repository = JobRepository(db_path)
            if retry_failed:
                report = retry_failed_builds(
                    repository,
                    since_days=since_days,
                    slug=slug,
                    apply=apply,
                )
            else:
                filters = load_filters_config(filters_config)
                if not evidence_path.is_file():
                    raise FileNotFoundError(
                        f"Grafo de evidências ausente em {evidence_path}. "
                        "Execute 'ff-jobs index' antes de 'reevaluate'."
                    )
                evidence_graph = EvidenceGraph.model_validate_json(
                    evidence_path.read_text(encoding="utf-8")
                )
                report = reevaluate_cutoff_jobs(
                    repository,
                    evidence_graph=evidence_graph,
                    min_must_have_score=filters.min_must_have_score,
                    hard_exclusions=filters.hard_exclusions,
                    since_days=since_days,
                    slug=slug,
                    apply=apply,
                )
        except (FileNotFoundError, ValueError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro em reevaluate", exc)
            raise typer.Exit(code=1) from exc

        mode_banner = (
            "[bold green]APPLY (banco atualizado)[/bold green]"
            if not report.dry_run
            else "[bold yellow]DRY-RUN (sem alterações no banco)[/bold yellow]"
        )

        if report.mode == "retry_failed":
            console.print(
                f"Reavaliação --retry-failed | {mode_banner} | "
                f"Elegíveis: {report.evaluated_count} | Resetadas: {report.applied_count}"
            )
            if report.retry_candidates:
                table = Table(title="Vagas build_exhausted Elegíveis para Retry")
                table.add_column("Slug", style="cyan")
                table.add_column("Empresa")
                table.add_column("Cargo")
                table.add_column("Tentativas", justify="right", no_wrap=True)
                table.add_column("Ação", no_wrap=True)
                table.add_column("Último Erro")
                for item in report.retry_candidates:
                    action = "attempts -> 0" if item.reset_applied else "simulado (dry-run)"
                    table.add_row(
                        escape_markup(item.slug),
                        escape_markup(item.company),
                        escape_markup(item.title),
                        str(item.previous_attempts),
                        action,
                        escape_markup(item.last_error[:80]),
                    )
                console.print(table)
            else:
                console.print("[dim]Nenhuma vaga build_exhausted elegível encontrada.[/dim]")
            return

        console.print(
            f"Reavaliação de Corte ({report.min_must_have_score:.2f}) | {mode_banner} | "
            f"Avaliadas: {report.evaluated_count} | "
            f"Aprovadas: {report.approved_count} | "
            f"Permanecem reprovadas: {report.still_rejected_count} | "
            f"Aplicadas: {report.applied_count} | "
            f"Legadas sem job_spec ignoradas: {report.skipped_legacy_count}"
        )

        if report.candidates:
            table = Table(title="Diff da Reavaliação Local (cutoff)")
            table.add_column("Slug", style="cyan")
            table.add_column("Origem", no_wrap=True)
            table.add_column("Empresa")
            table.add_column("Transição", no_wrap=True)
            table.add_column("Cobertura", justify="right", no_wrap=True)
            table.add_column("must_haves Recém-Cobertos")
            table.add_column("Faltantes")
            for cand in report.candidates:
                old_cov = f"{cand.old_coverage:.2f}" if cand.old_coverage is not None else "n/a"
                cov_diff = f"{old_cov} -> {cand.new_coverage:.2f}"
                origem_str = "external" if cand.job_source == "rebase_external" else "catalog"
                trans_label = (
                    f"[bold green]{cand.transition}[/bold green]"
                    if cand.approved
                    else f"[dim]{cand.transition}[/dim]"
                )
                table.add_row(
                    escape_markup(cand.slug),
                    origem_str,
                    escape_markup(cand.company),
                    trans_label,
                    cov_diff,
                    escape_markup(", ".join(cand.newly_matched_must_haves) or "-"),
                    escape_markup(", ".join(cand.remaining_missing_must_haves[:4]) or "-"),
                )
            console.print(table)
        else:
            console.print("[dim]Nenhuma vaga cutoff com job_spec_json elegível.[/dim]")

        if report.skipped_legacy_count > 0:
            console.print(
                f"[yellow]Aviso:[/yellow] {report.skipped_legacy_count} vaga(s) legada(s) "
                "sem job_spec_json foram ignoradas (não são reavaliadas localmente)."
            )

    @cli_app.command("models")
    def cmd_models(
        provider: Annotated[
            str | None,
            typer.Option(
                "--provider",
                help=(
                    "Filtra modelos suportados ('all', 'gemini', 'claude', 'openai' ou 'ollama')."
                ),
            ),
        ] = None,
        llm_base_url: Annotated[
            str | None,
            typer.Option(
                "--llm-base-url",
                help=(
                    "URL do servidor Ollama local ou cloud privada "
                    "(implica --provider ollama; padrão: OLLAMA_HOST ou http://localhost:11434)."
                ),
            ),
        ] = None,
    ) -> None:
        """Lista modelos suportados (Gemini, Claude, OpenAI) ou instalados no Ollama."""
        import os

        raw_prov = (provider or ("ollama" if llm_base_url else "all")).strip().lower()

        if raw_prov == "ollama":
            raw_url = (
                llm_base_url
                or os.environ.get("FF_JOBS_LLM_BASE_URL")
                or os.environ.get("OLLAMA_HOST")
            )
            resolved_url = normalize_ollama_base_url(raw_url)
            api_key = os.environ.get("FF_JOBS_LLM_API_KEY") or os.environ.get("OLLAMA_API_KEY")

            try:
                models = fetch_ollama_models(base_url=resolved_url, api_key=api_key)
            except LLMError as exc:
                _print_error(err_console, "Erro ao consultar Ollama", exc)
                raise typer.Exit(code=1) from exc

            table = Table(title=f"Modelos Ollama em {resolved_url} ({len(models)})")
            table.add_column("Modelo (--model)", style="cyan")
            table.add_column("Família")
            table.add_column("Parâmetros")
            table.add_column("Quantização")
            table.add_column("Tamanho (GB)", justify="right")

            for item in models:
                details = item.get("details") if isinstance(item.get("details"), dict) else {}
                size_bytes = item.get("size")
                size_gb = (
                    f"{float(size_bytes) / (1024**3):.2f}"
                    if isinstance(size_bytes, int | float)
                    else "-"
                )
                table.add_row(
                    str(item.get("name") or ""),
                    str(details.get("family") or "-"),
                    str(details.get("parameter_size") or "-"),
                    str(details.get("quantization_level") or "-"),
                    size_gb,
                )
            console.print(table)
            return

        selected_filter = None
        if raw_prov != "all":
            try:
                normalized = normalize_provider_name(raw_prov)
            except LLMError as exc:
                _print_error(err_console, "Erro em models", exc)
                raise typer.Exit(code=1) from exc
            if normalized == "ollama":
                selected_filter = None
            else:
                selected_filter = normalized

        catalog = list_supported_models(selected_filter)
        title_scope = selected_filter or "Gemini, Claude e OpenAI"
        table = Table(title=f"Modelos Suportados — {title_scope} ({len(catalog)})")
        table.add_column("Provedor (--provider)", style="magenta")
        table.add_column("Modelo (--model)", style="cyan")
        table.add_column("Aliases")
        table.add_column("Descrição")

        for entry in catalog:
            table.add_row(
                entry.provider,
                entry.model_id,
                ", ".join(entry.aliases) if entry.aliases else "-",
                entry.description,
            )
        console.print(table)
        console.print(
            "[dim]Dica: para listar modelos locais/cloud no Ollama, "
            "execute 'ff-jobs models --provider ollama'.[/dim]"
        )

    def _resolve_optional_email_llm(
        *,
        provider: str | None,
        model: str | None,
        llm_base_url: str | None,
    ) -> LLMClient | None:
        if llm_factory is not None:
            return resolved_llm_factory()
        explicit = any(
            val is not None and val.strip() for val in (provider, model, llm_base_url)
        )
        try:
            return create_llm_client_from_env(
                provider_override=provider,
                model_override=model,
                base_url_override=llm_base_url,
            )
        except LLMConfigurationError:
            if explicit:
                raise
            return None

    @cli_app.command("inbox-sync")
    def cmd_inbox_sync(
        since_days: Annotated[
            int | None,
            typer.Option(
                "--since-days",
                min=1,
                help="Janela de busca em dias (fallback quando não há cursor salvo).",
            ),
        ] = None,
        limit: Annotated[
            int | None,
            typer.Option(
                "--limit",
                min=1,
                help="Quantidade máxima de mensagens lidas por pasta nesta execução.",
            ),
        ] = None,
        dry_run: Annotated[
            bool,
            typer.Option(
                "--dry-run",
                help="Simula leitura e classificação sem persistir nada no SQLite ou Rebase.",
            ),
        ] = False,
        sync_rebase: Annotated[
            bool,
            typer.Option(
                "--sync-rebase",
                help=(
                    "Sincroniza etapas reconciliadas (needs_review=0) no Rebase Jobs "
                    "(PUT /api/v1/eu/vagas/{slug})."
                ),
            ),
        ] = False,
        provider: Annotated[
            str | None,
            typer.Option(
                "--provider",
                help="Provedor LLM para Tier 2 ('gemini', 'claude', 'openai' ou 'ollama').",
            ),
        ] = None,
        model: Annotated[
            str | None,
            typer.Option(
                "--model",
                help=(
                    "Modelo LLM para Tier 2 (ex.: 'qwen3:14b', 'sonnet', 'haiku', 'helium')."
                ),
            ),
        ] = None,
        llm_base_url: Annotated[
            str | None,
            typer.Option(
                "--llm-base-url",
                help="URL base do servidor LLM/Ollama local ou cloud privada.",
            ),
        ] = None,
        email_config: Annotated[
            Path | None,
            typer.Option(
                "--email-config",
                envvar="FF_JOBS_EMAIL_CONFIG",
                help="Caminho para config/email.yaml.",
            ),
        ] = None,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Sincroniza e-mails via IMAP read-only, classifica (Tier 1/2) e projeta etapas."""
        try:
            cfg = load_email_config(
                email_config if email_config is not None else DEFAULT_EMAIL_CONFIG_PATH,
                cli_overrides={"default_since_days": since_days},
                require_file=email_config is not None,
            )
            repository = JobRepository(db_path)
            llm_instance = _resolve_optional_email_llm(
                provider=provider,
                model=model,
                llm_base_url=llm_base_url,
            )

            rebase_ctx: AbstractContextManager[Any] = (
                _managed_ctx(resolved_rebase_factory())
                if sync_rebase
                else nullcontext(None)
            )
            llm_ctx: AbstractContextManager[Any] = (
                _managed_ctx(llm_instance) if llm_instance is not None else nullcontext(None)
            )

            with (
                _managed_ctx(resolved_email_factory(cfg)) as email_provider,
                llm_ctx as active_llm,
                rebase_ctx as active_rebase,
            ):
                external_jobs: list[dict[str, Any]] = []
                if sync_rebase and active_rebase is not None:
                    external_jobs = active_rebase.get_external_jobs()

                report = sync_inbox(
                    repository,
                    email_provider,
                    cfg,
                    llm_client=active_llm,
                    since_days=since_days,
                    limit=limit,
                    dry_run=dry_run,
                    sync_rebase=sync_rebase,
                    rebase_client=active_rebase,
                    external_jobs=external_jobs,
                )
        except (
            FileNotFoundError,
            ValueError,
            EmailClientError,
            LLMError,
            RebaseError,
            FFJobsDBError,
        ) as exc:
            _print_error(err_console, "Erro em inbox-sync", exc)
            raise typer.Exit(code=1) from exc

        mode_label = "DRY-RUN (sem escrita)" if report.dry_run else "sincronização concluída"
        console.print(
            f"[bold green]Inbox sync ({mode_label}):[/bold green] "
            f"{report.messages_fetched} lidos, {report.messages_inserted} novos, "
            f"{report.messages_duplicate} duplicados | "
            f"Tier 1: {report.classified_deterministic}, Tier 2 (LLM): {report.classified_llm}, "
            f"needs_review: {report.needs_review_count}, "
            f"etapas projetadas: {report.stages_projected}"
            + (
                f", Rebase sincronizados: {report.rebase_synced_jobs}"
                if sync_rebase
                else ""
            )
        )

        if report.preview_events:
            table = Table(title=f"Eventos Processados ({len(report.preview_events)})")
            table.add_column("Categoria", style="cyan")
            table.add_column("Origem")
            table.add_column("Empresa")
            table.add_column("Job Slug")
            table.add_column("Conf.", justify="right")
            table.add_column("Review")
            table.add_column("Assunto")

            for ev in report.preview_events:
                table.add_row(
                    str(ev["category"]),
                    str(ev["classifier_source"]),
                    str(ev["company"] or "-"),
                    str(ev["job_slug"] or "-"),
                    f"{float(ev['confidence']):.2f}",
                    "[yellow]SIM[/yellow]" if ev["needs_review"] else "não",
                    str(ev["subject"])[:60],
                )
            console.print(table)

    @cli_app.command("inbox-replay")
    def cmd_inbox_replay(
        reclassify: Annotated[
            bool,
            typer.Option(
                "--reclassify",
                help="Reclassifica todos os envelopes imutáveis em email_messages.",
            ),
        ] = False,
        version_suffix: Annotated[
            str | None,
            typer.Option(
                "--version-suffix",
                help="Sufixo opcional para versionar novas classificações em --reclassify.",
            ),
        ] = None,
        provider: Annotated[
            str | None,
            typer.Option("--provider", help="Provedor LLM opcional para --reclassify."),
        ] = None,
        model: Annotated[
            str | None,
            typer.Option("--model", help="Modelo LLM opcional para --reclassify."),
        ] = None,
        llm_base_url: Annotated[
            str | None,
            typer.Option("--llm-base-url", help="URL base LLM/Ollama para --reclassify."),
        ] = None,
        email_config: Annotated[
            Path | None,
            typer.Option("--email-config", envvar="FF_JOBS_EMAIL_CONFIG"),
        ] = None,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Recalcula deterministicamente reconciliações e projeções `jobs.stage` do Event Store."""
        try:
            cfg = load_email_config(
                email_config if email_config is not None else DEFAULT_EMAIL_CONFIG_PATH,
                require_file=email_config is not None,
            )
            repository = JobRepository(db_path)
            llm_instance = (
                _resolve_optional_email_llm(
                    provider=provider,
                    model=model,
                    llm_base_url=llm_base_url,
                )
                if reclassify
                else None
            )
            llm_ctx: AbstractContextManager[Any] = (
                _managed_ctx(llm_instance) if llm_instance is not None else nullcontext(None)
            )
            with llm_ctx as active_llm:
                report = inbox_replay(
                    repository,
                    cfg,
                    llm_client=active_llm,
                    reclassify=reclassify,
                    version_suffix=version_suffix,
                )
        except (FileNotFoundError, ValueError, LLMError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro em inbox-replay", exc)
            raise typer.Exit(code=1) from exc

        console.print(
            f"[bold green]Replay concluído:[/bold green] "
            f"{report.messages_processed} mensagens, "
            f"{report.reclassified_count} reclassificadas, "
            f"{report.reconciled_count} vínculos atualizados, "
            f"{report.jobs_projected} vagas projetadas | "
            f"state_sha256={report.state_sha256[:16]}"
        )

    @cli_app.command("stats")
    def cmd_stats(
        export_path: Annotated[
            Path | None,
            typer.Option(
                "--export",
                help="Exporta relatório em Markdown ou JSON (ex.: output/tracker.md).",
            ),
        ] = None,
        as_json: Annotated[
            bool,
            typer.Option(
                "--json",
                help="Emite `FunnelMetrics` em JSON puro na saída padrão.",
            ),
        ] = False,
        ghosted_days: Annotated[
            int,
            typer.Option(
                "--ghosted-days",
                min=1,
                help="Dias sem resposta para classificar candidatura como ghosted (padrão: 30).",
            ),
        ] = 30,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Exibe métricas do funil por candidatura destacando o Contador de Rejeições."""
        try:
            repository = JobRepository(db_path)
            metrics = compute_funnel_metrics(repository, ghosted_after_days=ghosted_days)
            if export_path is not None:
                export_funnel_metrics(metrics, export_path, as_json=as_json)
        except (ValueError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro em stats", exc)
            raise typer.Exit(code=1) from exc

        if as_json:
            typer.echo(format_funnel_metrics_json(metrics), nl=False)
            return

        console.print(
            f"[bold red]Contador de Rejeições:[/bold red] "
            f"[bold]{metrics.rejection_count}[/bold] "
            f"({metrics.rejection_rate * 100:.1f}% de {metrics.total_applications} candidaturas)"
        )

        summary = Table(title="Funil de Candidaturas (agregado por application_key)")
        summary.add_column("Métrica", style="cyan")
        summary.add_column("Valor", justify="right")
        summary.add_column("Taxa", justify="right")

        summary.add_row("Candidaturas distintas", str(metrics.total_applications), "100.0%")
        summary.add_row(
            "Respostas",
            str(metrics.total_responses),
            f"{metrics.response_rate * 100:.1f}%",
        )
        summary.add_row("Testes / Avaliações", str(metrics.total_assessments), "-")
        summary.add_row(
            "Entrevistas",
            str(metrics.total_interviews),
            f"{metrics.interview_rate * 100:.1f}%",
        )
        summary.add_row(
            "Ofertas",
            str(metrics.total_offers),
            f"{metrics.offer_rate * 100:.1f}%",
        )
        summary.add_row(
            "[bold red]Rejeições[/bold red]",
            f"[bold red]{metrics.rejection_count}[/bold red]",
            f"[bold red]{metrics.rejection_rate * 100:.1f}%[/bold red]",
        )
        summary.add_row(f"Ghosted (> {ghosted_days}d)", str(metrics.ghosted_count), "-")
        summary.add_row("Aguardando revisão", str(metrics.needs_review_count), "-")
        summary.add_row(
            "Mediana até 1ª resposta",
            (
                f"{metrics.median_days_to_response:.2f} d"
                if metrics.median_days_to_response is not None
                else "N/A"
            ),
            "-",
        )
        summary.add_row(
            "Mediana até rejeição",
            (
                f"{metrics.median_days_to_rejection:.2f} d"
                if metrics.median_days_to_rejection is not None
                else "N/A"
            ),
            "-",
        )
        console.print(summary)

        if metrics.by_company:
            comp_table = Table(title="Quebra por Empresa")
            comp_table.add_column("Empresa", style="cyan")
            comp_table.add_column("Cand.", justify="right")
            comp_table.add_column("Resp.", justify="right")
            comp_table.add_column("Entrev.", justify="right")
            comp_table.add_column("Ofertas", justify="right")
            comp_table.add_column("Rejeições", justify="right", style="red")
            comp_table.add_column("Ghosted", justify="right")

            for row in metrics.by_company:
                comp_table.add_row(
                    row.company,
                    str(row.applications),
                    str(row.responses),
                    str(row.interviews),
                    str(row.offers),
                    str(row.rejections),
                    str(row.ghosted),
                )
            console.print(comp_table)

        if export_path is not None:
            console.print(f"[green]Relatório exportado em:[/green] {export_path}")

    @cli_app.command("rejected")
    def cmd_rejected(
        source: Annotated[
            str | None,
            typer.Option(
                "--source",
                help="Filtra por dismiss_source (cutoff, manual, remote, build_exhausted).",
            ),
        ] = None,
        reason: Annotated[
            str | None,
            typer.Option(
                "--reason",
                help=(
                    "Filtra por dismiss_reason_code (hard_blocker, hard_exclusion, "
                    "low_coverage, build_failed, manual, remote_closed)."
                ),
            ),
        ] = None,
        since_days: Annotated[
            int | None,
            typer.Option(
                "--since-days",
                min=1,
                help="Considera apenas vagas atualizadas nos últimos N dias.",
            ),
        ] = None,
        near_miss_delta: Annotated[
            float,
            typer.Option(
                "--near-miss-delta",
                min=0.0,
                max=1.0,
                help="Janela abaixo do corte para destacar near-misses (padrão: 0.15).",
            ),
        ] = DEFAULT_NEAR_MISS_DELTA,
        limit: Annotated[
            int,
            typer.Option(
                "--limit",
                min=1,
                help="Limite máximo de itens por tabela no relatório (padrão: 20).",
            ),
        ] = DEFAULT_REJECTED_LIMIT,
        export_path: Annotated[
            Path | None,
            typer.Option(
                "--export",
                help="Exporta relatório em Markdown ou JSON (ex.: output/rejected.md).",
            ),
        ] = None,
        as_json: Annotated[
            bool,
            typer.Option(
                "--json",
                help="Emite `RejectedReport` em JSON puro na saída padrão.",
            ),
        ] = False,
        evidence_path: Annotated[
            Path,
            typer.Option("--evidence-path", envvar="FF_JOBS_EVIDENCE_PATH"),
        ] = DEFAULT_EVIDENCE_GRAPH_PATH,
        sources_config: Annotated[
            Path,
            typer.Option("--sources-config", envvar="FF_JOBS_SOURCES_CONFIG"),
        ] = DEFAULT_SOURCES_CONFIG_PATH,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Analisa vagas ignoradas, ranking de `must_haves` ausentes e near-misses."""
        try:
            evidence_graph: EvidenceGraph | None = None
            if evidence_path.is_file():
                evidence_graph = EvidenceGraph.model_validate_json(
                    evidence_path.read_text(encoding="utf-8")
                )
            sources_repos: list[str] | None = None
            if sources_config.is_file():
                sources_repos = list(load_sources_config(sources_config).repos)

            repository = JobRepository(db_path)
            report = compute_rejected_report(
                repository,
                source=source,
                reason=reason,
                since_days=since_days,
                near_miss_delta=near_miss_delta,
                limit=limit,
                evidence_graph=evidence_graph,
                sources_repos=sources_repos,
            )
            if export_path is not None:
                export_rejected_report(report, export_path, as_json=as_json)
        except (ValueError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro em rejected", exc)
            raise typer.Exit(code=1) from exc

        if as_json:
            typer.echo(format_rejected_report_json(report), nl=False)
            return

        console.print(
            f"[bold]Vagas ignoradas:[/bold] {report.total_rejected} | "
            f"cutoff: {report.cutoff_count} | "
            f"build_exhausted: {report.build_exhausted_count} | "
            f"manual: {report.manual_count} | "
            f"remote: {report.remote_count} | "
            f"legados: {report.legacy_count}"
        )

        if report.by_source:
            src_table = Table(title="Distribuição por Origem (dismiss_source)")
            src_table.add_column("Origem", style="cyan")
            src_table.add_column("Qtd", justify="right")
            src_table.add_column("Participação", justify="right")
            for bucket in report.by_source:
                src_table.add_row(bucket.key, str(bucket.count), f"{bucket.share * 100:.1f}%")
            console.print(src_table)

        if report.by_reason_code:
            rsn_table = Table(title="Distribuição por Motivo (dismiss_reason_code)")
            rsn_table.add_column("Motivo", style="cyan")
            rsn_table.add_column("Qtd", justify="right")
            rsn_table.add_column("Participação", justify="right")
            for bucket in report.by_reason_code:
                rsn_table.add_row(bucket.key, str(bucket.count), f"{bucket.share * 100:.1f}%")
            console.print(rsn_table)

        if report.missing_must_haves:
            gap_table = Table(title="Top must_haves Ausentes (low_coverage)")
            gap_table.add_column("Termo", style="cyan")
            gap_table.add_column("Qtd", justify="right")
            gap_table.add_column("Tipo de Gap")
            gap_table.add_column("Diagnóstico")
            for stat in report.missing_must_haves:
                if stat.gap_type == "potential_indexing_or_synonym_gap":
                    gap_label = "[yellow]indexação/sinônimo[/yellow]"
                else:
                    gap_label = "[dim]portfólio[/dim]"
                gap_table.add_row(
                    escape_markup(stat.display_term),
                    str(stat.count),
                    gap_label,
                    escape_markup(stat.gap_hint),
                )
            console.print(gap_table)
            console.print(
                "[dim]Política anti-alucinação: nunca adicione tecnologias não comprovadas ao CV; "
                "reavalie apenas evidências reais já existentes ou declaradas.[/dim]"
            )

        if report.near_misses:
            nm_table = Table(title=f"Near-Misses (delta <= {report.near_miss_delta:.2f})")
            nm_table.add_column("Slug", style="cyan")
            nm_table.add_column("Empresa")
            nm_table.add_column("Cargo")
            nm_table.add_column("Cobertura/Corte", justify="right", no_wrap=True)
            nm_table.add_column("Faltantes")
            nm_table.add_column("Faixa Mensal", style="green")
            nm_table.add_column("Legado", no_wrap=True)
            for nm in report.near_misses:
                nm_table.add_row(
                    escape_markup(nm.slug),
                    escape_markup(nm.company),
                    escape_markup(nm.title),
                    f"{nm.coverage:.2f} / {nm.min_must_have_score:.2f}",
                    escape_markup(", ".join(nm.missing_must_haves[:4]) or "-"),
                    escape_markup(nm.salary_display or "-"),
                    "sim" if nm.is_legacy else "não",
                )
            console.print(nm_table)

        if report.items:
            items_table = Table(title=f"Vagas Ignoradas ({len(report.items)})")
            items_table.add_column("Slug", style="cyan")
            items_table.add_column("Fonte", no_wrap=True)
            items_table.add_column("Origem", no_wrap=True)
            items_table.add_column("Motivo", no_wrap=True)
            items_table.add_column("Cobertura", justify="right", no_wrap=True)
            items_table.add_column("Tent.", justify="right", no_wrap=True)
            items_table.add_column("Legado", no_wrap=True)
            items_table.add_column("Resumo")
            for item in report.items:
                cov_str = (
                    f"{item.must_have_coverage:.2f}"
                    if item.must_have_coverage is not None
                    else "-"
                )
                src_label = "external" if item.job_source == "rebase_external" else "catalog"
                items_table.add_row(
                    escape_markup(item.slug),
                    src_label,
                    escape_markup(item.dismiss_source),
                    escape_markup(item.dismiss_reason_code),
                    cov_str,
                    str(item.attempts),
                    "sim" if item.is_legacy else "não",
                    escape_markup(item.reason_summary[:80]),
                )
            console.print(items_table)

        if export_path is not None:
            console.print(f"[green]Relatório exportado em:[/green] {export_path}")

    @cli_app.command("events")
    def cmd_events(
        category: Annotated[
            str | None,
            typer.Option(
                "--category",
                help="Filtra por EmailCategory (ex.: REJECTION, INTERVIEW, OFFER).",
            ),
        ] = None,
        company: Annotated[
            str | None,
            typer.Option("--company", help="Filtra por substring do nome da empresa."),
        ] = None,
        unmatched: Annotated[
            bool,
            typer.Option(
                "--unmatched",
                help="Exibe apenas eventos sem vínculo com vaga local (`job_slug IS NULL`).",
            ),
        ] = False,
        needs_review: Annotated[
            bool,
            typer.Option(
                "--needs-review",
                help="Exibe apenas eventos marcados com `needs_review = 1`.",
            ),
        ] = False,
        limit: Annotated[
            int,
            typer.Option("--limit", min=1, help="Limite máximo de eventos exibidos (padrão: 30)."),
        ] = 30,
        db_path: Annotated[
            Path,
            typer.Option("--db-path", envvar="FF_JOBS_DB_PATH"),
        ] = DEFAULT_DB_PATH,
    ) -> None:
        """Lista eventos classificados do Event Store com filtros combináveis."""
        parsed_category: EmailCategory | None = None
        if category is not None and category.strip():
            try:
                parsed_category = EmailCategory(category.strip().upper())
            except ValueError as exc:
                valid = ", ".join(c.value for c in EmailCategory)
                _print_error(
                    err_console,
                    "Categoria inválida",
                    f"{category!r} (válidas: {valid}).",
                )
                raise typer.Exit(code=1) from exc

        try:
            repository = JobRepository(db_path)
            events_list = repository.list_email_classifications(
                category=parsed_category,
                company=company,
                unmatched_only=unmatched,
                needs_review_only=needs_review,
                latest_only=True,
                limit=limit,
            )
            messages_map = {m.message_id: m for m in repository.list_email_messages()}
        except (ValueError, FFJobsDBError) as exc:
            _print_error(err_console, "Erro em events", exc)
            raise typer.Exit(code=1) from exc

        table = Table(title=f"Eventos de Recrutamento ({len(events_list)})")
        table.add_column("Data", no_wrap=True)
        table.add_column("Categoria", style="cyan", no_wrap=True)
        table.add_column("Empresa")
        table.add_column("Job Slug")
        table.add_column("App Key")
        table.add_column("Conf.", justify="right", no_wrap=True)
        table.add_column("Review", no_wrap=True)
        table.add_column("Evidência")

        for item in events_list:
            msg = messages_map.get(item.message_id)
            date_str = (msg.received_at if msg is not None else item.created_at)[:10]
            table.add_row(
                date_str,
                item.category.value,
                item.company or "-",
                item.job_slug or "-",
                item.application_key or "-",
                f"{item.confidence:.2f}",
                "[yellow]SIM[/yellow]" if item.needs_review else "não",
                (item.evidence_quote or "-")[:50],
            )
        console.print(table)

    return cli_app


app = create_app()

if __name__ == "__main__":
    app()
