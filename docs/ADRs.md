# Architecture Decision Records (ADRs) — FF-Jobs

Documento consolidado reunindo todas as decisões arquiteturais registradas em [`docs/adr/`](adr/).

## Sumário

- [ADR-0001: Scaffolding do Pacote Python e Especificação Somente-Leitura do Template LuaLaTeX](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex) — *Aceito* (2026-12-23)
- [ADR-0002: Persistência SQLite em Modo WAL e Máquina de Estados Estrita das Vagas](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas) — *Aceito* (2026-12-23)
- [ADR-0003: Cliente REST do Rebase Jobs com Throttling Proativo, Erros Tipados e Sanitização de Payload](#adr-0003-cliente-rest-do-rebase-jobs-com-throttling-proativo-erros-tipados-e-sanitização-de-payload) — *Aceito* (2026-12-23)
- [ADR-0004: Grafo de Evidências com Prova Cruzada de Autoria e Schemas Pydantic v2 Estritos](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos) — *Aceito* (2026-12-23)
- [ADR-0005: Renderização LaTeX Determinística e Verificador Único Fail-Closed de Cinco Gates](#adr-0005-renderização-latex-determinística-e-verificador-único-fail-closed-de-cinco-gates) — *Aceito* (2026-12-23)
- [ADR-0006: Orquestração Fail-Closed do Pipeline de Build, Configuração YAML Tipada e CLI com Injeção de Dependências](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências) — *Aceito* (2026-12-23)
- [ADR-0007: Síntese Estruturada Multi-Provedor via HTTP (OpenAI, Gemini com Fallback e Ollama)](#adr-0007-síntese-estruturada-multi-provedor-via-http-openai-gemini-com-fallback-e-ollama) — *Aceito* (2026-12-23)
- [ADR-0008: Rastreador de Candidaturas por E-mail com Event Sourcing Local, Classificação Híbrida e Replay Comutativo](#adr-0008-rastreador-de-candidaturas-por-e-mail-com-event-sourcing-local-classificação-híbrida-e-replay-comutativo) — *Aceito* (2026-12-24)
- [ADR-0009: Rastreamento de Modelo LLM Efetivo em Fallback, Relatório e SQLite](#adr-0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatório-e-sqlite) — *Aceito* (2026-12-26)
- [ADR-0010: Normalização e Estimativa de Faixa Salarial Mensal com Isolamento do CV](#adr-0010-normalização-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv) — *Aceito* (2026-12-26)
- [ADR-0011: Destaque Tipográfico Ancorado de Keywords e Métricas com Orçamento Bold](#adr-0011-destaque-tipográfico-ancorado-de-keywords-e-métricas-com-orçamento-bold) — *Aceito* (2026-12-26)
- [ADR-0012: Auditoria Estruturada de Descartes e Diagnóstico do Cutoff em SQLite](#adr-0012-auditoria-estruturada-de-descartes-e-diagnóstico-do-cutoff-em-sqlite) — *Aceito* (2026-12-26)
- [ADR-0013: Relatório Analítico de Vagas Ignoradas, Near-Misses e Política Anti-Alucinação](#adr-0013-relatório-analítico-de-vagas-ignoradas-near-misses-e-política-anti-alucinação) — *Aceito* (2026-12-26)
- [ADR-0014: Reavaliação Local Determinística do Cutoff e Proteção de Decisão Humana](#adr-0014-reavaliação-local-determinística-do-cutoff-e-proteção-de-decisão-humana) — *Aceito* (2026-12-26)
- [ADR-0016: Cadeia de Modelos LLM Enxuta para Geração de Currículo e Extração de Vagas](#adr-0016-cadeia-de-modelos-llm-enxuta-para-geração-de-currículo-e-extração-de-vagas) — *Aceito* (2026-12-28)

---

# ADR-0001: Scaffolding do Pacote Python e Especificação Somente-Leitura do Template LuaLaTeX

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
O estado inicial do repositório (`81a839b` e `7028fd2`) continha apenas o template LaTeX `templates/ats_optmized.tex` e roteiros operacionais em `prompts/`, sem empacotamento Python, validação estática ou garantias programáticas sobre a estrutura do documento. A fundação do serviço CLI local `ff-jobs` (Etapa 1 / commit `ffaf82a`) precisou resolver quatro restrições técnicas imediatas:

1. Imutabilidade estrita de `templates/ats_optmized.tex`: o diretório `templates/` não pode sofrer edição, renomeação ou gravação de artefatos temporários de compilação LaTeX.
2. Restrição de *engine* tipográfica: o preâmbulo do template combina `\usepackage{fontspec}`, `\babelfont{rm}{Noto Sans}`, `\usepackage[portuguese, bidi=basic, provide=*]{babel}` e `\babelprovide[import, onchar=ids fonts]{portuguese}`/`{english}`, o que quebra tanto em `pdflatex` (incompatível com `fontspec`) quanto em `xelatex` (erro fatal `The bidi method 'basic' is available only in luatex`).
3. Particionamento exato entre preâmbulo e corpo: a futura renderização determinística exige extrair o preâmbulo byte a byte sem heurísticas destrutivas de expressão regular e catalogar formalmente as macros estruturais disponíveis no corpo.
4. Isolamento de configurações locais e segredos: parâmetros pessoais de filtragem, caminhos de repositórios e tokens de API não podem ser versionados no Git.

## Decisão
Foram criados e alterados `pyproject.toml`, `.gitignore`, `config/filters.example.yaml`, `config/sources.example.yaml`, `src/ff_jobs/__init__.py`, `src/ff_jobs/template_spec.py`, `src/ff_jobs/cli.py` e `tests/test_template_spec.py`, estruturados em quatro frentes:

1. **Empacotamento Python 3.12+ e *Tooling* (`pyproject.toml`, `src/ff_jobs/`):**
   - Adotado *layout* `src/ff_jobs` sob `setuptools.build_meta` (`setuptools>=77.0`), `requires-python = ">=3.12"` e *entrypoint* CLI `ff-jobs = "ff_jobs.cli:app"`.
   - Fixadas dependências mínimas de *runtime* (`httpx>=0.27.0`, `pydantic>=2.7.0`, `pyyaml>=6.0.1`, `jinja2>=3.1.4`, `typer>=0.12.3`, `rich>=13.7.1`, `pymupdf>=1.24.0`) e grupo `dev` (`pytest>=8.2.0`, `ruff>=0.5.0` com regras `["E", "F", "I", "UP", "B"]` e `line-length = 100`).

2. **Inspeção Somente-Leitura e Detecção de *Engine* (`src/ff_jobs/template_spec.py`):**
   - Definidas as constantes `DEFAULT_TEMPLATE_RELPATH = Path("templates/ats_optmized.tex")`, `LATEXMK_ENGINE_FLAG = "-lualatex"`, `LATEX_ENGINE_NAME = "lualatex"`, `PREAMBLE_DELIMITER = r"\begin{document}"` e `DOCUMENT_END_DELIMITER = r"\end{document}"`.
   - Implementada `extract_preamble_and_body(tex_source: str) -> tuple[str, str]` usando `str.partition(PREAMBLE_DELIMITER)`, preservando o invariante algébrico `preamble + body == tex_source` e falhando em modo *fail-fast* com `ValueError` caso `\begin{document}` ou `\end{document}` estejam ausentes.
   - Implementada `detect_latexmk_engine_flag(preamble: str) -> str`, que seleciona `"-lualatex"` na presença de `"bidi=basic"` ou `"onchar=ids"`, `"-xelatex"` quando há `\usepackage{fontspec}` ou `\babelfont` sem *callbacks* LuaTeX, e `"-pdf"` nos demais casos.
   - Implementada `inspect_template(template_path: Path) -> TemplateInspection` (`@dataclass(frozen=True, slots=True)`), que lê os bytes brutos via `read_bytes()`, calcula `sha256` (`hashlib.sha256`) e devolve metadados imutáveis sem escrita em disco.

3. **Catálogo Formal de Macros e Seções (`MacroSpec`, `CUSTOM_MACROS`, `CUSTOM_ENVIRONMENTS`):**
   - Especificadas em estruturas imutáveis `MacroSpec` todas as 7 macros do preâmbulo (`\cvsep` aridade `0`, `\cvlink` aridade `2`, `\cvheader` aridade `2`, `\cvsection` aridade `1`, `\cvjob` aridade `4`, `\cveducation` aridade `4`, `\cvproject` aridade `4`), o ambiente `cvitemize` (aridade `0`), as declarações tipográficas `BODY_TYPOGRAPHY_DECLARATIONS` (`\fontsize{8.75pt}{10.75pt}\selectfont`, `\color{PrimaryDark}`) e a sequência canônica `CANONICAL_BODY_SECTIONS` (`header`, `summary`, `skills`, `experience`, `education`, `projects`).

4. **Higiene de Segredos, Artefatos e Garantias de Teste (`.gitignore`, `config/`, `tests/test_template_spec.py`):**
   - Versionados apenas os modelos `config/filters.example.yaml` e `config/sources.example.yaml`, enquanto `.gitignore` bloqueia `.env*`, `config/filters.yaml`, `config/sources.yaml`, `config/business_metrics.yaml`, `data/`, `output/` e artefatos auxiliares LaTeX (`*.aux`, `*.fdb_latexmk`, `*.fls`, `*.log`, `*.out`, `*.synctex.gz`).
   - Os testes `test_inspect_template_reads_ats_optmized_readonly` e `test_extract_preamble_and_body_rejects_invalid_tex` verificam a detecção de `-lualatex`, a recomposição exata `preamble + body`, a presença das macros no preâmbulo e a rejeição de entradas malformadas sem mutação em `templates/`.

## Alternativas Consideradas
- **Converter `templates/ats_optmized.tex` diretamente em um arquivo de template Jinja2 editado *in-place***: descartada porque violaria a imutabilidade de `templates/`, impediria compilação direta do template puro como *baseline* de referência e acoplaria sintaxe Jinja2 ao preâmbulo TeX.
- **Padronizar compilação com `pdflatex` (`-pdf`) ou `xelatex` (`-xelatex`)**: descartada porque `pdflatex` não carrega fontes OpenType do sistema via `fontspec` (`Noto Sans`) e `xelatex` aborta na opção `bidi=basic` e nos ganchos `onchar=ids fonts` do pacote `babel` presentes no preâmbulo original.
- **Armazenar credenciais (`REBASE_API_TOKEN`, chaves de LLM) nos arquivos YAML de `config/`**: descartada pelo risco de vazamento acidental em commits ou *backups* de configuração, restringindo segredos exclusivamente a variáveis de ambiente.

## Consequências

### Positivas
- **Invariante de integridade verificável por hash**: `TemplateInspection.sha256` e `extract_preamble_and_body` estabelecem uma fronteira binária auditável para validar se qualquer `.tex` derivado preservou 100% do preâmbulo original.
- **Falha precoce em incompatibilidade de *engine* ou delimitadores**: templates corrompidos ou sem `\begin{document}`/`\end{document}` são rejeitados em memória com `ValueError` antes de invocar subprocessos LaTeX.

### Negativas / Trade-offs
- **Dependência obrigatória de *toolchain* LuaLaTeX no sistema operacional**: o ambiente de execução precisa dispor de `latexmk`, `texlive-luatex`, `texlive-lang-portuguese` e `fonts-noto-core`, aumentando a pegada de instalação frente a uma solução puramente Python.
- **Sincronia manual do catálogo `CUSTOM_MACROS`**: caso um novo template com macros distintas seja adotado no futuro, `template_spec.py` precisará ser atualizado em conjunto com o renderizador.

---

# ADR-0002: Persistência SQLite em Modo WAL e Máquina de Estados Estrita das Vagas

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Após o *scaffolding* inicial e a especificação formal do template documentados no [ADR-0001](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex), o pipeline precisava persistir localmente o ciclo de vida das vagas coletadas e controlar filas de processamento e submissão manual (Etapa 2 / commit `3f12f24`). O desenho da camada de dados enfrentava quatro requisitos técnicos:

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

---

# ADR-0003: Cliente REST do Rebase Jobs com Throttling Proativo, Erros Tipados e Sanitização de Payload

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com a base do pacote ([ADR-0001](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex)) e o repositório SQLite ([ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas)) estabelecidos, o serviço precisava integrar-se à API REST v1 do Rebase Jobs (`https://rebasedev.com.br`) para descoberta de vagas, deduplicação com a lista pessoal e sincronização de candidaturas (Etapa 3 / commit `45e9e30`). A integração impunha cinco restrições de contrato:

1. Limite estrito de cota de `60` requisições por minuto por token pessoal (`REBASE_API_TOKEN`), sinalizado pelos *headers* `X-RateLimit-Remaining`, `X-RateLimit-Reset` e `Retry-After` em respostas HTTP `429`.
2. Limite máximo de `10` *slugs* de *skills* por consulta em `GET /api/v1/agent/jobs` e exigência de que `skill`, `nivel` e `modelo` pertençam ao dicionário oficial retornado por `GET /api/v1/meta`.
3. Semântica distinta de erros de conta e parâmetros: HTTP `401` exige geração de token em `/jobs/perfil/agentes`, HTTP `403` indica pendência de aceite de comunicações em `/jobs/perfil/aceite`, e HTTP `422` (`invalid_params`) retorna parâmetros rejeitados em `meta.ignored_params`.
4. Proibição contratual de envio do campo `versao_do_cv` em `PUT /api/v1/eu/vagas/{slug}`, pois a API exige anexo prévio de PDF pela interface web para aceitar esse atributo.
5. Rejeição ou comportamento indesejado quando parâmetros opcionais vazios (`""`, `[]`, `None`) são serializados na *query string*.

## Decisão
Foram implementados `src/ff_jobs/rebase.py` e `tests/test_rebase.py` em torno do cliente síncrono `RebaseClient` baseado em `httpx.Client`, organizado em quatro frentes:

1. **Autenticação Estrita e Hierarquia de Exceções Tipadas (`RebaseError`):**
   - Na inicialização com `require_token=True`, `RebaseClient` lê `api_token` ou `os.environ["REBASE_API_TOKEN"]` e falha imediatamente (*fail-fast*) com `RebaseUnauthorizedError(status_code=401, error_code="missing_token")` caso o token esteja ausente ou em branco.
   - Respostas HTTP `>= 400` são convertidas por `_raise_for_error_response` em exceções específicas com orientações acionáveis:
     - `401` $\to$ `RebaseUnauthorizedError` (apontando para `https://rebasedev.com.br/jobs/perfil/agentes`);
     - `403` $\to$ `RebaseForbiddenError` (apontando para `https://rebasedev.com.br/jobs/perfil/aceite`);
     - `404` $\to$ `RebaseNotFoundError`;
     - `422` $\to$ `RebaseInvalidParamsError` (preservando `ignored_params: tuple[Any, ...]` extraído de `meta.ignored_params`);
     - `429` (após esgotar *retries*) $\to$ `RebaseRateLimitError` (preservando `retry_after`);
     - Demais códigos $\to$ `RebaseAPIError`.

2. **Controle Duplo de *Rate Limit* (*Throttling* Proativo e *Backoff* em `429`):**
   - Após cada resposta bem-sucedida ou de erro não-`429`, `_apply_proactive_ratelimit` inspeciona `X-RateLimit-Remaining`. Quando o saldo cai para `<= PROACTIVE_RATELIMIT_THRESHOLD` (`2`), `_parse_reset_seconds` interpreta `X-RateLimit-Reset` (aceitando *epoch* UNIX `> 1_000_000_000`, delta em segundos ou data ISO-8601) e aciona `sleep_fn` por `min(max(reset_seconds / max(remaining, 1), min_proactive_delay), max_backoff_seconds)` (padrões `0.5s` e `60.0s`).
   - Diante de HTTP `429`, `_request_json` executa até `max_retries_429 = 3` retentativas, priorizando o intervalo de `Retry-After` convertido por `_parse_retry_after_seconds` (segundos numéricos ou data HTTP RFC 2822 via `parsedate_to_datetime`) com *fallback* exponencial $2^{\text{attempt}}$ limitado a `max_backoff_seconds`.

3. **Cache de Catálogo e Pré-Validação Local *Fail-Fast* (`get_meta`, `fetch_agent_jobs`):**
   - `get_meta(force_refresh=False) -> CatalogMeta` consulta `GET /api/v1/meta` e cacheia em memória (`_cached_meta`) os conjuntos imutáveis `skill_slugs`, `nivel_slugs` e `modelo_slugs`, além de `por_pagina_padrao` e `por_pagina_max`.
   - `fetch_agent_jobs(filters, page=1) -> AgentJobsPage` normaliza entradas via `AgentJobFilters.from_mapping`, impõe `page >= 1`, bloqueia localmente listas com `len(skills) > MAX_SKILLS_PER_QUERY` (`10`), valida `skills_modo in ("ou", "e")` e `onde in ("titulo", "tudo")`, e confronta cada *slug* contra `self.get_meta()` antes de emitir a requisição a `GET /api/v1/agent/jobs`.
   - `_build_clean_query_params` injeta `esconder_ocultas="true"` e descarta todos os valores nulos, strings vazias e coleções vazias.

4. **Deduplicação Remota e Proteção Incondicional contra `versao_do_cv`:**
   - `get_tracked_jobs(etapa=None) -> list[TrackedJob]` consome `GET /api/v1/eu/vagas` e expõe `TrackedJob.is_already_applied`, verdadeiro quando `etapa in APPLIED_REMOTE_STAGES` (`frozenset({"aplicada", "processo", "oferta"})`).
   - `mark_job_applied(slug, nota, proximo_passo, prazo)` envia `PUT /api/v1/eu/vagas/{encoded_slug}` (com `urllib.parse.quote(clean_slug, safe="")`, `etapa="aplicada"` e `vez="empresa"`), e `hide_job(slug)` envia `PUT /api/v1/eu/ocultas/{encoded_slug}`.
   - Em nível de transporte (`_request_json`), todo `json_body` passa pelo filtro `{k: v for k, v in json_body.items() if k != "versao_do_cv"}` antes da serialização UTF-8, garantindo estruturalmente que `versao_do_cv` jamais trafegue no fio.
   - `tests/test_rebase.py` exercita todos os contratos com `httpx.MockTransport` e injeção de `sleep_fn`/`clock_fn` determinísticos.

## Alternativas Consideradas
- **Consumir o Rebase Jobs via protocolo MCP (`https://rebasedev.com.br/mcp`) em vez da API REST v1**: descartada para o binário CLI autônomo porque introduziria dependência de cliente/sessão MCP para execuções não-interativas via `systemd --user`, enquanto a API REST v1 oferece paginação direta, cabeçalhos explícitos de *rate limit* e transporte HTTP simples.
- **Delegar toda validação de filtros ao servidor e reagir apenas a HTTP `422`**: descartada porque gastaria cota da janela de `60` req/min com requisições sabidamente inválidas (ex.: `> 10` *skills* ou *slug* com erro de digitação) e porque a API pode apenas ignorar parâmetros silenciosamente em `meta.ignored_params` em vez de abortar.
- **Utilizar `httpx.AsyncClient` com concorrência assíncrona de páginas**: descartada porque sob limite estrito de `60` req/min e lotes típicos de `1` a `2` páginas por execução local, paralelismo HTTP aumentaria a probabilidade de rajadas `429` sem ganho relevante de latência fim a fim.

## Consequências

### Positivas
- **Economia de cota e resiliência operacional**: a combinação de cache de `GET /api/v1/meta`, validação local pré-voo e desaceleração proativa em `X-RateLimit-Remaining <= 2` evita falhas evitáveis em execuções agendadas.
- **Testabilidade determinística sem rede**: a injeção de `transport`, `sleep_fn` e `clock_fn` em `RebaseClient` permite testar janelas de `Retry-After` e expiração de cota em milissegundos sem `time.sleep` real.

### Negativas / Trade-offs
- **Custo adicional de `1` requisição inicial para `GET /api/v1/meta`**: toda nova instância de `RebaseClient` que utilize filtros de `skill`, `nivel` ou `modelo` realiza uma chamada prévia ao endpoint de metadados (mitigada pelo cache `_cached_meta` ao longo da paginação).
- **Cache `_cached_meta` restrito ao ciclo de vida do processo**: o dicionário do catálogo não é persistido em disco entre invocações distintas do comando `ff-jobs fetch`.

---

# ADR-0004: Grafo de Evidências com Prova Cruzada de Autoria e Schemas Pydantic v2 Estritos

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com a especificação dos *slots* do template definida no [ADR-0001](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex), a persistência de vagas no [ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas) e a ingestão via API no [ADR-0003](#adr-0003-cliente-rest-do-rebase-jobs-com-throttling-proativo-erros-tipados-e-sanitização-de-payload), o pipeline precisava impedir alucinações tecnológicas na geração de currículos e aplicar um corte objetivo de aderência antes da síntese textual (Etapa 4 / commit `ce136f2` e normalizações de autor/caminho em `19027fa`). Quatro problemas técnicos motivaram esta etapa:

1. Falsos positivos em repositórios compartilhados ou com dependências mortas: declarar uma biblioteca em `pyproject.toml`/`package.json` ou mencioná-la em `README.md` não comprova que o candidato escreveu código utilizando-a.
2. Variações de identidade Git e caminhos locais: o autor pode commitar com `Nome <email>`, com ou sem acentuação, e configurar caminhos de repositórios usando `~` ou variáveis de ambiente (`$HOME`).
3. Necessidade de triagem aritmética reproduzível (*Hard-Blocker Gate*): a cobertura de requisitos obrigatórios (`must_haves`) e o *score* ponderado da vaga não podem depender de avaliação subjetiva de LLM.
4. Contratos rígidos de saída para o template de página única: descrições longas de projetos, excesso de experiências ou ausência de vínculo explícito (`evidence_ref`) com fatos verificados precisam ser barrados na desserialização.

## Decisão
Foram implementados `src/ff_jobs/schemas.py`, `src/ff_jobs/evidence.py` e `tests/test_evidence_and_schemas.py`, divididos em quatro frentes:

1. **Modelagem Estrita e Imutável em Pydantic v2 (`src/ff_jobs/schemas.py`):**
   - Criada a classe base `StrictSchema(BaseModel)` com `ConfigDict(extra="forbid", frozen=True, validate_default=True)` e o tipo `NonBlankStr` (rejeitando strings vazias ou apenas espaços).
   - `EvidenceItem` discrimina `source_type: Literal["code_authored", "declared_metric"]` e exige `verified_import: StrictBool`; o validador `_validate_code_authored_invariants` impõe que itens `code_authored` possuam `repo` preenchido e `verified_import=True`.
   - `EvidenceGraph` garante unicidade de `id` em `_ensure_unique_ids` e expõe `get_by_id`, `has_id`, `find_by_term` e `has_term` com normalização lexical determinística via `normalize_term` e `_LEXICAL_SYNONYMS` (restrita a variantes da mesma tecnologia, como `postgresql -> postgres`, `golang -> go`, `k8s -> kubernetes`, `fitz -> pymupdf` e `bs4 -> beautifulsoup4`, sem inferência semântica entre *frameworks* distintos).
   - `CVData` espelha os *slots* de `templates/ats_optmized.tex`, limitando `experiences` a `MAX_EXPERIENCES = 3` (`1..6` `CVBullet` por experiência), `projects` a `MAX_PROJECTS = 3`, `skills` a `1..6` categorias `CVSkillCategory` e `education` a `1..3` entradas `CVEducation`. Todo `CVSkillItem`, `CVBullet` e `CVProject` exige `evidence_ref: NonBlankStr` (agregados por `CVData.all_evidence_refs()`), e `CVProject.summary` impõe linha única (`\n`/`\r` proibidos) com `len(value) <= MAX_PROJECT_SUMMARY_CHARS` (`150`).

2. **Cálculo Determinístico de Cobertura e Corte (`JobSpec`, `CutoffDecision`):**
   - `JobSpec` normaliza `detected_language: Literal["pt", "en"]`, deduplica requisitos por `normalize_term` e calcula deterministicamente `must_have_coverage(graph)` em $[0.0, 1.0]$ e `weighted_match_score(graph)` atribuindo peso `2` a `must_haves` e peso `1` a `nice_to_haves`.
   - `evaluate_cutoff(graph, min_must_have_score=0.60, hard_exclusions=(), job_text="") -> CutoffDecision` executa em $O((M + K) \cdot N)$ (para $M$ `must_haves`, $K$ `nice_to_haves` e $N$ itens em `EvidenceGraph.items`) e reprova a vaga (`approved=False`) caso `hard_blockers` não seja vazio, alguma string de `hard_exclusions` ocorra em `job_text` ou `must_have_coverage < min_must_have_score`.

3. **Prova Cruzada de Autoria $\cap$ Manifesto $\cap$ Import Real (`src/ff_jobs/evidence.py`):**
   - `_extract_authored_files(repo_path, git_author)` invoca `git -C <repo> log --fixed-strings --author=... --numstat --no-merges --pretty=format:COMMIT:%H`. A função `_build_git_author_args` decompõe padrões `Nome <email>` em nome completo, e-mail e variante ASCII sem acentos (`_strip_accents`). Apenas arquivos existentes no *working tree* com linhas adicionadas `added > 0` entram no mapa autoral (resolvendo renomeações via `_normalize_git_rename_path` e descartando prosa em `_PROSE_EXTENSIONS = {".md", ".markdown", ".rst", ".adoc"}`).
   - Para cada arquivo autoral, `_index_single_repo` registra a linguagem pela extensão (`_EXTENSION_TO_LANGUAGE`), inspeciona diretamente `Dockerfile` (`FROM` $\to$ `_DOCKER_BASE_IMAGE_TECH`) e arquivos Terraform `*.tf` (`provider`/`resource` $\to$ `_TF_PROVIDER_TO_TECH`), e extrai imports com número de linha: `ast.parse` para Python (`_extract_python_imports`), além de extratores dedicados para JS/TS (`_extract_js_ts_imports`), Go (`_extract_go_imports`), JVM (`_extract_jvm_imports`), Rust (`_extract_rust_imports`) e `#include` C/C++ (`_extract_c_cpp_includes`).
   - `_collect_repo_manifests` parseia estruturalmente `pyproject.toml` (`tomllib`: PEP 621, `dependency-groups` e Poetry), `requirements*.txt`, `package.json`, `go.mod`, `Cargo.toml`, `pom.xml` (`xml.etree.ElementTree`), `build.gradle*` e `CMakeLists.txt`. Uma dependência de manifesto só vira `EvidenceItem` (`code:<repo>:<term>`) se `_match_manifest_dep_to_import` confirmar sua importação nos arquivos autorais (usando `_PYPI_TO_IMPORT_MODULES` para pacotes cujo nome de módulo difere da distribuição PyPI, ex.: `pymupdf -> fitz`).

4. **Mesclagem de Métricas Declaradas e Cache Invalidador por SHA (`build_evidence_graph_with_status`):**
   - Caminhos passam por `_expand_user_path` (`os.path.expandvars` + `Path.expanduser`).
   - `_load_declared_metrics` carrega fatos não-versionáveis em código (YAML ou JSON) como `source_type="declared_metric"` e `verified_import=False`, abortando com `ValueError` se houver colisão de `id` com evidências `code_authored`.
   - O arquivo `data/evidence_graph.json` é reutilizado (`cache_hit=True`) somente quando `force=False` e a tripla `(repos_head_sha, metrics_sha256, git_author)` do disco coincide exatamente com os `git rev-parse HEAD` atuais e o `sha256` do arquivo de métricas; caches corrompidos ou incompatíveis com o schema disparam reconstrução limpa.
   - `tests/test_evidence_and_schemas.py` valida prova de autoria em repositórios Git temporários, descarte de dependências não importadas ou presentes apenas em `README.md`, suporte multi-ecossistema (Python/JS/Go), expansão de `~`, cache por SHA e rejeição Pydantic de campos extras ou resumos `> 150` caracteres.

## Alternativas Consideradas
- **Extrair competências varrendo `README.md` ou todos os manifestos do repositório sem cruzar com `git log` e imports**: descartada porque atribuiria ao candidato tecnologias escritas exclusivamente por terceiros em repositórios colaborativos ou bibliotecas adicionadas ao manifesto e nunca utilizadas no código.
- **Delegar ao LLM o cálculo do `match_score` e a decisão de aprovação da vaga**: descartada por produzir notas não-determinísticas entre execuções e gastar *tokens* de síntese em vagas que poderiam ser descartadas aritmeticamente por falta de cobertura de `must_haves`.
- **Usar *embeddings* vetoriais para casar termos da vaga com o grafo de evidências**: descartada porque proximidade cosseno aprovaria tecnologias distintas do mesmo domínio (ex.: casar `MySQL` ou `MongoDB` quando o candidato só possui evidência de `PostgreSQL`), violando a política anti-alucinação.

## Consequências

### Positivas
- **Rastreabilidade criptográfica e por linha de código**: todo item `code_authored` carrega um `pointer` auditável no formato `commit:<sha>|import:<arquivo>:<linha>|manifest:<caminho>`.
- **Reindexação incremental de custo quase zero**: quando nenhum repositório avançou o `HEAD` e `business_metrics.yaml` não mudou, `build_evidence_graph_with_status` evita varrer árvores de arquivos e históricos Git.

### Negativas / Trade-offs
- **Falsos negativos para ferramentas invocadas apenas via CLI, *plugins* implícitos ou reflexão**: pacotes que não aparecem em instruções `import` explícitas (ex.: `uvicorn` chamado apenas em linha de comando ou *drivers* carregados dinamicamente por string de conexão sem `import` direto) são descartados da evidência `code_authored` a menos que mapeados ou declarados.
- **Busca linear em `EvidenceGraph`**: `get_by_id` e `find_by_term` percorrem `items` em $O(N)$, escolha adequada para grafos individuais de centenas de itens, mas que exigiria índice *hash* interno caso escalasse para dezenas de milhares de evidências.

---

# ADR-0005: Renderização LaTeX Determinística e Verificador Único Fail-Closed de Cinco Gates

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Definidos a especificação somente-leitura do template LuaLaTeX ([ADR-0001](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex)) e o contrato estrito `CVData` ancorado no `EvidenceGraph` ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos)), restava transformar `CVData` em `.tex` e `.pdf` sem permitir que o LLM manipulasse código LaTeX e sem aceitar documentos com falhas tipográficas, estouro de página, invasão de margens ou alucinações residuais (Etapa 5 / commit `1ea1b0b`). Cinco problemas técnicos precisavam ser resolvidos:

1. Injeção e quebra de compilação TeX: textos reais de vagas e projetos contêm caracteres especiais (`%`, `&`, `$`, `#`, `_`, `{`, `}`, `~`, `^`, `\`) e URLs com `%`/`#` que corrompem macros como `\cvheader` e `\cvproject` se escapados fora de ordem.
2. Conflito entre delimitadores padrão do Jinja2 (`{{ }}`, `{% %}`) e agrupamentos/comentários nativos do LaTeX.
3. Regressão de pacote no TeX Live 2023 ao compilar o template original: a combinação `\usepackage[portuguese, bidi=basic, provide=*]{babel}` com `\babelprovide[import, onchar=ids fonts]{portuguese}` redefine `\portuguesedate` com erro fatal, mas a regra de imutabilidade proíbe editar `templates/ats_optmized.tex`.
4. Insuficiência de validar apenas `exit code == 0` do compilador LaTeX: um PDF pode compilar sem erro fatal e ainda assim estourar para `2` páginas, conter `Overfull \hbox`, colidir *bounding boxes*, quebrar extração linear de sistemas ATS ou citar tecnologias ausentes do grafo no texto livre do resumo e dos *bullets*.
5. Proibição de promover PDFs não auditados para o diretório final de saída.

## Decisão
Foram implementados `src/ff_jobs/render.py`, `src/ff_jobs/verify.py` e `tests/test_render_verify.py`, divididos em quatro frentes:

1. **Renderização Determinística com Jinja2 LaTeX-Safe e Escape em Passagem Única (`src/ff_jobs/render.py`):**
   - `escape_latex(text)` aplica substituição simultânea em passagem única via `_LATEX_SPECIAL_RE` (`r"[\\&%$#_{}~^]"`) e `_LATEX_SPECIAL_MAP`, impedindo duplo escape das barras e chaves inseridas por `\textbackslash{}`, `\textasciitilde{}` e `\textasciicircum{}`.
   - `sanitize_latex_url(url)` rejeita caracteres estruturais (`{`, `}`, `\`, espaços e quebras de linha), valida o esquema via `urlparse` contra `_ALLOWED_URL_SCHEMES = frozenset({"https", "http", "mailto"})` (exigindo `netloc` em HTTP(S) e `path` em `mailto`) e escapa `%` e `#` para passagem segura em argumentos de macro (`\cvlink`, `\cvproject`).
   - `render_highlighted_text(text, highlights)` ordena termos destacados por comprimento decrescente (`(-len(item), item)`), aplica `escape_latex` tanto aos trechos literais quanto ao interior de `\textbf{...}` e evita sobreposição de *substrings*.
   - `_create_latex_jinja_env()` instancia `jinja2.Environment` com delimitadores `\BLOCK{...}`, `\VAR{...}` e `\#{...}`, `autoescape=False` e `undefined=jinja2.StrictUndefined`.
   - `render_cv_tex` extrai o preâmbulo de `templates/ats_optmized.tex` byte a byte via `extract_preamble_and_body`, localiza títulos canônicos (`_SECTION_TITLES` em `"pt"` ou `"en"`) e concatena `f"{preamble}{rendered_body}"`. `write_cv_tex` bloqueia com `ValueError` qualquer tentativa de escrita dentro de `templates/`.

2. **Calibração de Baseline Cacheada e *Hook* TeX Live 2023 sem Mutação do Template (`ensure_baseline`):**
   - `_compile_tex_in_dir` executa `latexmk -lualatex -interaction=nonstopmode -halt-on-error` dentro do diretório temporário de trabalho, injetando `-usepretex` e `-pretex=<_BABEL_TL2023_PRETEX>` (`\AddToHook{package/babel/after}{...}` que relaxa `\portuguesedate` em tempo de compilação) sem alterar um único byte de `templates/ats_optmized.tex` nem dos `.tex` gerados.
   - `ensure_baseline` compila uma cópia do template em `tempfile.TemporaryDirectory`, extrai a assinatura de fontes via `_parse_pdffonts` (removendo o prefixo aleatório de *subset* `^[A-Z]{6}\+`) e mede margens e `content_bbox` via `pymupdf` (`_extract_page_geometry`), cacheando `BaselineSpec` em `data/baseline.json` indexado por `template_sha256`.

3. **Verificador Único *Fail-Closed* de 5 Gates (`verify_cv`):**
   - **Gate 1 (`_run_gate_1_grounding` — Grounding & Comprimento):** verifica `len(proj.summary) <= 150` em linha única, resolução de todos os `cv_data.all_evidence_refs()` em `EvidenceGraph`, correspondência exata das *skills* da seção Habilidades extraídas diretamente do corpo `.tex` (`_extract_skills_tokens_from_tex_body`) e varredura léxica com `_SCAN_TECH_PATTERNS` sobre o corpo `.tex` e sobre o texto extraído do PDF para barrar qualquer tecnologia citada fora do grafo.
   - **Gate 2 (`_run_gate_2_determinism_and_template` — Determinismo & Template):** valida `sha256` atual de `templates/ats_optmized.tex` contra `baseline.template_sha256`, exige `difflib.unified_diff` vazio entre o preâmbulo do template e o de `cv_<slug>.tex`, e reexecuta `render_cv_tex(cv_data)` em memória exigindo igualdade byte a byte com o arquivo em disco.
   - **Gate 3 (`_run_gate_3_compilation_and_typography` — Compilação & Tipografia):** compila `cv_<slug>.tex` em diretório temporário isolado, exige `returncode == 0`, zero avisos `Overfull \[hv]box` no `.log` e contagem exata de `1` página atestada simultaneamente por `pdfinfo` (`_parse_pdfinfo_pages`) e `pymupdf`.
   - **Gate 4 (`_run_gate_4_geometry_and_links` — Geometria & Links):** confirma dimensões da página contra o *baseline* ($\pm 1.0\text{pt}$), margens acima de `baseline.min_margins_pt[side] - MARGIN_TOLERANCE_PT` (`4.5pt`), ausência de colisão par-a-par entre *bounding boxes* de palavras (`inter.width > 1.5` e `inter.height > 2.0`, custo $O(W^2)$ para as $W$ palavras de uma única página A4) e validade de esquema/retângulo em todos os hyperlinks `page.get_links()`.
   - **Gate 5 (`_run_gate_5_visual_and_ats` — Visual & ATS):** exige `emb=True`, `uni=True` e conformidade de todas as fontes em `pdffonts` com o *baseline* (`NotoSans-Regular`, `NotoSans-Bold` e demais faces), ausência de caracteres corrompidos (`\ufffd`, `\x00`) e presença do nome do candidato seguida das seções canônicas em ordem estritamente monotônica tanto em `pdftotext -raw` quanto em `pdftotext -layout`.

4. **Promoção Atômica do PDF e Relatório de Auditoria (`VerificationReport`):**
   - O PDF compilado no diretório temporário só é copiado via `shutil.copyfile` para `output_pdf_path` quando `all_passed` é verdadeiro (`5/5 PASS`); em caso de reprovação em qualquer gate, nenhum PDF inválido é promovido e `sha256["cv_pdf"]` permanece `None`.
   - `verification_report.json` registra o resultado individual dos 5 gates e os hashes `sha256` de `template_tex`, `baseline_json`, `evidence_graph`, `cv_data`, `cv_tex` e `cv_pdf`.
   - `tests/test_render_verify.py` cobre o fluxo completo `5/5 PASS` com LuaLaTeX real e os casos negativos de resumo `> 150` caracteres, preâmbulo adulterado, `evidence_ref` inexistente, termo técnico não ancorado no resumo e tentativa de gravação em `templates/`.

## Alternativas Consideradas
- **Permitir que o LLM gere ou ajuste diretamente o código LaTeX (`.tex`)**: descartada porque LLMs frequentemente introduzem erros de escape TeX, alteram espaçamentos (`\vspace`, margens de `geometry`) para forçar encaixe em 1 página e violam a imutabilidade visual do template.
- **Editar `templates/ats_optmized.tex` para corrigir o conflito `\portuguesedate` do `babel` no TeX Live 2023**: descartada por violar a regra arquitetural de somente-leitura sobre `templates/`; a injeção via `latexmk -usepretex -pretex=...` resolve o conflito exclusivamente no motor de compilação.
- **Confiar apenas na validação Pydantic de `CVData` sem inspecionar o PDF binário e o texto extraído**: descartada porque um termo técnico não ancorado poderia escapar dentro da prosa livre de `summary` ou `bullet.text`, e apenas o PDF compilado revela *overflow* de página, `Overfull \hbox`, problemas de *subsetting* Unicode de fontes ou quebra de leitura linear em parsers ATS.

## Consequências

### Positivas
- **Reprodutibilidade textual byte-exata e integridade visual**: para um mesmo `CVData` e `templates/ats_optmized.tex`, `render_cv_tex` produz sempre a mesma sequência UTF-8, auditada independentemente pelo Gate 2.
- **Bloqueio efetivo de alucinações em texto livre**: a varredura dupla de `_SCAN_TECH_PATTERNS` no `.tex` e no PDF (Gate 1) impede que tecnologias populares da vaga vazem no texto descritivo mesmo quando omitidas da lista estruturada de *skills*.

### Negativas / Trade-offs
- **Cobertura finita do dicionário léxico `_SCAN_TECH_PATTERNS` em texto corrido**: enquanto 100% dos itens da seção Habilidades são confrontados diretamente contra `EvidenceGraph`, a detecção de termos técnicos embutidos no meio de frases livres de `summary` e `bullets` depende dos padrões cadastrados em `_SCAN_TECH_PATTERNS`.
- **Dependência de binários externos do Poppler (`pdfinfo`, `pdffonts`, `pdftotext`)**: além do `pymupdf`, os Gates 3 e 5 exigem `poppler-utils` instalado no host para validação cruzada independente de páginas, tabelas de fontes e extração ATS.

---

# ADR-0006: Orquestração Fail-Closed do Pipeline de Build, Configuração YAML Tipada e CLI com Injeção de Dependências

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com os subsistemas de especificação do template ([ADR-0001](#adr-0001-scaffolding-do-pacote-python-e-especificação-somente-leitura-do-template-lualatex)), banco SQLite ([ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas)), cliente REST do Rebase Jobs ([ADR-0003](#adr-0003-cliente-rest-do-rebase-jobs-com-throttling-proativo-erros-tipados-e-sanitização-de-payload)), grafo de evidências e schemas ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos)) e renderização/verificação LaTeX ([ADR-0005](#adr-0005-renderização-latex-determinística-e-verificador-único-fail-closed-de-cinco-gates)) concluídos isoladamente, faltava acoplá-los em um fluxo fim a fim operável via terminal e agendável por `systemd --user` (Etapa 6 / commit `19027fa`). Quatro desafios arquiteturais motivaram esta etapa:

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

---

# ADR-0007: Síntese Estruturada Multi-Provedor via HTTP (OpenAI, Gemini com Fallback e Ollama)

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
A orquestração introduzida no [ADR-0006](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências) definiu o protocolo `LLMClient` para alimentar os schemas Pydantic v2 estritos do [ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos) e o verificador *fail-closed* do [ADR-0005](#adr-0005-renderização-latex-determinística-e-verificador-único-fail-closed-de-cinco-gates). Na operação real com múltiplos provedores de inferência (commit `0371e05` e evolução subsequente em `src/ff_jobs/llm.py` e `src/ff_jobs/cli.py`), surgiram cinco restrições técnicas concretas:

1. Incompatibilidade entre dialetos de *Structured Outputs* por provedor: endpoints compatíveis com OpenAI exigem `response_format.json_schema` com `additionalProperties: false`, `required` exaustivo e ausência de `default`; já a API REST do Gemini (`responseJsonSchema`) e a API nativa do Ollama (`format`) rejeitam ou lidam mal com referências `$ref`/`$defs` não resolvidas e metadados `title`/`default`.
2. Esgotamento assimétrico de cota por modelo na API Gemini: chaves gratuitas ou com *tier* restrito frequentemente recebem HTTP `429` com `limit: 0`, `PerDay` ou HTTP `404` em um modelo específico, enquanto modelos irmãos da mesma conta permanecem disponíveis.
3. Emissão de blocos intermediários de raciocínio (*thinking*): modelos Gemini retornam partes marcadas com `"thought": true` em `candidates[0].content.parts`, e modelos locais no Ollama (ex.: famílias Qwen/DeepSeek) podem prefixar `<think>...</think>` antes do objeto JSON, quebrando `model_validate_json` se não higienizados.
4. Particularidades operacionais de instâncias Ollama locais e em *cloud* privada: a variável `OLLAMA_HOST` frequentemente contém endereço de *bind* `0.0.0.0:11434` (inválido como destino de cliente HTTP), servidores privados atrás de *proxy* exigem `Authorization: Bearer <token>`, e a inferência local requer *timeout* superior aos `60s` de APIs em nuvem e descoberta prévia dos modelos instalados.
5. Consumo excessivo de *input tokens* caso o payload bruto completo do Rebase Jobs e os ponteiros longos `commit:<sha>|import:...` do `EvidenceGraph` sejam enviados integralmente em cada ciclo.

## Decisão
Foram expandidos `src/ff_jobs/llm.py`, `src/ff_jobs/cli.py`, `src/ff_jobs/pipeline.py` e `tests/test_cli.py`, implementando `StructuredHTTPLLMClient` diretamente sobre `httpx.Client` (sem SDKs proprietários) para `ProviderName = Literal["openai", "gemini", "ollama"]`, organizado em cinco frentes:

1. **Compiladores Dedicados de JSON Schema a partir do Pydantic v2 (`to_strict_json_schema`, `to_gemini_json_schema`):**
   - `to_strict_json_schema(model_cls)` percorre recursivamente `model_cls.model_json_schema()`, forçando `additionalProperties = False`, `required = list(props.keys())` e removendo chaves `default` para `POST /chat/completions` (`provider="openai"`, modelo padrão `DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"`, cadeia `gpt-6.2-sol` $\to$ `gpt-6.1-terra` $\to$ `gpt-6-luna`) e para `POST /v1/messages` da Anthropic (`provider="claude"`, modelo padrão `DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-6"`, cadeia `claude-sonnet-5-6` $\to$ `claude-haiku-5-5`, revisado pelo [ADR-0016](#adr-0016-cadeia-de-modelos-llm-enxuta-para-geração-de-currículo-e-extração-de-vagas)).
   - `to_gemini_json_schema(model_cls)` extrai `$defs`, resolve todas as referências `#/$defs/<Nome>` *inline* por cópia profunda e elimina `title`, `default` e `$defs`, alimentando tanto `generationConfig.responseJsonSchema` no Gemini (`POST /models/{model}:generateContent`) quanto o campo `format` na rota nativa do Ollama (`POST /api/chat` com `stream: False`).

2. **Compactação Determinística de Contexto de Entrada (`_compact_job_payload`, `_compact_evidence_items`):**
   - `_compact_job_payload` filtra o anúncio para manter apenas `_RELEVANT_JOB_KEYS` (`slug`, `title`, `company`, `seniority`, `location`, `work_mode`, `hiring_models`, `salary`, `published_at`, `skills_principais`, `skills_diferenciais`, `skills`) mais `description`/`description_md`.
   - `_compact_evidence_items` projeta cada `EvidenceItem` apenas em `(id, term, source_type, repo)`, omitindo as strings longas de `pointer` irrelevantes para a escolha de `evidence_ref` pelo LLM.

3. **Cadeia de *Fallback* Gemini e Classificação de HTTP `429` (`DEFAULT_GEMINI_FALLBACK_MODELS`, `_post_with_retry_429`):**
   - Definido `DEFAULT_GEMINI_MODEL = "gemini-helium"` com normalização de prefixo `models/` e apelidos curtos em `resolve_gemini_model_name` (`helium`, `hydrogen`, `3.8-flash`, `flash-lite`, `gemma-4`, `gemma-4-31b`, `gemma-4-26b`), além da cadeia `DEFAULT_GEMINI_FALLBACK_MODELS = ("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it")` (conforme revisão no [ADR-0016](#adr-0016-cadeia-de-modelos-llm-enxuta-para-geração-de-currículo-e-extração-de-vagas)).
   - `_post_with_retry_429` diferencia `429` transiente de cota irrecuperável: se `_is_unrecoverable_model_quota_429(resp)` detectar `limit:\s*0`, `PerDay`, `per_day`, `insufficient_quota` ou `billing_not_active`, aborta imediatamente as retentativas naquele modelo sem dormir; caso contrário, realiza até `max_retries_429 = 2` esperas calculadas por `_parse_llm_retry_delay_seconds` (lendo header `Retry-After`, `error.details[*].retryDelay` do Gemini ou padrão `retry in <N>s`, limitado a `max_backoff_seconds = 45.0`).
   - Quando o usuário não fixou modelo explícito (`_explicit_model == False`), respostas `404` ou `429` no Gemini avançam automaticamente para o próximo modelo de `DEFAULT_GEMINI_FALLBACK_MODELS` e promovem `self.model` ao primeiro modelo funcional. Na extração da resposta, partes com `part.get("thought")` verdadeiro são descartadas antes da validação Pydantic.

4. **Integração Nativa com Ollama Local e *Cloud* Particular (`normalize_ollama_base_url`, `fetch_ollama_models`):**
   - `normalize_ollama_base_url` adiciona `http://` quando ausente, remove sufixos `/api` ou `/v1` e reescreve `://0.0.0.0` para `://127.0.0.1`.
   - `StructuredHTTPLLMClient` aplica `DEFAULT_OLLAMA_TIMEOUT = 180.0` (ajustável via `FF_JOBS_LLM_TIMEOUT`), injeta `Authorization: Bearer <key>` opcional quando `OLLAMA_API_KEY` ou `FF_JOBS_LLM_API_KEY` está definido e remove prefixos `<think>...</think>` (`re.DOTALL`) antes de `model_cls.model_validate_json`.
   - Se `provider="ollama"` for instanciado sem modelo definido, `_discover_ollama_model_names` consulta `GET /api/tags` via `fetch_ollama_models` (`timeout=5.0s`) e inclui os modelos instalados no servidor diretamente na mensagem de `LLMConfigurationError`.

5. **Resolução Automática por Ambiente e Comandos CLI (`create_llm_client_from_env`, `ff-jobs models`):**
   - `create_llm_client_from_env` resolve precedência entre *overrides* explícitos da CLI (`--provider`, `--model`, `--llm-base-url` adicionados a `ff-jobs build`), `FF_JOBS_LLM_PROVIDER` e auto-detecção pelas credenciais presentes (`OPENAI_API_KEY` $\to$ `openai`, `GEMINI_API_KEY`/`GOOGLE_API_KEY` $\to$ `gemini`, `OLLAMA_HOST`/`OLLAMA_API_KEY` $\to$ `ollama`).
   - Adicionado o subcomando `ff-jobs models [--llm-base-url ...]` em `src/ff_jobs/cli.py`, exibindo tabela `rich` com nome do modelo, família, contagem de parâmetros, nível de quantização e tamanho em GB a partir de `GET /api/tags`.
   - `tests/test_cli.py` valida com `httpx.MockTransport` os três transportes (`openai`, `gemini` com *fallback* de `429`/`limit: 0` + filtro de `thought`, e `ollama` local/*cloud* privada com Bearer token, limpeza de `<think>` e descoberta de modelos).

## Alternativas Consideradas
- **Adicionar os SDKs oficiais `openai`, `google-genai` e `ollama` como dependências do projeto**: descartada porque triplicaria a árvore de dependências transitivas para realizar apenas três chamadas HTTP POST/GET JSON simples, além de dificultar testes unificados de transporte via `httpx.MockTransport`.
- **Consumir o Ollama através de seu endpoint de compatibilidade OpenAI (`/v1/chat/completions`) em vez da rota nativa `/api/chat`**: descartada porque a rota nativa `/api/chat` expõe suporte direto a *Structured Outputs* determinístico via parâmetro `format` com schema JSON resolvido e permite correlacionar diretamente os nomes de modelos listados por `GET /api/tags`.
- **Executar *backoff* exponencial cego em todo HTTP `429` sem inspecionar o corpo do erro**: descartada porque erros `limit: 0` e `PerDay` não se recuperam em segundos; dormir até `45s` por tentativa apenas atrasaria o *fallback* para o próximo modelo disponível na cadeia Gemini ou o encerramento rápido da CLI.

## Consequências

### Positivas
- **Portabilidade entre APIs comerciais e inferência soberana/local**: o mesmo pipeline e os mesmos 5 gates *fail-closed* operam sem alteração de código tanto com Gemini/OpenAI quanto com modelos abertos servidos localmente ou em *cloud* particular via Ollama.
- **Alta disponibilidade frente a limites por modelo no Gemini**: a combinação de detecção de cota zero (`_is_unrecoverable_model_quota_429`) com `DEFAULT_GEMINI_FALLBACK_MODELS` absorve indisponibilidades ou cotas zeradas de um modelo específico sem interromper o lote.

### Negativas / Trade-offs
- **Manutenção manual dos transformadores de JSON Schema**: novos recursos avançados do Pydantic v2 (como uniões polimórficas recursivas ou `$ref` cíclicos) exigiriam evolução explícita de `to_strict_json_schema` e `to_gemini_json_schema`.
- **Variabilidade de aderência em modelos locais menores no Ollama**: embora o campo `format` force a gramática sintática do JSON `CVData`, modelos com baixa capacidade de seguimento de instruções podem violar regras semânticas (como citar `evidence_ref` inválido) e esgotar os `3` ciclos *fail-closed* com maior frequência.

---

# ADR-0008: Rastreador de Candidaturas por E-mail com Event Sourcing Local, Classificação Híbrida e Replay Comutativo

- **Status**: Aceito
- **Data**: 2026-12-24

## Contexto
Após a consolidação da máquina de estados SQLite WAL ([ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas)), do cliente REST do Rebase Jobs ([ADR-0003](#adr-0003-cliente-rest-do-rebase-jobs-com-throttling-proativo-erros-tipados-e-sanitização-de-payload)), dos schemas Pydantic v2 estritos ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos)), da CLI injetável ([ADR-0006](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências)) e da camada HTTP multi-provedor com suporte a Ollama ([ADR-0007](#adr-0007-síntese-estruturada-multi-provedor-via-http-openai-gemini-com-fallback-e-ollama)), o ciclo de vida das candidaturas no `ff-jobs` terminava no estado `APPLIED`. Retornos subsequentes — confirmações de ATS, convites de testes técnicos, agendamentos `.ics`, propostas, cancelamentos e rejeições — chegavam na caixa de entrada do usuário sem consolidação automática nem métricas confiáveis de funil.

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

---

# ADR-0009: Rastreamento de Modelo LLM Efetivo em Fallback, Relatório e SQLite

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Com a cadeia automática de *fallback* entre modelos de um mesmo provedor ([ADR-0007](#adr-0007-síntese-estruturada-multi-provedor-via-http-openai-gemini-com-fallback-e-ollama), revisada em [ADR-0016](#adr-0016-cadeia-de-modelos-llm-enxuta-para-geração-de-currículo-e-extração-de-vagas)), uma execução de `ff-jobs build` pode requisitar `gemini-helium` e concluir `extract_job_spec` em `gemini-4-hydrogen` e `synthesize_cv` em `gemini-3.8-flash` após respostas `HTTP 429`, `404` ou *timeout*. Antes desta evolução, o pipeline não registrava qual modelo efetivamente respondeu `200` em cada etapa: nem na saída Rich da CLI, nem em `verification_report.json`, nem em `data/jobs.db`.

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

---

# ADR-0010: Normalização e Estimativa de Faixa Salarial Mensal com Isolamento do CV

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Vagas coletadas via API REST do Rebase Jobs trazem remunerações heterogêneas — anuais em USD/EUR/GBP, mensais em BRL, taxas por hora ou dia, faixas com sufixos (`K`), ou campo ausente — dificultando priorização objetiva na fila `READY_TO_APPLY`. Ao mesmo tempo, textos de descrição frequentemente misturam valores de benefícios (VR/VA, auxílio home-office), bônus ou rodadas de *funding* que não representam salário-base mensal.

Além da precisão de normalização, há uma restrição arquitetural rígida: informações salariais pertencem exclusivamente à **decisão do candidato** (triagem, banco, relatório `job_spec.json`, CLI e `output/fila.md`) e **jamais** podem vazar para `CVData`, prompts de `synthesize_cv`, arquivos `.tex` ou PDFs gerados.

## Decisão
A normalização e estimativa salarial foram modeladas como módulo determinístico isolado em duas camadas com *airgap* estrito em relação à síntese do currículo:

1. **Contrato Pydantic Estrito (`src/ff_jobs/schemas.py`):**
   - Introduzido `SalaryInfo` (`StrictSchema`, `extra="forbid"`, `frozen=True`) com `source` (`'announced' | 'estimated'`), `country`, `currency` (ISO-4217), `monthly_min`, `monthly_max` (com guarda `monthly_min <= monthly_max`), `original_period`, `confidence` e `rationale`.
   - `JobSpec` recebeu o campo opcional `salary_info: SalaryInfo | None = None`, persistido em `output/<slug>/job_spec.json`.

2. **Pipeline Determinístico em 2 Camadas (`src/ff_jobs/salary.py`):**
   - **Camada 1 — Anunciado (`_extract_from_structured_fields` + `_extract_from_text_block`)**: normaliza periodicidades para base mensal usando fatores explícitos (`HOURS_PER_MONTH = 168.0`, `DAYS_PER_MONTH = 21.0`, anual `/ 12`), trata formatos numéricos localizados (`_parse_localized_number`), infere periodicidade implícita (`_infer_implicit_period`), descarta ruído de benefícios e *funding* (`_BENEFIT_OR_FUNDING_NOISE_RE`) e valida limites plausíveis por moeda (`_MONTHLY_SANITY_BOUNDS`).
   - **Camada 2 — Estimado (`_estimate_calibrated_salary`)**: acionada **apenas na ausência** de salário anunciado confiável; cruza país/moeda (`infer_company_country_and_currency`, incluindo pistas de ATS domésticos brasileiros `_BR_DOMESTIC_ATS_HINTS`), senioridade (`infer_seniority_tier`), modelo contratual (`infer_contract_model` — preservando prêmio PJ sobre CLT no Brasil) e especialidades de alta demanda (`_HIGH_DEMAND_SPECIALTIES_RE`).
   - `resolve_job_salary` orquestra as duas camadas, e `format_monthly_salary_values` / `format_salary_info` padronizam a exibição humana.

3. **Isolamento Estrito (*Airgap*) do CV (`src/ff_jobs/llm.py`, `src/ff_jobs/pipeline.py`):**
   - `CVData` não possui campos salariais.
   - `_build_cv_synthesis_prompts` remove explicitamente `salary` e `salary_info` do payload e da especificação enviados ao LLM em `synthesize_cv`.
   - `salary_info` não é repassado para `render_cv_tex`, `write_cv_tex` nem `verify_cv`.

4. **Persistência Ortogonal e Exibição (`src/ff_jobs/db.py`, `src/ff_jobs/cli.py`):**
   - Migração idempotente adiciona colunas `salary_source` (com `CHECK IN ('announced', 'estimated')`), `salary_country`, `salary_currency`, `salary_monthly_min`, `salary_monthly_max`, `salary_confidence` e `salary_rationale` em `jobs`.
   - `JobBuildOutcome.format_monthly_salary()` e `JobRecord` expõem a faixa mensal em `ff-jobs build`, `ff-jobs queue` e na exportação Markdown `output/fila.md`.

5. **Golden Evaluation Harness (`tests/fixtures/salary_golden/manifest.json`, `tests/test_salary_golden.py`):**
   - Suíte parametrizada com `17` fixtures multi-moeda e multi-periodicidade (além de testes de prêmio PJ vs. CLT, guardas de sanidade e prova de *airgap* em `cv_data.json`, `.tex` e texto do PDF).

## Alternativas Consideradas
- **Delegar extração e estimativa salarial diretamente ao LLM em `extract_job_spec`**: descartada por introduzir variação não determinística, maior custo de *tokens* e maior risco de confundir benefícios/equity com salário-base mensal.
- **Incluir salário estimado no `CVData` ou no cabeçalho do PDF**: descartada porque vazaria metadados internos de triagem/negociação para um documento enviado ao recrutador.
- **Converter todas as moedas para BRL usando câmbio fixo**: descartada para evitar distorção temporal por flutuação cambial; o valor é preservado na moeda nativa ISO-4217 normalizada para base mensal.

## Consequências

### Positivas
- **Comparabilidade imediata na fila**: vagas anuais, mensais, horárias e diárias passam a aparecer normalizadas por mês com origem explícita (`announced` vs. `estimated`) e `rationale`.
- **Segurança comprovável contra vazamento**: testes automatizados e o teste E2E cruzado verificam ausência de valores/termos salariais no prompt de síntese, `cv_data.json`, `.tex` e PDF.
- **Cobertura contra regressões**: as `17` fixtures do *golden harness* travam parsing multi-moeda, periodicidade e filtro anti-benefício no `pytest`.

### Negativas / Trade-offs
- **Baselines estimados estáticos**: a Camada 2 usa faixas calibradas em código (`_ESTIMATED_MONTHLY_BASELINES`) que exigem atualização periódica conforme o mercado evolui.
- **Sem conversão cambial automática entre moedas**: comparar uma vaga em `USD` com outra em `BRL` na fila exige julgamento do candidato, priorizando exatidão da moeda original.

---

# ADR-0011: Destaque Tipográfico Ancorado de Keywords e Métricas com Orçamento Bold

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Currículos ATS em página única precisam facilitar leitura dinâmica (*scanning*) por recrutadores humanos sem violar o determinismo do renderizador nem a integridade factual do grafo de evidências ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos), [ADR-0005](#adr-0005-renderização-latex-determinística-e-verificador-único-fail-closed-de-cinco-gates)). No estado anterior, o destaque via `\textbf{...}` dependia apenas dos arrays `highlights` retornados pelo LLM — o que causava dois problemas opostos: blocos sem negrito em métricas relevantes ou excesso de `NotoSans-Bold` poluindo a leitura e ameaçando o limite de 1 página A4.

Além disso, permitir que o LLM emitisse tags LaTeX ou escolhesse termos sem filtro contra `EvidenceGraph` violaria os invariantes *fail-closed* do projeto.

## Decisão
O destaque tipográfico passou a ser computado de forma determinística no renderizador e orquestrado no pipeline, sempre sobre texto plano escapado:

1. **Enriquecimento Ancorado no Pipeline (`src/ff_jobs/pipeline.py`, `src/ff_jobs/render.py`):**
   - Criado `enrich_cv_highlights(cv_data, evidence_graph=..., job_keywords=...)` executado após `_hydrate_project_urls(...)` e antes de `write_cv_tex(...)`.
   - O LLM continua emitindo apenas texto plano em JSON estrito (zero LaTeX); o enriquecimento prioriza termos na ordem **métrica de impacto > must-have / keyword da vaga > secundário**.
   - Todo termo candidato é filtrado contra `EvidenceGraph` (incluindo variantes de superfície em `_KEYWORD_SURFACE_VARIANTS`) e só recebe destaque quando aparece literalmente no bloco com fronteira léxica segura (`_is_valid_token_boundary`).

2. **Detecção Automática de Métricas de Impacto (`extract_impact_metric_spans`):**
   - Expressões numéricas de impacto verificáveis no próprio texto (percentuais, ganhos de latência/vazão, valores monetários/economia, escala) são identificadas por `_IMPACT_METRIC_PATTERNS` e priorizadas acima de keywords genéricas.

3. **Orçamento Tipográfico de `NotoSans-Bold` (`_select_budgeted_highlight_spans`):**
   - Limites explícitos em `render.py` impedem sobrecarga visual e preservam a densidade de 1 página A4:
     - `MAX_BLOCK_BOLD_CHAR_RATIO = 0.32` (teto de caracteres em negrito por bloco);
     - `MAX_DOC_PROSE_BOLD_CHAR_RATIO = 0.25` (teto global na prosa do documento);
     - `MAX_SUMMARY_BOLD_SPANS = 7`, `MAX_BULLET_BOLD_SPANS = 5` e `MAX_PROJECT_BOLD_SPANS = 3`.
   - `render_highlighted_text` e `_render_text_with_spans` aplicam `escape_latex` antes de envolver apenas os intervalos selecionados em `\textbf{...}`, preservando o determinismo byte a byte exigido pelo Gate 2.

4. **Validação Tipográfica e de Página Única (`tests/test_render_verify.py`, `tests/test_integration_e2e.py`):**
   - Testes unitários cobrem fronteira léxica, escape seguro, filtragem contra `EvidenceGraph`, priorização de métricas e tetos de orçamento.
   - Oráculos com compilação **LuaLaTeX real + PyMuPDF** validam **5/5 Gates PASS**, exatamente `1` página A4, presença efetiva de `NotoSans-Bold` nos destaques e respeito ao orçamento de prosa.

## Alternativas Consideradas
- **Permitir que o LLM insira `\textbf{...}` diretamente nos campos de texto**: descartada porque reintroduz risco de injeção/quebra LaTeX e viola a separação entre síntese semântica e renderização determinística.
- **Destacar todas as ocorrências de todas as keywords do `EvidenceGraph`**: descartada porque gera poluição visual (*wall of bold*), alarga glifos em `NotoSans-Bold` e aumenta risco de `Overfull \hbox` ou estouro para 2 páginas.
- **Usar cores adicionais para destacar keywords no corpo**: descartada para manter aderência ao estilo sobrio do template `templates/ats_optmized.tex` (reservando `#3B82F6` para links de projetos).

## Consequências

### Positivas
- **Escaneabilidade consistente**: métricas de impacto e competências exigidas pela vaga recebem destaque visual previsível mesmo quando o LLM omite `highlights`.
- **Segurança factual e sintática**: nenhum termo fora de `EvidenceGraph` é promovido a destaque, e nenhum comando LaTeX vem do LLM.
- **Densidade tipográfica controlada**: o orçamento por bloco e global mantém a taxa de `NotoSans-Bold` equilibrada e protege o invariante de página única A4.

### Negativas / Trade-offs
- **Cobertura finita de padrões de métrica e variantes**: expressões incomuns de impacto ou sinônimos fora de `_IMPACT_METRIC_PATTERNS` e `_KEYWORD_SURFACE_VARIANTS` podem não receber destaque automático até que o catálogo seja expandido.
- **Seleção determinística conservadora**: quando um bullet denso contém mais candidatos do que o orçamento permite, keywords secundárias são propositalmente mantidas em peso regular para respeitar `MAX_BLOCK_BOLD_CHAR_RATIO`.

---

# ADR-0012: Auditoria Estruturada de Descartes e Diagnóstico do Cutoff em SQLite

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Na arquitetura anterior ([ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas), [ADR-0006](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências)), vagas barradas no Hard-Blocker Gate (`evaluate_cutoff`), descartadas manualmente via `ff-jobs dismiss`, encerradas remotamente no catálogo Rebase ou esgotadas após `3` tentativas de build compartilhavam apenas os campos `dismissed`, `attempts` e o texto livre `last_error`. Além disso, quando `approved=False`, o `pipeline.py` não persistia `job_spec` nem o detalhamento estruturado do corte em `data/jobs.db`.

Essa perda de estrutura impedia duas evoluções essenciais sem gastar novos *tokens* de LLM: (1) gerar relatórios analíticos exatos separando reprovações de perfil, falhas técnicas de build e descartes humanos; e (2) reavaliar localmente vagas barradas no corte após atualizar o `EvidenceGraph` ou `config/filters.yaml`. Qualquer extensão também precisava preservar o `CHECK` estrito de `jobs.status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')` e manter compatibilidade com bancos legados e *rollback*, seguindo o padrão ortogonal estabelecido em [ADR-0009](#adr-0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatório-e-sqlite) e [ADR-0010](#adr-0010-normalização-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv).

## Decisão
A auditoria estruturada de descartes foi introduzida em quatro camadas acopladas por schemas estritos:

1. **Enums e Payload Estrito (`src/ff_jobs/schemas.py`):**
   - Criados `DismissSource` (`cutoff`, `manual`, `remote`, `build_exhausted`) e `DismissReasonCode` (`hard_blocker`, `hard_exclusion`, `low_coverage`, `build_failed`, `manual`, `remote_closed`).
   - Criado `CutoffDetails(StrictSchema)` (`extra="forbid"`, `frozen=True`) registrando `approved`, `reason_code`, `must_have_coverage`, `weighted_score`, `min_must_have_score`, `matched_must_haves`, `missing_must_haves`, `triggered_hard_blockers`, `triggered_hard_exclusions` e `reasons`.
   - `CutoffDecision` foi estendido de forma retrocompatível com `min_must_have_score`, `triggered_hard_blockers`, `triggered_hard_exclusions`, `reason_code` e `to_cutoff_details()`.
   - `JobSpec.evaluate_cutoff(...)` passou a atribuir `reason_code` com precedência determinística quando reprovada: **`hard_blocker` > `hard_exclusion` > `low_coverage`**.

2. **Migração Idempotente e Tolerância a Rollback (`src/ff_jobs/db.py`):**
   - `JobRepository.migrate()` adiciona quatro colunas ortogonais anuláveis via `PRAGMA table_info('jobs')`, sem alterar o `CHECK` de `jobs.status`:
     - `dismiss_source TEXT CHECK (dismiss_source IS NULL OR dismiss_source IN (...))`;
     - `dismiss_reason_code TEXT CHECK (dismiss_reason_code IS NULL OR dismiss_reason_code IN (...))`;
     - `cutoff_details_json TEXT`;
     - `job_spec_json TEXT`.
   - Adicionado índice `idx_jobs_dismiss_source ON jobs (dismiss_source)`.
   - `_jobs_select_sql` projeta `NULL AS <col>` para bancos pré-migração, e `JobRecord` oferece `parse_cutoff_details()` e `parse_job_spec()`.

3. **Semântica de Esgotamento de Build (`record_build_failure`):**
   - Ao atingir `current.attempts + 1 >= max_attempts` (padrão `3`), `record_build_failure` grava `dismiss_source='build_exhausted'` e `dismiss_reason_code='build_failed'`, **mantendo `status='NEW'` e `dismissed=0`** para preservar compatibilidade com a máquina de estados existente e distinguir exaustão técnica de descarte de perfil ou humano.

4. **Propagação no Pipeline e CLI (`src/ff_jobs/pipeline.py`, `src/ff_jobs/cli.py`):**
   - `process_new_job` persiste `job_spec_json` e `cutoff_details_json` mesmo quando `approved=False` (gravando `dismiss_source='cutoff'` e o `reason_code`), e também nos caminhos `READY_TO_APPLY` e `record_build_failure`.
   - `ff-jobs dismiss` grava `dismiss_source='manual'` e `dismiss_reason_code='manual'`.
   - `ff-jobs fetch` marca vagas locais `NEW` não descartadas que aparecem como `encerrada`/`oculta` na conta Rebase com `dismiss_source='remote'` e `dismiss_reason_code='remote_closed'`, sem jamais sobrescrever `manual`, `READY_TO_APPLY` ou `APPLIED`.

## Alternativas Consideradas
- **Adicionar valores como `'DISMISSED'` ou `'EXHAUSTED'` em `jobs.status`**: descartada por violar a invariante de [ADR-0002](#adr-0002-persistência-sqlite-em-modo-wal-e-máquina-de-estados-estrita-das-vagas) (`status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')`) e quebrar migrações e *rollbacks*.
- **Continuar inferindo motivos exclusivamente por regex sobre `last_error`**: descartada por ser frágil diante de múltiplos motivos simultâneos e não preservar o `JobSpec` necessário para reavaliação determinística local.
- **Marcar `dismissed=1` ao atingir `max_attempts=3`**: descartada para manter separação semântica clara entre vagas descartadas e vagas pendentes tecnicamente esgotadas, evitando regressão em `list_pending_for_build` e testes legados.

## Consequências

### Positivas
- **Auditabilidade completa do corte**: toda decisão de triagem preserva o `JobSpec` exato e os critérios avaliados (`matched`/`missing`, blockers/exclusions e `min_must_have_score` vigente).
- **Migração segura sobre snapshots legados**: validado sobre cópia do `data/jobs.db` real (pré-ciclo anterior) com `PRAGMA integrity_check == ok` e preservação integral de registros legados descartados.
- **Fundação limpa para analytics e reavaliação local**: viabiliza [ADR-0013](#adr-0013-relatório-analítico-de-vagas-ignoradas-near-misses-e-política-anti-alucinação) e [ADR-0014](#adr-0014-reavaliação-local-determinística-do-cutoff-e-proteção-de-decisão-humana) com zero custo de LLM.

### Negativas / Trade-offs
- **Aumento no tamanho por linha em `jobs`**: `job_spec_json` e `cutoff_details_json` adicionam payloads JSON textuais na tabela principal (pequenos e limitados por vaga).
- **Registros legados permanecem sem `job_spec_json`**: vagas descartadas antes desta mudança não ganham retroativamente `JobSpec`, exigindo tratamento explícito como legadas nos consumidores.

---

# ADR-0013: Relatório Analítico de Vagas Ignoradas, Near-Misses e Política Anti-Alucinação

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Com a auditoria estruturada de descartes em SQLite ([ADR-0012](#adr-0012-auditoria-estruturada-de-descartes-e-diagnóstico-do-cutoff-em-sqlite)), passou a ser possível diagnosticar de forma objetiva *por que* vagas estão sendo ignoradas pelo pipeline. Sem um agregador dedicado, o operador precisaria inspecionar `jobs.db` manualmente com SQL para distinguir reprovações de perfil (`cutoff`), falhas técnicas (`build_exhausted`), descartes humanos (`manual`), vagas encerradas remotamente (`remote`) e registros legados.

Além disso, um ranking ingênuo de `must_haves` ausentes criaria um risco oposto à filosofia do projeto ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos)): induzir o usuário a adicionar tecnologias não comprovadas ao currículo apenas para passar no corte. O relatório precisa explicitar a diferença entre **gap potencial de indexação/sinônimo** e **gap real de portfólio**, reutilizando o padrão determinístico já adotado em `src/ff_jobs/metrics.py` ([ADR-0008](#adr-0008-rastreador-de-candidaturas-por-e-mail-com-event-sourcing-local-classificação-híbrida-e-replay-comutativo)).

## Decisão
Foi criado um agregador determinístico offline e um novo subcomando CLI com schemas estritos:

1. **Schemas `StrictSchema` (`src/ff_jobs/schemas.py`):**
   - Adicionados `GapClassification` (`"potential_indexing_or_synonym_gap" | "portfolio_gap"`), `RejectedCountBucket`, `MissingMustHaveStat`, `NearMissJob`, `RejectedJobEntry` e `RejectedReport`.

2. **Agregador Determinístico (`src/ff_jobs/rejected.py`):**
   - Espelha o desenho puro de `src/ff_jobs/metrics.py`: opera exclusivamente sobre `JobRepository` (e opcionalmente `EvidenceGraph` e lista de repos de `sources.yaml`), com **0 chamadas HTTP e 0 tokens de LLM**.
   - Separa contagens e distribuições por `dismiss_source` e `dismiss_reason_code` (`cutoff`, `build_exhausted`, `manual`, `remote`) e contabiliza explicitamente registros legados (`cutoff_details_json` ausente, inferidos conservadoramente via `last_error`).
   - **Ranking de `must_haves` ausentes e política anti-alucinação**: `classify_missing_must_have` classifica cada termo ausente em `low_coverage` de forma determinística:
     - `potential_indexing_or_synonym_gap`: termo já coberto no grafo atual, prática genérica de testes quando há evidência como `pytest`/`JUnit`, menção textual ou variante lexical no grafo (ex.: `Kubernetes` em métrica declarada ou `ReactJS` quando `React` existe), repositório em `sources.yaml` ainda não indexado, ou ferramenta CLI/prática sem `import` estático (orientando declarar em `business_metrics.yaml` *somente se comprovada*);
     - `portfolio_gap`: sem evidência comprovada no grafo — jamais sugere adicionar tecnologia não comprovada ao CV.
   - **Near-misses com guarda IEEE-754**: filtra vagas `cutoff/low_coverage` com `gap = round(min_score - coverage, 6)` dentro de `0.0 < gap <= near_miss_delta` (evitando falso negativo em `0.60 - 0.45 == 0.15000000000000002`), exibindo os `must_haves` faltantes e a faixa salarial mensal já extraída ([ADR-0010](#adr-0010-normalização-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv)).
   - Exportadores determinísticos `format_rejected_report_markdown`, `format_rejected_report_json` e `export_rejected_report`.

3. **Superfície CLI (`src/ff_jobs/cli.py`):**
   - Exposto `ff-jobs rejected [--source ...] [--reason ...] [--since-days N] [--near-miss-delta 0.15] [--limit 20] [--export arquivo.md|.json] [--json]` ([ADR-0006](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências)), com tabelas Rich, `escape_markup` e carregamento gracioso caso `evidence_graph.json` ou `sources.yaml` não existam.

## Alternativas Consideradas
- **Usar um LLM para resumir motivos de rejeição**: descartada por adicionar custo, latência, não determinismo e risco de sugerir competências não comprovadas.
- **Ignorar registros legados sem `cutoff_details_json`**: descartada porque esconderia todo o histórico acumulado antes da [ADR-0012](#adr-0012-auditoria-estruturada-de-descartes-e-diagnóstico-do-cutoff-em-sqlite).
- **Reutilizar `ff-jobs stats`**: descartada para manter `stats` focado exclusivamente no funil pós-candidatura (`application_key`), separando claramente triagem local pré-candidatura de respostas de recrutamento.

## Consequências

### Positivas
- **Calibração baseada em dados reais**: expõe rapidamente *near-misses* e termos recorrentes ausentes com contexto salarial para priorizar indexação e leitura.
- **Preservação rigorosa da política anti-alucinação**: todo relatório destaca explícita e textualmente a diferença entre gap de indexação/sinônimo e gap real de competência.
- **Reprodutibilidade offline**: exportações `.md` e `.json` são byte-a-byte determinísticas para o mesmo banco e `clock`.

### Negativas / Trade-offs
- **Heurística finita de termos CLI/práticas**: `_CLI_OR_PRACTICE_GAPS` e `_GENERIC_TESTING_TERMS` precisam de manutenção incremental caso novas práticas sem `import` estático se tornem frequentes.
- **Inferência parcial em legados**: registros legados sem `cutoff_details_json` dependem do formato textual gravado anteriormente em `last_error` (e podem conter apenas os 8 primeiros itens de `matched`/`missing`).

---

# ADR-0014: Reavaliação Local Determinística do Cutoff e Proteção de Decisão Humana

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Quando o candidato indexa um novo repositório autoral, declara uma métrica/ferramenta CLI comprovada em `config/business_metrics.yaml` ou ajusta `min_must_have_score` em `config/filters.yaml`, vagas anteriormente barradas no Hard-Blocker Gate ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos), [ADR-0012](#adr-0012-auditoria-estruturada-de-descartes-e-diagnóstico-do-cutoff-em-sqlite)) e identificadas em `ff-jobs rejected` ([ADR-0013](#adr-0013-relatório-analítico-de-vagas-ignoradas-near-misses-e-política-anti-alucinação)) podem passar a atender ao corte. Reexecutar `extract_job_spec` via LLM ou recolher vagas na API Rebase apenas para testar o novo corte desperdiçaria cota e tempo.

Ao mesmo tempo, automatizar reativação traz dois riscos críticos: (1) reabrir acidentalmente vagas **descartadas manualmente** (`dismiss_source='manual'`) ou **encerradas remotamente** (`dismiss_source='remote'`); e (2) misturar reavaliação de perfil com reset de falhas técnicas de build (`build_exhausted`).

## Decisão
A reavaliação local foi implementada como motor puramente em memória com proteção em profundidade no SQLite:

1. **Defesa em Profundidade no Repositório (`src/ff_jobs/db.py`):**
   - `reactivate_cutoff_job(slug, cutoff_details=..., match_score=...)`: exige `status == NEW`, `dismissed is True` e `dismiss_source == 'cutoff'` tanto em Python (levantando `InvalidStateTransitionError`) quanto na cláusula `WHERE` do `UPDATE`. Mantém `status='NEW'`, preserva `job_spec_json`, atualiza `cutoff_details_json` e limpa `dismiss_source`/`dismiss_reason_code`/`last_error`.
   - `reset_exhausted_build_job(slug, max_attempts=3)`: exige `status == NEW`, `dismissed is False` e `attempts >= max_attempts` (ou `dismiss_source == 'build_exhausted'`), zerando `attempts = 0` e limpando `dismiss_source`/`dismiss_reason_code`/`last_error`.

2. **Motor Local 0 HTTP / 0 Tokens (`src/ff_jobs/reevaluate.py`):**
   - Jamais importa ou invoca `llm.py`, `rebase.py` ou `httpx`.
   - `reevaluate_cutoff_jobs(...)` reexecuta `JobSpec.evaluate_cutoff(...)` em memória ($O((M+K)\cdot N)$) usando o `EvidenceGraph` e `config/filters.yaml` atuais contra o `job_spec_json` persistido das vagas com `dismiss_source='cutoff'`.
   - Calcula o *diff* exato (`old_coverage -> new_coverage`, `newly_matched_must_haves`, `remaining_missing_must_haves`) e **ignora explicitamente** vagas legadas sem `job_spec_json`, `manual`, `remote`, `READY_TO_APPLY` e `APPLIED`.
   - Em modo `--apply`, muta **somente** vagas que transicionaram de `REPROVADA -> APROVADA` (mantendo `cutoff_details_json` intacto nas que permanecem reprovadas).
   - `retry_failed_builds(...)` isola o fluxo de reset de `attempts` para vagas `build_exhausted`, evitando mistura acidental com reavaliação de corte.

3. **Interface CLI Segura por Padrão (`src/ff_jobs/cli.py`):**
   - Exposto `ff-jobs reevaluate [--dry-run] [--apply] [--retry-failed] [--since-days N] [--slug ...] [--filters-config ...] [--evidence-path ...] [--db-path ...]` ([ADR-0006](#adr-0006-orquestração-fail-closed-do-pipeline-de-build-configuração-yaml-tipada-e-cli-com-injeção-de-dependências)).
   - Opera em **`--dry-run` por padrão** (exibe tabela Rich sem mutar `jobs.db`); rejeita `--dry-run` combinado com `--apply` com código de saída `1`; nunca instancia `llm_factory` nem `rebase_factory`.

## Alternativas Consideradas
- **Reexecutar `extract_job_spec` ao reavaliar vagas descartadas**: descartada por violar o requisito de 0 chamadas HTTP e 0 tokens e introduzir não determinismo na calibração.
- **Permitir que `reevaluate --apply` reative vagas sem `dismiss_source` (legadas) inferindo por texto**: descartada porque vagas legadas não possuem `job_spec_json` completo e poderiam conter descartes manuais disfarçados.
- **Usar o mesmo comando sem flag separada para resetar `attempts` de `build_exhausted`**: descartada para evitar que uma calibração de perfil reenfileire automaticamente falhas técnicas recorrentes de compilação/schema.

## Consequências

### Positivas
- **Ciclo completo de calibração instantâneo e gratuito**: validado no teste E2E `index -> build (cutoff) -> rejected -> index (Go) -> reevaluate --dry-run -> reevaluate --apply -> build (5/5 PASS em READY_TO_APPLY)` sobre snapshot legado real de `data/jobs.db`, preservando rastreamento de modelo ([ADR-0009](#adr-0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatório-e-sqlite)), faixa salarial ([ADR-0010](#adr-0010-normalização-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv)) e orçamento bold ([ADR-0011](#adr-0011-destaque-tipográfico-ancorado-de-keywords-e-métricas-com-orçamento-bold)).
- **Garantia mecânica de decisão humana**: nem bugs de CLI nem chamadas diretas ao repositório conseguem reativar `manual`, `remote`, `READY_TO_APPLY` ou `APPLIED`.
- **Reversibilidade comprovada**: o merge `--no-ff` da Fase 3 foi revertido com `git revert -m 1` em worktree isolado mantendo Fase 1, Fase 2 e o schema SQLite íntegros.

### Negativas / Trade-offs
- **Vagas legadas sem `job_spec_json` exigem decisão manual**: se o usuário desejar reavaliá-las, precisa reabrir explicitamente via `reopen_dismissed` ou reexecutar `build`.
- **Mudanças semânticas na extração do anúncio não são refletidas**: como o `JobSpec` persistido é reutilizado sem chamar LLM, alterações de *prompt* de extração só valem para novas vagas ou rebuilds explícitos.

---

# ADR-0016: Cadeia de Modelos LLM Enxuta para Geração de Currículo e Extração de Vagas

- **Status**: Aceito
- **Data**: 2026-12-28

## Contexto
As evoluções anteriores da camada LLM ([ADR-0007](#adr-0007-síntese-estruturada-multi-provedor-via-http-openai-gemini-com-fallback-e-ollama) e [ADR-0009](#adr-0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatório-e-sqlite)) adotavam modelos *frontier* pesados como padrão e topo das cadeias automáticas de fallback (`gemini-4-neon`, `gemini-4-carbon`, `claude-opus-5-6`, `claude-opus-5-5`, `gpt-6.3-astra`), além de manter modelos legados (`gpt-5.4`, `gpt-5`, `gpt-4.1`, `gpt-4.1-mini`, `gpt-4o-mini`, `claude-sonnet-5-5`) no catálogo padrão.

Na prática operacional do `ff-jobs`, tanto a extração estruturada de `JobSpec` quanto a síntese de `CVData` para geração do PDF operam sobre contratos rígidos (`StrictSchema`, *Structured Outputs*), contexto compactado e validação externa pelos 5 gates *fail-closed* ([ADR-0005](#adr-0005-renderização-latex-determinística-e-verificador-único-fail-closed-de-cinco-gates)). O uso automático de modelos *frontier* (como o Gemini Neon) aumenta custo, latência de resposta e frequência de `HTTP 429` por cota restrita, sem necessidade para tarefas já ancoradas no `EvidenceGraph` ([ADR-0004](#adr-0004-grafo-de-evidências-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos)).

## Decisão
A cadeia padrão e o catálogo `SUPPORTED_MODELS` em `src/ff_jobs/llm.py` foram simplificados para priorizar modelos rápidos, econômicos e dedicados por provedor:

1. **Google Gemini (`DEFAULT_GEMINI_MODEL = "gemini-helium"`):**
   - Cadeia automática `DEFAULT_GEMINI_FALLBACK_MODELS`: `("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it")`.
   - `gemini-4-neon` e `gemini-4-carbon` foram removidos da cadeia automática e de `SUPPORTED_MODELS`, permanecendo disponíveis apenas por *opt-in* explícito via `--model` / `FF_JOBS_LLM_MODEL` (aliases `"neon"`, `"gemini-neon"`, `"carbon"`, `"gemini-carbon"`).
   - Adicionados aliases de conveniência `"gemini-4-helium"` $\to$ `"gemini-helium"` e `"3.8"` / `"3.8-flash"` / `"gemini-3.8"` $\to$ `"gemini-3.8-flash"`.

2. **Anthropic Claude (`DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-6"`):**
   - Cadeia automática `DEFAULT_CLAUDE_FALLBACK_MODELS`: `("claude-sonnet-5-6", "claude-haiku-5-5")`.
   - `claude-opus-5-6`, `claude-opus-5-5` e `claude-sonnet-5-5` foram removidos da cadeia automática e de `SUPPORTED_MODELS`, mantendo aliases *opt-in* (`"opus"`, `"opus-5.6"`, `"opus-5.5"`, `"sonnet-5.5"`).

3. **OpenAI / ChatGPT — Série GPT-6 (`DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"`):**
   - Cadeia automática `DEFAULT_OPENAI_FALLBACK_MODELS`: `("gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna")`.
   - `gpt-6.3-astra` e modelos legados (`gpt-5.4`, `gpt-5`, `gpt-4.1`, `gpt-4.1-mini`, `gpt-4o-mini`) foram removidos da cadeia automática e de `SUPPORTED_MODELS`, mantendo aliases *opt-in* (`"astra"`, `"gpt-5"`, `"gpt-4.1"`, `"gpt-4o-mini"`). O alias `"gpt-6"` passou a resolver para `"gpt-6.2-sol"`.

4. **Observabilidade e Documentação (`cli.py`, `README.md`, ADRs):**
   - `ff-jobs models` passa a exibir exclusivamente o catálogo enxuto dos 3 provedores em nuvem (`6` modelos Gemini/Gemma, `2` Claude e `3` OpenAI GPT-6), e os textos de ajuda da CLI e exemplos do `README.md` refletem os novos padrões.

## Alternativas Consideradas
- **Remover completamente os aliases *opt-in* dos modelos *frontier* e legados**: descartada para evitar quebra imediata de scripts ou ambientes do usuário que especifiquem `--model neon`, `--model opus` ou `--model gpt-4o-mini` explicitamente.
- **Usar modelos distintos por etapa (`extract_job_spec` vs. `synthesize_cv`) via configuração dupla**: descartada por adicionar complexidade de configuração sem ganho claro frente a iniciar diretamente em `gemini-helium` / `claude-sonnet-5-6` / `gpt-6.2-sol` em ambas as etapas.

## Consequências

### Positivas
- **Menor latência e menor consumo de cota/custo**: a geração de currículo inicia diretamente em `gemini-helium`, `claude-sonnet-5-6` ou `gpt-6.2-sol`, evitando tentativas desperdiçadas de `429` em modelos *frontier*.
- **Catálogo claro e previsível**: `ff-jobs models` apresenta apenas os modelos recomendados para extração estruturada e geração de CV em PDF.
- **Compatibilidade preservada**: execuções manuais com `--model` explícito continuam aceitando aliases anteriores sem regressão.

### Negativas / Trade-offs
- **Fallback OpenAI restrito à série GPT-6**: contas sem acesso à família GPT-6 precisarão informar `--model` (ex.: `gpt-4.1` ou `gpt-4o-mini`) explicitamente em vez de depender da cadeia automática.
- **Menor margem de raciocínio em vagas muito ambíguas**: caso `gemini-helium` ou `claude-haiku-5-5` tenham dificuldade pontual para respeitar os limites dos 5 gates em descrições extensas, o usuário deve optar manualmente por um modelo maior via `--model`.
