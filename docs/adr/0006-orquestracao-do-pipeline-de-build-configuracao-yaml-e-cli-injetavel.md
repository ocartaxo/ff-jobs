# ADR-0006: Orquestração Fail-Closed do Pipeline de Build, Configuração YAML Tipada e CLI com Injeção de Dependências

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com os subsistemas de especificação do template ([ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md)), banco SQLite ([ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md)), cliente REST do Rebase Jobs ([ADR-0003](0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md)), grafo de evidências e schemas ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md)) e renderização/verificação LaTeX ([ADR-0005](0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md)) concluídos isoladamente, faltava acoplá-los em um fluxo fim a fim operável via terminal e agendável por `systemd --user` (Etapa 6 / commit `19027fa`). Quatro desafios arquiteturais motivaram esta etapa:

1. Corte precoce de custo de inferência: sintetizar e compilar currículos LaTeX para vagas com bloqueios eliminatórios ou baixa cobertura de `must_haves` desperdiça cota de LLM e tempo de CPU.
2. Convergência controlada sob falhas de gate: quando um currículo reprova no `verify_cv` (ex.: `2` páginas, `Overfull \hbox` ou `project.summary > 150` chars), o modelo precisa receber os erros exatos dos gates para compactar/corrigir `CVData` sem entrar em *loop* infinito.
3. Isolamento entre falhas de vaga individual e falhas sistêmicas de infraestrutura: um erro de validação em uma vaga não deve abortar o lote, mas uma falha global de credencial (`LLMConfigurationError`) ou esgotamento de cota (`LLMQuotaExceededError`) não pode incrementar `attempts` no SQLite e queimar a janela de `3` tentativas das vagas pendentes.
4. Escopo estrito sem automação de navegador e sem *singletons* globais: o serviço deve parar na entrega auditável da fila `(cv_pdf_path, apply_url)`, permitindo testes fim a fim da CLI sem rede nem estado global mutável.

## Decisão
Foram implementados `src/ff_jobs/config.py`, `src/ff_jobs/pipeline.py`, `src/ff_jobs/cli.py`, o contrato `LLMClient` em `src/ff_jobs/llm.py`, `config/business_metrics.example.yaml` e `tests/test_cli.py`, estruturados em quatro frentes:

1. **Configuração Local Tipada com Expansão de Ambiente (`src/ff_jobs/config.py`):**
   - Definidos `FiltersConfig(StrictSchema)` (`target_stack`, `skills_modo`, `nivel`, `modelo`, `q`, `onde`, `empresa`, `minhas_skills`, `por_pagina`, `hard_exclusions`, `min_must_have_score` em $[0.0, 1.0]$ com padrão `0.60`) e `SourcesConfig(StrictSchema)` (`git_author`, `repos`, `business_metrics_path`, `template_path`).
   - `load_filters_config`, `load_sources_config` e `load_candidate_context` expandem variáveis de ambiente e `~` via `_expand_path` (`os.path.expandvars` + `Path.expanduser`), validam arquivos YAML/JSON via `yaml.safe_load` + Pydantic estrito e levantam `FileNotFoundError` orientando a cópia a partir de `config/*.example.yaml`.

2. **Protocolo `LLMClient` e Orquestração de Vaga com *Hard-Blocker Gate* e *Retry Loop* (`src/ff_jobs/pipeline.py`):**
   - Definido o protocolo `@runtime_checkable class LLMClient(Protocol)` com dois métodos puros de dados estruturados: `extract_job_spec(...) -> JobSpec` e `synthesize_cv(..., gate_errors, previous_cv_data) -> CVData`.
   - `process_new_job` exige `job.status == JobStatus.NEW`, extrai `JobSpec` e executa imediatamente `job_spec.evaluate_cutoff` sobre o texto concatenado de título, empresa e descrição (`_extract_searchable_job_text`). Se `not decision.approved`, chama `repository.mark_dismissed(job.slug, reason=reason)` com `cycles_used=0` e retorna `JobBuildOutcome(outcome="DISMISSED")` sem invocar `synthesize_cv`.
   - Para vagas aprovadas no corte, `process_new_job` grava `vaga.json` e `job_spec.json` em `output/<slug>/` e executa até `MAX_BUILD_CYCLES = 3` ciclos de `synthesize_cv -> write_cv_tex -> verify_cv`.
   - Em `report.passed` (`5/5 PASS`), confirma existência física do PDF e de `report.sha256["cv_pdf"]`, transiciona a vaga via `repository.mark_ready_to_apply` e retorna `JobBuildOutcome(outcome="READY_TO_APPLY")`.
   - Em falha de schema, renderização ou gate, formata cada erro como `"Gate <N> (<nome>): <erro>"`, persiste `verification_cycle_<cycle>.json` e realimenta `gate_errors` e `previous_cv_data` no ciclo seguinte. Esgotados os `3` ciclos, persiste `build_failure.log` e `build_failure.log.json` e invoca `repository.record_build_failure(job.slug, failure_summary[:1000])`.

