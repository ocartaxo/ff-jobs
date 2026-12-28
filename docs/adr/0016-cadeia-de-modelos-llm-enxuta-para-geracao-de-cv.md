# ADR-0016: Cadeia de Modelos LLM Enxuta para Geração de Currículo e Extração de Vagas

- **Status**: Aceito
- **Data**: 2026-12-28

## Contexto
As evoluções anteriores da camada LLM ([ADR-0007](0007-sintese-estruturada-multi-provedor-llm-fallback-de-cota-e-suporte-a-ollama.md) e [ADR-0009](0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatorio-e-sqlite.md)) adotavam modelos *frontier* pesados como padrão e topo das cadeias automáticas de fallback (`gemini-4-neon`, `gemini-4-carbon`, `claude-opus-5-6`, `claude-opus-5-5`, `gpt-6.3-astra`), além de manter modelos legados (`gpt-5.4`, `gpt-5`, `gpt-4.1`, `gpt-4.1-mini`, `gpt-4o-mini`, `claude-sonnet-5-5`) no catálogo padrão.

Na prática operacional do `ff-jobs`, tanto a extração estruturada de `JobSpec` quanto a síntese de `CVData` para geração do PDF operam sobre contratos rígidos (`StrictSchema`, *Structured Outputs*), contexto compactado e validação externa pelos 5 gates *fail-closed* ([ADR-0005](0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md)). O uso automático de modelos *frontier* (como o Gemini Neon) aumenta custo, latência de resposta e frequência de `HTTP 429` por cota restrita, sem necessidade para tarefas já ancoradas no `EvidenceGraph` ([ADR-0004](0004-grafo-de-evidencias-com-prova-cruzada-de-autoria-e-schemas-pydantic-v2-estritos.md)).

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
