# ADR-0009: Rastreamento de Modelo LLM Efetivo em Fallback, Relatório e SQLite

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Com a cadeia automática de *fallback* entre modelos de um mesmo provedor ([ADR-0007](0007-sintese-estruturada-multi-provedor-llm-fallback-de-cota-e-suporte-a-ollama.md), revisada em [ADR-0016](0016-cadeia-de-modelos-llm-enxuta-para-geracao-de-cv.md)), uma execução de `ff-jobs build` pode requisitar `gemini-helium` e concluir `extract_job_spec` em `gemini-4-hydrogen` e `synthesize_cv` em `gemini-3.8-flash` após respostas `HTTP 429`, `404` ou *timeout*. Antes desta evolução, o pipeline não registrava qual modelo efetivamente respondeu `200` em cada etapa: nem na saída Rich da CLI, nem em `verification_report.json`, nem em `data/jobs.db`.

Essa lacuna dificultava auditoria de custo/qualidade dos currículos gerados, diagnóstico de *degradação silenciosa* durante picos de cota e correlação entre falhas de *gates* e o modelo real utilizado. Além disso, a evolução precisava preservar compatibilidade total com bancos `jobs.db` legados, relatórios `verification_report.json` anteriores e rollback cirúrgico sem quebrar `SELECT`s ou o `CHECK` estrito de `jobs.status`.

## Decisão
O rastreamento do modelo efetivo foi implementado de ponta a ponta em cinco pontos acoplados por contrato:

1. **Metadados Imutáveis por Etapa (`src/ff_jobs/llm.py`):**
   - Criada a *dataclass* `LLMCallMetadata` (com `to_json_dict` e `from_json_dict`) preservando `stage`, `provider`, `requested_model` (imutável), `actual_model` (modelo que efetivamente respondeu `200`), `fallback_used` e `tried_models`.
   - Adicionada a função auxiliar `resolve_llm_call_metadata(llm_client, stage)` para consultar metadados de `extract_job_spec` e `synthesize_cv` sem quebrar *fakes* ou implementações de `LLMClient` que não expõem telemetria.
   - Em `StructuredHTTPLLMClient`, cada etapa grava seu próprio `LLMCallMetadata` preservando `requested_model` original mesmo quando a cadeia de *fallback* avança por múltiplos modelos.

2. **Propagação no Pipeline (`src/ff_jobs/pipeline.py`):**
   - `JobBuildOutcome` recebeu `llm_provider`, `extract_requested_model`, `extract_actual_model`, `synth_requested_model`, `synth_actual_model` e `format_model_usage()`, exibindo `<req>-><act>` sempre que houver *fallback*.
   - `_build_llm_usage_payload(extract_meta, synth_meta)` consolida o bloco `llm_usage` persistido no relatório mesmo em execuções que param no Hard-Blocker Gate (apenas `extract_job_spec`).

3. **Relatório Retrocompatível (`src/ff_jobs/verify.py`):**
   - `VerificationReport` ganhou o campo opcional `llm_usage: dict[str, Any] | None = None`, serializado em `to_json_dict()` apenas quando presente.
   - Criado `VerificationReport.from_json_dict(...)` capaz de desserializar tanto relatórios novos quanto legados (sem `llm_usage`).

4. **Persistência Ortogonal e Tolerante a Rollback (`src/ff_jobs/db.py`):**
   - Migração idempotente via `PRAGMA table_info('jobs')` adiciona cinco colunas ortogonais anuláveis sem alterar `jobs.status`: `llm_provider`, `extract_requested_model`, `extract_actual_model`, `synth_requested_model` e `synth_actual_model`.
   - As consultas usam `SELECT` explícito e leitura opcional por coluna (`_opt_row_str`), tolerando bancos legados pré-migração e preservando compatibilidade com rollback.
   - `mark_dismissed`, `mark_ready_to_apply` e `record_build_failure` aceitam e persistem os campos de telemetria LLM.

5. **Observabilidade na CLI (`src/ff_jobs/cli.py`):**
   - `ff-jobs build` exibe o par requisitado vs. efetivo na tabela Rich e no resumo textual de telemetria (destacando `(fallback)` por etapa quando `requested_model != actual_model`).

## Alternativas Consideradas
- **Persistir apenas um único campo `model_used` por vaga em `jobs.db`**: descartada porque `extract_job_spec` e `synthesize_cv` podem sofrer *fallbacks* independentes e responder por modelos distintos no mesmo build.
- **Armazenar `llm_usage` somente em `verification_report.json`**: descartada porque impediria consultas SQL rápidas em `data/jobs.db` para vagas descartadas no Hard-Blocker Gate (que não geram PDF nem `verification_report.json`).
- **Sobrescrever `requested_model` com o modelo de *fallback* bem-sucedido**: descartada porque apagaria o sinal de degradação e impediria auditar quando o modelo primário configurado deixou de responder.

## Consequências

### Positivas
- **Auditabilidade ponta a ponta**: cada decisão de triagem e cada PDF promovido rastreia exatamente qual provedor e modelo respondeu `200` em cada etapa, inclusive após *fallback* `429`.
- **Retrocompatibilidade garantida**: relatórios antigos sem `llm_usage` e snapshots legados de `jobs.db` migram sem perda de registros e com `PRAGMA integrity_check == ok`.
- **Telemetria imediata na operação**: o usuário identifica na saída de `ff-jobs build` quando a cota primária caiu para um modelo secundário.

### Negativas / Trade-offs
- **Cinco colunas adicionais na tabela `jobs`**: aumenta levemente o schema da tabela principal, embora permaneçam ortogonais, anuláveis e sem impacto em queries legadas.
- **Granularidade limitada à última tentativa bem-sucedida por etapa**: o histórico detalhado de cada ciclo falho continua nos logs `verification_cycle_<N>.json` e `build_failure.log.json`, não em uma tabela relacional dedicada.
