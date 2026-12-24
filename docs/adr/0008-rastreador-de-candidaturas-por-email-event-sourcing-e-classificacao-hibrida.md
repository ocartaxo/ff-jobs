# ADR-0008: Rastreador de Candidaturas por E-mail com Event Sourcing Local, Classificação Híbrida e Replay Comutativo

- **Status**: Aceito
- **Data**: 2026-12-24

## Contexto
Após a consolidação da máquina de estados SQLite WAL ([ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md)), do cliente REST do Rebase Jobs ([ADR-0003](0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md)), dos schemas Pydantic v2 estritos ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md)), da CLI injetável ([ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)) e da camada HTTP multi-provedor com suporte a Ollama ([ADR-0007](0007-sintese-estruturada-multi-provedor-llm-fallback-de-cota-e-suporte-a-ollama.md)), o ciclo de vida das candidaturas no `ff-jobs` terminava no estado `APPLIED`. Retornos subsequentes — confirmações de ATS, convites de testes técnicos, agendamentos `.ics`, propostas, cancelamentos e rejeições — chegavam na caixa de entrada do usuário sem consolidação automática nem métricas confiáveis de funil.

Acoplar o rastreamento por e-mail impôs seis restrições arquiteturais inegociáveis:

1. **Zero mutação na caixa de entrada do usuário**: a leitura IMAP jamais pode alterar flags (`\Seen`, `\Deleted`), mover, copiar ou excluir mensagens.
2. **Preservação de contratos existentes**: a restrição SQL `jobs.status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')`, o template `templates/ats_optmized.tex` e toda a suíte existente devem permanecer intactos, inclusive em bancos SQLite legados migrados sem perda de dados.
3. **Privacidade e sanitização de PII (*PII-safe*)**: e-mails de recrutamento carregam telefones, CPF/CNPJ/RG/SSN, códigos OTP e URLs autenticadas (`token`, `sig`, `code`, `auth`, JWTs) que não podem ser persistidos em claro nem enviados a APIs externas de LLM.
4. **Classificação *fail-closed* e custo controlado**: enviar toda a caixa de entrada (incluindo alertas do LinkedIn, newsletters e OTPs) para LLMs desperdiça *tokens* e introduz falsos positivos; classificações probabilísticas sem evidência verificável no texto sanitizado nunca podem corromper etapas da candidatura.
5. **Reprodutibilidade e invariância de ordem**: respostas curtas em threads podem chegar fora de ordem, duplicadas ou com `UIDVALIDITY` reiniciado; evoluções do classificador exigem reprocessamento determinístico sem reler a caixa IMAP.
6. **Zero SDKs novos**: todo o fluxo deve operar exclusivamente sobre a biblioteca padrão (`imaplib`, `email.parser.BytesParser` com `policy.default`, `html.parser`, `sqlite3`) e as dependências já presentes (`httpx`, `Pydantic v2`, `Typer`, `Rich`, `PyYAML`).

## Decisão
O rastreador de candidaturas conectado ao e-mail foi implementado em cinco camadas desacopladas, preservando a injeção de dependências em `create_app`:

1. **Event Store SQLite e Colunas Ortogonais (`src/ff_jobs/db.py`, `src/ff_jobs/config.py`, `src/ff_jobs/schemas.py`):**
   - Criados os contratos Pydantic v2 `StrictSchema` (`extra="forbid"`, `frozen=True`): `EmailCategory`, `ApplicationStage`, `CalendarInvite`, `RawEmailEnvelope`, `EmailClassification`, `CompanyFunnelMetrics` e `FunnelMetrics`.
   - Adicionado `EmailConfig` (`config/email.example.yaml`, com `config/email.yaml` no `.gitignore`) seguindo precedência estrita `defaults < YAML < FF_JOBS_EMAIL_* < CLI`; credenciais IMAP são lidas exclusivamente de `FF_JOBS_EMAIL_USER` e `FF_JOBS_EMAIL_PASSWORD` (`load_email_credentials`), sendo rejeitadas em YAML pelo `extra="forbid"`.
   - Migração idempotente via `PRAGMA table_info('jobs')` adiciona colunas ortogonais `stage` (`CHECK` em `ApplicationStage`) e `stage_updated_at` sem alterar o `CHECK` de `jobs.status`, além das tabelas `email_sync_state(folder PK, uidvalidity, last_uid, last_synced_at)`, `email_messages(message_id PK, ..., envelope_json, created_at)` (envelopes sanitizados imutáveis) e `email_classifications(id PK, message_id FK, classifier_version, ..., needs_review, synced_remote, UNIQUE(message_id, classifier_version))` com índices dedicados.