3. **Isolamento de Lote vs. Propagação *Fail-Fast* de Erros Sistêmicos (`build_pending_jobs`):**
   - `build_pending_jobs` itera sobre `Sequence[JobRecord]` capturando falhas de validação/geração por vaga para prosseguir o lote, porém relança imediatamente `(LLMConfigurationError, LLMQuotaExceededError)` antes de qualquer escrita em `attempts` no SQLite, preservando intactas as vagas `NEW` quando a chave de API está inválida ou a cota HTTP `429` foi esgotada.

4. **CLI Completa com Fábrica Injetável (`src/ff_jobs/cli.py`, `tests/test_cli.py`):**
   - `create_app(*, rebase_factory=None, llm_factory=None) -> typer.Typer` constrói a aplicação `typer` sem estado global, gerenciando o ciclo de vida de clientes HTTP ou *mocks* simples via `_managed_ctx` (`nullcontext` quando o *mock* não implementa protocolo de contexto).
   - Implementados os subcomandos operacionais:
     - `ff-jobs index [--force]`: constrói ou reutiliza `data/evidence_graph.json` exibindo contagem separada de `code_authored` e `declared_metric`;
     - `ff-jobs fetch [--max-pages N]`: cruza `GET /api/v1/eu/vagas` com `GET /api/v1/agent/jobs` (sincronizando vagas `is_already_applied` via `sync_already_applied`, ignorando vagas `encerrada`/`oculta` e inserindo inéditas via `upsert_new_job`);
     - `ff-jobs build [--limit 5] [--slug <slug>]`: processa vagas `NEW` pendentes (`attempts < 3`, `dismissed = 0`) e renderiza tabela `rich` com resultado, *score* e ciclos;
     - `ff-jobs queue [--export output/fila.md]`: lista a fila `READY_TO_APPLY` sinalizando URLs duplicadas na tabela e no checklist Markdown `- [ ]`;
     - `ff-jobs mark-applied <slug> [--no-sync] [--allow-from-new]`: marca `APPLIED` no SQLite e sincroniza `etapa="aplicada"` no Rebase com `nota="Aplicada via ff-jobs | score=... | cv_sha256=..."`;
     - `ff-jobs dismiss <slug> [--hide-remote] [--reason "..."]`: marca `dismissed = 1` localmente e opcionalmente chama `PUT /api/v1/eu/ocultas/{slug}`.
   - `tests/test_cli.py` verifica o ciclo completo `index -> fetch -> build -> queue -> mark-applied -> dismiss`, a retenção de logs após `3` ciclos falhos e o não-incremento de `attempts` sob `LLMQuotaExceededError`.

## Alternativas Consideradas
- **Automatizar o preenchimento de formulários de candidatura com Playwright/Selenium ao final do `build`**: descartada por fragilidade elevada frente a plataformas ATS heterogêneas (Workday, Greenhouse, Gupy, Lever), riscos de bloqueio anti-bot e perda de revisão humana final antes do envio; a entrega da fila verificada com checklist Markdown e `apply_url` mantém determinismo e baixa manutenção.
- **Instanciar `RebaseClient` e `StructuredHTTPLLMClient` como *singletons* em escopo de módulo e usar `unittest.mock.patch` nos testes**: descartada porque acoplaria testes a caminhos internos de importação e criaria efeitos colaterais entre invocações de `CliRunner`; `create_app(rebase_factory=..., llm_factory=...)` garante injeção explícita.
- **Contabilizar `LLMQuotaExceededError` (HTTP `429`) como falha de build da vaga (`record_build_failure`)**: descartada porque 3 execuções agendadas durante indisponibilidade de cota esgotariam `max_attempts=3` e congelariam permanentemente vagas válidas que sequer chegaram a ser avaliadas.

## Consequências

### Positivas
- **Auto-recuperação guiada por diagnóstico formal**: o *feedback* estruturado dos erros dos 5 gates permite ao LLM compactar *bullets* ou remover termos não ancorados nos ciclos `2` e `3` sem intervenção manual e sem flexibilizar o verificador *fail-closed*.
- **Operação *headless* idempotente para `systemd --user`**: a sequência `index -> fetch -> build -> queue --export` pode rodar em *timer* periódico sem reprocessar vagas já prontas, aplicadas ou descartadas.

### Negativas / Trade-offs
- **Latência e custo multiplicados em vagas limítrofes**: uma vaga cujo conteúdo oscile no limite de 1 página A4 pode consumir até `1 + 3 = 4` chamadas estruturadas ao LLM e `3` compilações `latexmk -lualatex` antes de convergir ou falhar.
- **Passo manual obrigatório de submissão e confirmação**: o usuário precisa submeter o PDF no portal externo e executar `ff-jobs mark-applied <slug>` para fechar o ciclo no SQLite e no Rebase Jobs.
