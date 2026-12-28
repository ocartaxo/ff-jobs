# ADR-0007: Síntese Estruturada Multi-Provedor via HTTP (OpenAI, Gemini com Fallback e Ollama)

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
A orquestração introduzida no [ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md) definiu o protocolo `LLMClient` para alimentar os schemas Pydantic v2 estritos do [ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md) e o verificador *fail-closed* do [ADR-0005](0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md). Na operação real com múltiplos provedores de inferência (commit `0371e05` e evolução subsequente em `src/ff_jobs/llm.py` e `src/ff_jobs/cli.py`), surgiram cinco restrições técnicas concretas:

1. Incompatibilidade entre dialetos de *Structured Outputs* por provedor: endpoints compatíveis com OpenAI exigem `response_format.json_schema` com `additionalProperties: false`, `required` exaustivo e ausência de `default`; já a API REST do Gemini (`responseJsonSchema`) e a API nativa do Ollama (`format`) rejeitam ou lidam mal com referências `$ref`/`$defs` não resolvidas e metadados `title`/`default`.
2. Esgotamento assimétrico de cota por modelo na API Gemini: chaves gratuitas ou com *tier* restrito frequentemente recebem HTTP `429` com `limit: 0`, `PerDay` ou HTTP `404` em um modelo específico, enquanto modelos irmãos da mesma conta permanecem disponíveis.
3. Emissão de blocos intermediários de raciocínio (*thinking*): modelos Gemini retornam partes marcadas com `"thought": true` em `candidates[0].content.parts`, e modelos locais no Ollama (ex.: famílias Qwen/DeepSeek) podem prefixar `<think>...</think>` antes do objeto JSON, quebrando `model_validate_json` se não higienizados.
4. Particularidades operacionais de instâncias Ollama locais e em *cloud* privada: a variável `OLLAMA_HOST` frequentemente contém endereço de *bind* `0.0.0.0:11434` (inválido como destino de cliente HTTP), servidores privados atrás de *proxy* exigem `Authorization: Bearer <token>`, e a inferência local requer *timeout* superior aos `60s` de APIs em nuvem e descoberta prévia dos modelos instalados.
5. Consumo excessivo de *input tokens* caso o payload bruto completo do Rebase Jobs e os ponteiros longos `commit:<sha>|import:...` do `EvidenceGraph` sejam enviados integralmente em cada ciclo.

## Decisão
Foram expandidos `src/ff_jobs/llm.py`, `src/ff_jobs/cli.py`, `src/ff_jobs/pipeline.py` e `tests/test_cli.py`, implementando `StructuredHTTPLLMClient` diretamente sobre `httpx.Client` (sem SDKs proprietários) para `ProviderName = Literal["openai", "gemini", "ollama"]`, organizado em cinco frentes:

1. **Compiladores Dedicados de JSON Schema a partir do Pydantic v2 (`to_strict_json_schema`, `to_gemini_json_schema`):**
   - `to_strict_json_schema(model_cls)` percorre recursivamente `model_cls.model_json_schema()`, forçando `additionalProperties = False`, `required = list(props.keys())` e removendo chaves `default` para `POST /chat/completions` (`provider="openai"`, modelo padrão `DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"`, cadeia `gpt-6.2-sol` $\to$ `gpt-6.1-terra` $\to$ `gpt-6-luna`) e para `POST /v1/messages` da Anthropic (`provider="claude"`, modelo padrão `DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-6"`, cadeia `claude-sonnet-5-6` $\to$ `claude-haiku-5-5`, revisado pelo [ADR-0016](0016-cadeia-de-modelos-llm-enxuta-para-geracao-de-cv.md)).
   - `to_gemini_json_schema(model_cls)` extrai `$defs`, resolve todas as referências `#/$defs/<Nome>` *inline* por cópia profunda e elimina `title`, `default` e `$defs`, alimentando tanto `generationConfig.responseJsonSchema` no Gemini (`POST /models/{model}:generateContent`) quanto o campo `format` na rota nativa do Ollama (`POST /api/chat` com `stream: False`).

2. **Compactação Determinística de Contexto de Entrada (`_compact_job_payload`, `_compact_evidence_items`):**
   - `_compact_job_payload` filtra o anúncio para manter apenas `_RELEVANT_JOB_KEYS` (`slug`, `title`, `company`, `seniority`, `location`, `work_mode`, `hiring_models`, `salary`, `published_at`, `skills_principais`, `skills_diferenciais`, `skills`) mais `description`/`description_md`.
   - `_compact_evidence_items` projeta cada `EvidenceItem` apenas em `(id, term, source_type, repo)`, omitindo as strings longas de `pointer` irrelevantes para a escolha de `evidence_ref` pelo LLM.

3. **Cadeia de *Fallback* Gemini e Classificação de HTTP `429` (`DEFAULT_GEMINI_FALLBACK_MODELS`, `_post_with_retry_429`):**
   - Definido `DEFAULT_GEMINI_MODEL = "gemini-helium"` com normalização de prefixo `models/` e apelidos curtos em `resolve_gemini_model_name` (`helium`, `hydrogen`, `3.8-flash`, `flash-lite`, `gemma-4`, `gemma-4-31b`, `gemma-4-26b`), além da cadeia `DEFAULT_GEMINI_FALLBACK_MODELS = ("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it")` (conforme revisão no [ADR-0016](0016-cadeia-de-modelos-llm-enxuta-para-geracao-de-cv.md)).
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