2. **Ingestão IMAP Estritamente *Read-Only*, Parser RFC 5322/`.ics` e Scrubber PII (`src/ff_jobs/email_client.py`):**
   - Definido o protocolo `EmailProvider` e implementado `IMAPEmailClient` sobre `imaplib.IMAP4_SSL` utilizando exclusivamente `select(folder, readonly=True)` (comando `EXAMINE` no fio), cursor incremental `(UIDVALIDITY, last_uid)` com filtro `uid > last_uid` e fallback `UID SEARCH SINCE <DD-Mon-YYYY>` independente de *locale*, além de `UID FETCH <uid> (BODY.PEEK[])` para não alterar `\Seen` e encerramento via `LOGOUT` (zero `STORE`, `EXPUNGE`, `MOVE`, `COPY`, `DELETE` ou `CLOSE`).
   - `parse_raw_email` emprega `BytesParser(policy=default)` extraindo `Message-ID`, `In-Reply-To`, `References`, `Return-Path`, domínio `d=` de `DKIM-Signature`, `Auto-Submitted`, `List-Unsubscribe` e partes/anexos `text/calendar` (`.ics` com desdobramento RFC 5545). O corpo prioriza `text/plain` (com fallback HTML descartando `<script>`/`<style>`), remove blocos de citações encadeadas e aplica `scrub_pii(...)` sobre corpo, assunto, `sender_name`, `List-Unsubscribe` e `SUMMARY` de `.ics`.
   - `resolve_thread_root_id` reconstrói o grafo de threads via `References`/`In-Reply-To` cruzado com `email_messages`, e `detect_bulk_noise` bloqueia alertas de *job boards*, digests e newsletters antes de qualquer chamada ao LLM.

3. **Classificador Híbrido (Tier 1 + Tier 2 *Grounded*), Reconciliador por Thread e Replay Comutativo (`src/ff_jobs/llm.py`, `src/ff_jobs/email_tracker.py`):**
   - `LLMClient`/`StructuredHTTPLLMClient` recebeu `classify_recruitment_email(envelope, thread_context, known_companies)` com `temperature=0.0` forçado nos 4 provedores (OpenAI, Gemini, Claude e Ollama), JSON Schema estrito (`LLMEmailClassificationOutput`), `prompt_sha256` e `scrub_pii` defensivo no payload HTTP.
   - **Tier 1 (`classify_deterministic`, 0 tokens)** classifica ruído em massa, OTPs/transacionais, convites `.ics` (`METHOD:REQUEST` $\to$ `INTERVIEW`; `CANCEL` $\to$ `OTHER_UPDATE`) e templates inequívocos de ATS/plataformas técnicas via `dkim_domain`/`Return-Path` + âncoras textuais exatas PT/EN.
   - **Tier 2 (`classify_envelope`)** atua somente na cauda ambígua e aplica verificação *fail-closed* (`verify_evidence_quote`): se `evidence_quote` não constar literalmente no texto sanitizado ou `confidence < min_confidence` (`0.75`), marca `needs_review = True` e bloqueia qualquer projeção em `jobs.stage`.
   - `resolve_application` herda `job_slug` pela thread (`thread_root_id`), cruza domínio de `apply_url`, empresas em `jobs.db` e vagas externas (`GET /api/v1/eu/externas`), gerando um `application_key` único por candidatura.
   - `replay_projections` recalcula reconciliações por thread e `jobs.stage` como um *join* comutativo/associativo/idempotente (`STAGE_PRECEDENCE`), promovendo `READY_TO_APPLY` $\to$ `APPLIED` diante de evidência válida e produzindo `state_sha256` invariante à ordem de ingestão e duplicatas.

