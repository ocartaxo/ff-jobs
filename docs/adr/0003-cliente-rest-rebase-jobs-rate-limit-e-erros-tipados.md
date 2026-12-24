# ADR-0003: Cliente REST do Rebase Jobs com Throttling Proativo, Erros Tipados e Sanitização de Payload

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com a base do pacote ([ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md)) e o repositório SQLite ([ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md)) estabelecidos, o serviço precisava integrar-se à API REST v1 do Rebase Jobs (`https://rebasedev.com.br`) para descoberta de vagas, deduplicação com a lista pessoal e sincronização de candidaturas (Etapa 3 / commit `45e9e30`). A integração impunha cinco restrições de contrato:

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
