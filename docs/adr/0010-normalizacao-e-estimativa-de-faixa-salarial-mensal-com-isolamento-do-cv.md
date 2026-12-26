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