4. **Métricas Deduplicadas, Sincronização Opt-In no Rebase e Golden Evaluation Harness (`src/ff_jobs/metrics.py`, `src/ff_jobs/rebase.py`, `tests/fixtures/eml_golden/`):**
   - `compute_funnel_metrics` agrega `FunnelMetrics` exclusivamente por `application_key` distinto (impedindo contagem duplicada de múltiplas rejeições na mesma thread), destacando **Contador de Rejeições**, taxas (`response_rate`, `interview_rate`, `offer_rate`, `rejection_rate`), `ghosted_count` (`> 30` dias sem retorno), medianas (`median_days_to_response`, `median_days_to_rejection`), quebra por empresa e exportação Markdown/JSON.
   - `RebaseClient` ganhou `get_external_jobs()` (`GET /api/v1/eu/externas`) e `update_job_stage(slug, etapa, nota, ...)` (`PUT /api/v1/eu/vagas/{slug}` bloqueando `versao_do_cv` e respeitando `60 req/min`), acionado **somente sob `--sync-rebase`** para eventos reconciliados com `needs_review == 0` (`ASSESSMENT`/`INTERVIEW` $\to$ `processo`, `OFFER` $\to$ `oferta`, `REJECTION` $\to$ `encerrada`), marcando `synced_remote = 1` de forma idempotente.
   - Criado harness com 18 fixtures `.eml` RFC 5322 anonimizados (`tests/fixtures/eml_golden/` + `tests/test_golden_eval.py`) exigindo `Recall(INTERVIEW|OFFER) >= 0.95`, `Precision(REJECTION) >= 0.95`, `FPR(hard_negatives) == 0.0` e zero vazamento de PII.

5. **Superfície CLI Injetável (`src/ff_jobs/cli.py`, `tests/test_email_cli.py`):**
   - `create_app(..., email_client_factory=...)` expõe `ff-jobs inbox-sync`, `ff-jobs inbox-replay`, `ff-jobs stats` e `ff-jobs events`, suportando uso privado integral com `--provider ollama` e execução agendada em `systemd --user`.

## Alternativas Consideradas
- **Adotar bibliotecas externas de IMAP/ICS (`imap-tools`, `icalendar`, `beautifulsoup4`)**: descartada para manter a política de zero dependências novas e garantir controle direto sobre o protocolo de fio (`EXAMINE` + `BODY.PEEK[]`) auditável em testes sem abstrações opacas.
- **Armazenar apenas o estado final em `jobs` sem separar `email_messages` e `email_classifications`**: descartada porque impediria reclassificar eventos após evolução de prompts/modelos (`inbox-replay --reclassify`), dificultaria auditoria de `evidence_quote` e tornaria a projeção vulnerável a ingestões fora de ordem.
- **Enviar todos os e-mails diretamente ao LLM sem Tier 1 nem filtro de ruído em massa**: descartada pelo risco de falsos positivos em alertas do LinkedIn e newsletters que mencionam entrevistas/ofertas, além de custo desnecessário de *tokens* e latência.
- **Sincronizar automaticamente etapas no Rebase Jobs em todo `inbox-sync`**: descartada porque escritas remotas devem ser explícitas (`--sync-rebase`) e restritas a eventos reconciliados com `needs_review == 0`, permitindo revisão prévia via `--dry-run` e `ff-jobs events`.

## Consequências

### Positivas
- **Segurança comprovável sobre a caixa de entrada e privacidade**: testes de captura de fio provam zero comandos IMAP mutantes e testes dedicados + golden harness provam zero vazamento de PII/tokens antes da persistência ou envio a LLMs.
- **Determinismo e auditabilidade ponta a ponta**: o Event Store permite reexecutar projeções (`inbox-replay`) com invariância matemática de ordem (`state_sha256` idêntico sob permutações e duplicatas) e rastreabilidade por `evidence_quote`, `classifier_version` e `prompt_sha256`.
- **Qualidade mensurável contra regressões**: o Golden Evaluation Harness em `.eml` trava métricas mínimas de precisão/recall e FPR zero em *hard negatives* no próprio `pytest`.
- **Operação 100% privada opcional**: combinar `IMAPEmailClient` read-only + `--provider ollama` executa todo o rastreamento localmente sem enviar nenhum texto de e-mail para nuvens terceiras.

### Negativas / Trade-offs
- **Cobertura finita de âncoras determinísticas no Tier 1**: templates atípicos de ATS ou comunicações informais de recrutadores caem no Tier 2 (LLM) — ou são marcados como `needs_review = 1` caso nenhum LLM esteja configurado — exigindo triagem ocasional via `ff-jobs events --needs-review`.
- **Heurística conservadora de reconciliação por empresa/domínio**: vagas externas não cadastradas em `jobs.db` ou `GET /api/v1/eu/externas` recebem `application_key` sintético (`unmatched:...` ou `thread:...`), sendo contabilizadas corretamente em `ff-jobs stats` mas ignoradas no `--sync-rebase` até que haja um `job_slug` correspondente.
