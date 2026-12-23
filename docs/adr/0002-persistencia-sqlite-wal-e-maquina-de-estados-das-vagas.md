# ADR-0002: Persistência SQLite em Modo WAL e Máquina de Estados Estrita das Vagas

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Após o *scaffolding* inicial e a especificação formal do template documentados no [ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md), o pipeline precisava persistir localmente o ciclo de vida das vagas coletadas e controlar filas de processamento e submissão manual (Etapa 2 / commit `3f12f24`). O desenho da camada de dados enfrentava quatro requisitos técnicos:

1. Proibição de estados ambíguos na coluna principal de ciclo de vida: falhas transitórias de geração de currículo e descartes pelo usuário ou por triagem não podiam poluir os estados canônicos de negócio (`NEW`, `READY_TO_APPLY`, `APPLIED`).
2. Proteção contra regressão de estado em coletas repetidas: reexecuções periódicas da busca de vagas não podiam sobrescrever artefatos gerados nem rebaixar vagas já em `READY_TO_APPLY` ou `APPLIED` de volta para `NEW`.
3. Controle de retentativas e auditoria de artefatos: vagas que falham na geração ou verificação do PDF devem ter limite estrito de tentativas e preservar o último erro e o `sha256` do currículo aprovado.
4. Detecção de candidaturas redundantes: anúncios distintos no catálogo podem apontar para a mesma `apply_url` externa, exigindo sinalização explícita antes da aplicação manual.

## Decisão
Foram implementados `src/ff_jobs/db.py` e `tests/test_db.py`, concentrando toda a persistência em SQLite nativo (`sqlite3`) através de `JobRepository`, estruturado em quatro frentes:

1. **Schema DDL com Restrições `CHECK` e Índices Dedicados (`SCHEMA_SQL`, `JobStatus`):**
   - Definido `JobStatus(StrEnum)` espelhando a restrição de banco `status TEXT NOT NULL DEFAULT 'NEW' CHECK (status IN ('NEW', 'READY_TO_APPLY', 'APPLIED'))`.
   - Criada a tabela `jobs` com chave primária `slug TEXT PRIMARY KEY CHECK (length(trim(slug)) > 0)`, colunas JSON `hiring_models` e `raw_payload`, metadados de artefato (`match_score`, `cv_tex_path`, `cv_pdf_path`, `cv_sha256`), colunas ortogonais de controle `attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0)`, `last_error TEXT` e `dismissed INTEGER NOT NULL DEFAULT 0 CHECK (dismissed IN (0, 1))`, além de *timestamps* UTC ISO-8601 (`created_at`, `cv_generated_at`, `applied_at`, `updated_at`).
   - Criados os índices idempotentes `idx_jobs_status_dismissed` sobre `(status, dismissed)` e `idx_jobs_apply_url` sobre `(apply_url)`.

2. **Contexto Transacional, Concorrência `WAL` e Suporte `:memory:` (`JobRepository`):**
   - Cada operação abre conexão dedicada via `transaction()` (`@contextmanager`), aplicando `PRAGMA journal_mode = WAL;`, `PRAGMA foreign_keys = ON;`, `PRAGMA busy_timeout = 5000;` e `timeout=10.0`, com `COMMIT` automático na saída normal, `ROLLBACK` em exceção e fechamento garantido em `finally`.
   - Para testes isolados com `db_path=":memory:"`, o repositório converte o alvo para URI `file:ff_jobs_<uuid4>?mode=memory&cache=shared` com `uri=True` e mantém uma conexão `_keepalive_conn` aberta até `close()`, permitindo múltiplas transações independentes sobre o mesmo banco em memória.
   - O relógio é injetado via parâmetro `clock: Callable[[], datetime] = _utc_now`, eliminando não-determinismo temporal nos testes.

