# ADR-0015: Gestão Local-First e Enriquecimento Assíncrono de Vagas Externas

- **Status**: Aceito
- **Data**: 2026-12-28

## Contexto
A API v1 do Rebase Jobs mantém vagas externas (`/api/v1/eu/externas`) separadas do catálogo público (`/api/v1/agent/jobs` e `/api/v1/eu/vagas`) e rejeita (`HTTP 422 invalid_params`) campos como `local`, `modelo`, `descricao`, `skills` e `versao_do_cv` em `PUT /api/v1/eu/externas/{id}`. Para integrar vagas externas ao pipeline completo do `ff-jobs` (`build`, `queue`, `rejected`, `reevaluate`, `mark-applied`, `dismiss`, `inbox-sync` e `stats`) sem adicionar brokers externos (Redis/RabbitMQ/Celery), sem Playwright/Selenium e sem alterar `templates/ats_optmized.tex` ([ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md)), o `CHECK` de `jobs.status` ([ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md)) ou os 5 gates de `verify.py` ([ADR-0005](0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md)), adotou-se a arquitetura especificada com base no `SRS-FFJ-EXT-001` (`1.1.0-draft`).

## Decisão

1. **Modelo *Local-First* Desacoplado por Fila SQLite (`src/ff_jobs/db.py`, `src/ff_jobs/enrichment.py`):**
   - A tabela `jobs` recebeu apenas `3` colunas ortogonais idempotentes via `PRAGMA table_info('jobs')`: `source` (`'catalog' | 'rebase_external'`, default `'catalog'`), `external_id` (com índice `UNIQUE` parcial `WHERE external_id IS NOT NULL`) e `enriched_at`.
   - O controle de coleta foi isolado em `external_enrichment_queue` (`job_slug PK FK ON DELETE CASCADE`, `url` anulável com `CHECK (url IS NULL OR length(trim(url)) > 0)`, `state IN ('PENDING', 'DONE', 'NEEDS_MANUAL', 'FAILED')`, `collection_method` restrito aos `6` métodos canônicos, `lease_owner`, `lease_expires_at`).
   - `SQLiteEnrichmentQueue.claim_pending` opera sob `BEGIN IMMEDIATE` gravando um *lease* temporário (`lease_owner` + `lease_expires_at`) **sem mutar `state` antes da conclusão da coleta**: isso serializa execuções concorrentes (`enrich-externals` manual vs. `systemd --user`) e preserva *crash-safety* (`SIGKILL` mantém o item em `PENDING`, reelegível após expirar o *lease*).
   - `JobRepository.list_pending_for_build` exclui registros-esqueleto (`source = 'rebase_external' AND enriched_at IS NULL` ou sem `description_md`/`description` útil), impedindo chamadas LLM em anúncios vazios.

2. **Matriz Estado × Evento e Resolução de Lacunas do SRS:**
   - **Troca de `link` em qualquer estado (`PENDING`, `FAILED`, `NEEDS_MANUAL`, `DONE`)**: quando `fetch` ou `add-external` observa nova URL não vazia distinta da anterior, reenfileira para `PENDING` (`attempts = 0`, `next_retry_at = NULL`, `last_error = NULL`), preservando `raw_payload`/`enriched_at` locais até o próximo sucesso.
   - **`--fixada` sem `--etapa`**: bloqueado pré-voo (exit `2`) apenas na criação (`--id` omitido); com `--id` explícito, envia o `PUT` único (`RNF-PERF-001`) delegando verificação remota ao servidor.
   - **Falha SQLite após `PUT` remoto `200`/`201`**: `JobRepository` é aberto/migrado antes da rede; se a persistência posterior falhar, a CLI falha com exit `1` imprimindo `external_id`, `slug` (`ext-<uuid>`) e instruções idempotentes (`ff-jobs fetch --include-externals` ou `ff-jobs add-external --id <uuid>`).
   - **Vagas `encerrada` no Rebase**: se `historico` contiver `aplicada`/`processo`/`oferta`, preserva/promove `status = 'APPLIED'` (sem `remote_closed`) e projeta `ApplicationStage.REJECTED` ou `WITHDRAWN` conforme `desfecho`.

3. **Cliente Rebase e Cache TTL Persistente (`src/ff_jobs/rebase.py`):**
   - Adicionados `get_external_job` e `upsert_external_job` (serialização `exclude_unset=True`, preservação explícita de `null` para `--clear`/`--clear-link`, bloqueio/remoção de `versao_do_cv` conforme [ADR-0003](0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md)), além de paginação defensiva em `get_external_jobs`.
   - Mapeados `409 in_catalog` (`RebaseInCatalogError` com extração em cascata de `catalog_slug`), `409 conflict` (`RebaseConflictError`) e `405` (`RebaseMethodNotAllowedError`), com captura e aviso de `meta.ignored_params`.
   - Implementado cache em `data/meta_cache.json` (`FF_JOBS_META_CACHE_PATH`, TTL padrão `86400s` via `FF_JOBS_META_CACHE_TTL_SECONDS`) com escrita atômica (`tempfile` + `os.replace`) e fallback gracioso para cache expirado em falha de rede.

