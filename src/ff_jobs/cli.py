"""Interface de linha de comando completa do `ff-jobs` (`typer` + `rich`)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from ff_jobs import __version__
from ff_jobs.config import (
    DEFAULT_DB_PATH,
    DEFAULT_FILTERS_CONFIG_PATH,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_SOURCES_CONFIG_PATH,
    load_candidate_context,
    load_filters_config,
    load_sources_config,
)
from ff_jobs.db import (
    FFJobsDBError,
    JobRepository,
    JobStatus,
    ReadyQueueItem,
)
from ff_jobs.evidence import (
    DEFAULT_EVIDENCE_GRAPH_PATH,
    build_evidence_graph_with_status,
)
from ff_jobs.llm import (
    LLMClient,
    LLMError,
    create_llm_client_from_env,
    fetch_ollama_models,
    list_supported_models,
    normalize_ollama_base_url,
    normalize_provider_name,
)
from ff_jobs.pipeline import build_pending_jobs
from ff_jobs.rebase import RebaseClient, RebaseError, TrackedJob
from ff_jobs.schemas import EvidenceGraph
from ff_jobs.verify import DEFAULT_BASELINE_PATH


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
        dup_badge = (
            f" ⚠️ **URL DUPLICADA com {', '.join(item.duplicate_slugs)}**"
            if item.duplicate_apply_url
            else ""
        )
        lines.append(
            f"- [ ] **{item.company} — {item.title}** (`{item.slug}`) | "
            f"Score: `{score_str}` | PDF: `{item.cv_pdf_path}` | "
            f"[Aplicar]({item.apply_url}){dup_badge}"
        )
    lines.append("")
    return "\n".join(lines)


def _managed_ctx(obj: Any) -> AbstractContextManager[Any]:
    if hasattr(obj, "__enter__") and hasattr(obj, "__exit__"):
        return obj  # type: ignore[return-value]
    return nullcontext(obj)


def create_app(
    *,
    rebase_factory: Callable[[], Any] | None = None,
    llm_factory: Callable[[], LLMClient] | None = None,
) -> typer.Typer:
    """Cria a aplicação Typer com injeção explícita de dependências (sem estado global)."""
    cli_app = typer.Typer(
        name="ff-jobs",
        help=(
            "Serviço CLI local para coleta de vagas no Rebase Jobs e geração determinística "
            "e fail-closed de currículos em LaTeX/PDF."
        ),
        no_args_is_help=True,
        add_completion=False,
    )
    console = Console()
    err_console = Console(stderr=True)

    resolved_rebase_factory = rebase_factory or (lambda: RebaseClient())
    resolved_llm_factory = llm_factory or (lambda: create_llm_client_from_env())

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
            err_console.print(f"[bold red]Erro no index:[/bold red] {exc}")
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
        """Coleta vagas no Rebase Jobs deduplicando com `eu/vagas` (`NEW` / `APPLIED`)."""
        try:
            filters = load_filters_config(filters_config)
            repository = JobRepository(db_path)

            synced_applied = 0
            inserted_new = 0
            skipped_existing_or_hidden = 0

            with _managed_ctx(resolved_rebase_factory()) as rebase_client:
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

                filter_mapping = filters.model_dump()
                for page_num in range(1, max_pages + 1):
                    page_res = rebase_client.fetch_agent_jobs(filter_mapping, page=page_num)
                    for raw_job in page_res.jobs:
                        meta = _extract_job_metadata(raw_job)
                        slug = meta["slug"]
                        if not slug or raw_job.get("oculta") is True or slug in skip_slugs:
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
                        else:
                            skipped_existing_or_hidden += 1
                    if not page_res.has_next:
                        break
        except (FileNotFoundError, ValueError, RebaseError, FFJobsDBError) as exc:
            err_console.print(f"[bold red]Erro no fetch:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc

        console.print(
            f"[bold green]Coleta concluída:[/bold green] "
            f"{inserted_new} novas (NEW), "
            f"{synced_applied} sincronizadas como APPLIED, "
            f"{skipped_existing_or_hidden} ignoradas/já existentes."
        )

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
                    "Modelo LLM (ex.: 'opus', 'sonnet', 'gpt-6.3-astra', 'neon', 'qwen3:14b'; "
                    "sobrepõe FF_JOBS_LLM_MODEL)."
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
            err_console.print(f"[bold red]Erro no build:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc

        table = Table(title="Resultado do Build (ff-jobs)")
        table.add_column("Slug", style="cyan")
        table.add_column("Empresa")
        table.add_column("Cargo")
        table.add_column("Resultado")
        table.add_column("Score", justify="right")
        table.add_column("Ciclos", justify="right")
        table.add_column("Artefato / Motivo")

        for item in outcomes:
            detail = str(item.pdf_path) if item.pdf_path is not None else (item.reason or "")
            table.add_row(
                item.slug,
                item.company,
                item.title,
                item.outcome,
                f"{item.match_score:.2f}",
                str(item.cycles_used),
                detail,
            )
        console.print(table)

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
        table.add_column("Empresa")
        table.add_column("Cargo")
        table.add_column("Score", justify="right")
        table.add_column("Caminho do PDF")
        table.add_column("Apply URL")

        for item in items:
            score_str = f"{item.match_score:.2f}" if item.match_score is not None else "-"
            url_display = (
                f"{item.apply_url} [bold yellow](DUPLICADA: "
                f"{', '.join(item.duplicate_slugs)})[/bold yellow]"
                if item.duplicate_apply_url
                else item.apply_url
            )
            table.add_row(
                item.slug,
                item.company,
                item.title,
                score_str,
                item.cv_pdf_path or "",
                url_display,
            )
        console.print(table)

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
                    rebase_client.mark_job_applied(
                        slug=updated.slug,
                        nota=nota,
                        proximo_passo="Aguardar retorno da empresa",
                    )
        except (FFJobsDBError, RebaseError, ValueError) as exc:
            err_console.print(f"[bold red]Erro em mark-applied:[/bold red] {exc}")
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
            repository.mark_dismissed(slug, reason=reason)
            if hide_remote:
                with _managed_ctx(resolved_rebase_factory()) as rebase_client:
                    rebase_client.hide_job(slug)
        except (FFJobsDBError, RebaseError, ValueError) as exc:
            err_console.print(f"[bold red]Erro em dismiss:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc

        remote_msg = " + ocultada no Rebase" if hide_remote else ""
        console.print(f"[bold green]Vaga {slug!r} descartada localmente{remote_msg}.[/bold green]")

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
                err_console.print(f"[bold red]Erro ao consultar Ollama:[/bold red] {exc}")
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
                err_console.print(f"[bold red]Erro em models:[/bold red] {exc}")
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

    return cli_app


app = create_app()

if __name__ == "__main__":
    app()