3. **Transições de Estado *Fail-Fast* e Operações Idempotentes:**
   - Definida hierarquia de erros `FFJobsDBError` $\to$ `JobNotFoundError` e `InvalidStateTransitionError`.
   - `upsert_new_job(...) -> bool`: executa `INSERT OR IGNORE INTO jobs` com `status = 'NEW'`, retornando `cursor.rowcount == 1` e garantindo zero regressão ou mutação sobre `slug` pré-existente.
   - `sync_already_applied(...) -> JobRecord`: utiliza `INSERT INTO jobs ... ON CONFLICT(slug) DO UPDATE SET status = 'APPLIED'`, preservando `applied_at` original via `COALESCE(jobs.applied_at, excluded.applied_at)` e enriquecendo apenas colunas textuais vazias (`CASE WHEN jobs.<col> = '' THEN excluded.<col> ELSE jobs.<col> END`).
   - `list_pending_for_build(limit, max_attempts=3)`: seleciona exclusivamente `status = 'NEW' AND dismissed = 0 AND attempts < ?`, ordenando por `COALESCE(published_at, '') DESC, created_at ASC, slug ASC`.
   - `mark_ready_to_apply(...)`: exige estado atual `JobStatus.NEW` (lançando `InvalidStateTransitionError` caso contrário), grava `match_score`, caminhos `.tex`/`.pdf`, `cv_sha256` e `cv_generated_at`, e limpa `last_error = NULL`.
   - `record_build_failure(slug, error_msg)`: restrito a vagas `JobStatus.NEW`, incrementa `attempts = attempts + 1` e persiste `last_error` mantendo `status = 'NEW'`.
   - `mark_dismissed(slug, reason=None)`: marca `dismissed = 1` e preserva `last_error` via `COALESCE(?, last_error)` sem alterar `status`.
   - `mark_applied(slug, allow_from_new=False)`: transiciona `READY_TO_APPLY -> APPLIED`, rejeitando vagas já `APPLIED` e bloqueando `NEW -> APPLIED` a menos que `allow_from_new=True` seja explícito.

4. **Fila de Submissão e Detecção de `apply_url` Duplicada (`list_ready_queue`, `ReadyQueueItem`):**
   - `list_ready_queue()` retorna registros `ReadyQueueItem(JobRecord)` filtrados por `status = 'READY_TO_APPLY' AND dismissed = 0` em ordem `COALESCE(match_score, -1.0) DESC, created_at DESC, slug ASC`.
   - Em uma segunda consulta na mesma transação (apoiada por `idx_jobs_apply_url`), cruza as `apply_url` não vazias da fila contra todas as vagas `APPLIED` ou `READY_TO_APPLY` ativas (`dismissed = 0`), preenchendo `duplicate_apply_url` e `duplicate_slugs`.
   - A suíte `tests/test_db.py` valida a migração idempotente, o bloqueio SQL de `status` inválido via `CHECK`, todas as transições e erros tipados, a idempotência sem regressão e a detecção de URLs duplicadas.

## Alternativas Consideradas
- **Introduzir estados adicionais como `'FAILED'` e `'DISMISSED'` na coluna `jobs.status`**: descartada porque misturaria progresso de candidatura com falhas operacionais e descartes reversíveis, perdendo a informação de em qual fase (`NEW` ou `READY_TO_APPLY`) a vaga estava quando foi descartada.
- **Adotar SQLAlchemy + Alembic como ORM e motor de migração**: descartada por adicionar complexidade e dependências externas desnecessárias para uma única tabela local cujas invariantes críticas (`INSERT OR IGNORE`, `ON CONFLICT DO UPDATE`, `CHECK`) são expressas de forma mais direta e auditável em SQL puro.
- **Manter uma conexão `sqlite3.Connection` global compartilhada no módulo**: descartada por introduzir estado mutável global, riscos de transações abertas acidentalmente após exceções e acoplamento entre testes.

## Consequências

### Positivas
- **Integridade imposta em duas camadas**: tanto os métodos de `JobRepository` (`InvalidStateTransitionError`) quanto o motor SQLite (`CHECK` constraints) impedem estados inválidos ou contadores `attempts` negativos, mesmo sob acesso direto ao arquivo `data/jobs.db`.
- **Concorrência local resiliente**: `journal_mode = WAL` combinado a `busy_timeout = 5000` permite leituras simultâneas (`ff-jobs queue`) enquanto um lote `ff-jobs build` ou `fetch` grava transações curtas.

### Negativas / Trade-offs
- **Ausência de histórico relacional por tentativa no SQLite**: a tabela `jobs` retém apenas o contador agregado `attempts` e o texto `last_error` mais recente, delegando o detalhamento ciclo a ciclo aos arquivos de log no diretório `output/<slug>/`.
- **Comparação literal de `apply_url` na detecção de duplicidade**: `list_ready_queue()` compara strings exatas de `apply_url`; variações de parâmetros de rastreamento (*tracking query strings* como `utm_source`) na mesma vaga não são canonicamente unificadas no SQL.