4. **Coletor Externo Seguro e Normalização Tier 1 (`src/ff_jobs/external_collector.py`):**
   - `HTTPExternalJobCollector` utiliza instância `httpx.Client` própria sem `REBASE_API_TOKEN`/`Authorization`, delay por domínio (`FF_JOBS_ENRICH_DOMAIN_DELAY = 1.0s`), timeouts (`5s` connect, `15s` read via `FF_JOBS_ENRICH_TIMEOUT`) e streaming limitado (`2 MiB` HTML / `5 MiB` JSON).
   - **Proteção SSRF (`validate_url_ssrf`)**: aceita apenas `http`/`https`, rejeita credenciais embutidas e literais IPv4 não canônicos (hex, octal, inteiro decimal, abreviado), resolve DNS antes da conexão e a cada redirecionamento (máx. `5` hops) e desembrulha IPv4-mapped IPv6 (`::ffff:...`), `6to4` e `teredo`, bloqueando loopback, privados, link-local, CGNAT (`100.64.0.0/10`), multicast e reservados. *Risco residual documentado*: janela teórica TOCTOU de *DNS rebinding* entre resolução pré-conexão e socket TCP.
   - Coleta determinística em camadas: APIs JSON públicas ATS (Greenhouse, Lever, Ashby) $\to$ `JSON-LD` (`JobPosting`, direto ou `@graph`) $\to$ `OpenGraph`/HTML (`html.parser` stdlib), com limiar mínimo de `100` caracteres para coleta automática.
   - Extração Tier 1 de `skills` (`0` tokens LLM) contra os slugs oficiais de `meta_cache.json`, com guardas estritas de contexto/caixa para tokens curtos ou ambíguos (`go` vs. `"go to"`, `c`, `r`, `sql`, `ios`, `llm`, `sre`, `ai`, `ml`), além de normalização salarial via `salary.py` preservando estritamente o *airgap* salarial ([ADR-0010](0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md)).

5. **CLI Injetável e Integração com Fluxos Existentes (`src/ff_jobs/cli.py`, `email_tracker.py`, `metrics.py`):**
   - `create_app` ([ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)) ganhou `enrichment_queue_factory`, `external_collector_factory` e `clock`.
   - Adicionados `ff-jobs add-external`, `ff-jobs enrich-externals`, flags `--include-externals/--no-externals` (default `True`), `--enrich-externals` e `--enrich-limit` em `ff-jobs fetch`.
   - Roteamento por `job.source`: `mark-applied` e `inbox-sync --sync-rebase` enviam para `PUT /api/v1/eu/externas/{external_id}`; `dismiss --hide-remote` falha *fail-fast* (exit `1`) em externas; `queue`, `rejected` e `reevaluate` exibem origem (`catalog` vs. `external`); `resolve_application` e `compute_funnel_metrics` unificam `ext-<uuid>` e `<uuid>` na mesma chave canônica `ext:<uuid>`.

## Tratamento de TBDs (`TBD-01`..`TBD-07`)

| TBD | Status | Resolução Adotada |
| :--- | :--- | :--- |
| `TBD-01` | Isolado em constantes | Limites confirmados do SRS (`proximo_passo=200`, `salario_do_processo=120`, `contatos=10`/`120`/`120`/`254`) + limites conservadores isolados em `schemas.py` (`200`/`2048`/`4000`). |
| `TBD-02` | Isolado em constantes | `tipo`/`desfecho` aceitam `NonBlankStr` sem `\u0000` (exigindo `etapa=='encerrada'` para `desfecho`); `REJECTION_DESFECHOS` e `WITHDRAWN_DESFECHOS` isolados em `schemas.py`. |
| `TBD-03` | Degradação graciosa | Adapters JSON públicos para Greenhouse, Lever e Ashby isolados em `external_collector.py` com degradação estrutural para `JSON-LD`/`OpenGraph`. |
| `TBD-04` | Cascata defensiva | `_extract_in_catalog_slug` verifica `error.slug`, `error.meta.slug`, `meta.slug`, `data.slug` e regex sobre `error.message`. |
| `TBD-05` | Confirmado + defensivo | `get_external_jobs` faz `1` requisição por padrão (`RNF-PERF-002`) e pagina apenas se `meta.paginas > meta.pagina`. |
| `TBD-06` | Confirmado no código | `_parse_catalog_meta` combina `slug`, `label` e eventuais `synonyms`/`aliases` do `/meta` com `_LEXICAL_SYNONYMS` filtrado aos slugs oficiais. |
| `TBD-07` | Confirmado no código | Esqueletos externos são inicializados com `hiring_models = '["nao-informado"]'`, compatível com `salary.py`, `queue`, `rejected` e `build`. |

## Operação Local Recomendada (`systemd --user`)

Trecho opcional para posicionar `enrich-externals` entre `fetch` e `build` em `~/.config/systemd/user/ff-jobs.service` (sem editar arquivos fora do repositório):

```ini
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs index
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs fetch --max-pages 2
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs enrich-externals --limit 10
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs build --limit 5
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs queue --export output/fila.md
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs inbox-sync --provider ollama --model qwen3:14b
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs stats --export output/tracker.md
```

## Consequências

### Positivas
- Vagas externas compartilham integralmente o pipeline fail-closed de currículos, auditoria de descartes, reavaliação local e métricas de funil sem duplicação em `stats`.
- Zero dependências externas de runtime, zero uso de browser headless e zero chamadas a LLM fora de `ff-jobs build`.

### Negativas / Trade-offs
- Portais protegidos por login/anti-bot ou SPA puro sem `JSON-LD` caem em `NEEDS_MANUAL`, exigindo fornecimento explícito via `--jd-file` ou `--jd-stdin`.
- A mitigação SSRF pré-conexão sem pinagem de IP no transporte mantém o risco teórico residual de *DNS rebinding* (TOCTOU) documentado em `validate_url_ssrf`.
