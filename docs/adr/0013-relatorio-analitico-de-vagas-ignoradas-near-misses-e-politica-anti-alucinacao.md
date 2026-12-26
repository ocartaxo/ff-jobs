# ADR-0013: Relatório Analítico de Vagas Ignoradas, Near-Misses e Política Anti-Alucinação

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Com a auditoria estruturada de descartes em SQLite ([ADR-0012](0012-auditoria-estruturada-de-descartes-e-diagnostico-do-cutoff-em-sqlite.md)), passou a ser possível diagnosticar de forma objetiva *por que* vagas estão sendo ignoradas pelo pipeline. Sem um agregador dedicado, o operador precisaria inspecionar `jobs.db` manualmente com SQL para distinguir reprovações de perfil (`cutoff`), falhas técnicas (`build_exhausted`), descartes humanos (`manual`), vagas encerradas remotamente (`remote`) e registros legados.

Além disso, um ranking ingênuo de `must_haves` ausentes criaria um risco oposto à filosofia do projeto ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md)): induzir o usuário a adicionar tecnologias não comprovadas ao currículo apenas para passar no corte. O relatório precisa explicitar a diferença entre **gap potencial de indexação/sinônimo** e **gap real de portfólio**, reutilizando o padrão determinístico já adotado em `src/ff_jobs/metrics.py` ([ADR-0008](0008-rastreador-de-candidaturas-por-email-event-sourcing-e-classificacao-hibrida.md)).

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
   - **Near-misses com guarda IEEE-754**: filtra vagas `cutoff/low_coverage` com `gap = round(min_score - coverage, 6)` dentro de `0.0 < gap <= near_miss_delta` (evitando falso negativo em `0.60 - 0.45 == 0.15000000000000002`), exibindo os `must_haves` faltantes e a faixa salarial mensal já extraída ([ADR-0010](0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md)).
   - Exportadores determinísticos `format_rejected_report_markdown`, `format_rejected_report_json` e `export_rejected_report`.

3. **Superfície CLI (`src/ff_jobs/cli.py`):**
   - Exposto `ff-jobs rejected [--source ...] [--reason ...] [--since-days N] [--near-miss-delta 0.15] [--limit 20] [--export arquivo.md|.json] [--json]` ([ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)), com tabelas Rich, `escape_markup` e carregamento gracioso caso `evidence_graph.json` ou `sources.yaml` não existam.

## Alternativas Consideradas
- **Usar um LLM para resumir motivos de rejeição**: descartada por adicionar custo, latência, não determinismo e risco de sugerir competências não comprovadas.
- **Ignorar registros legados sem `cutoff_details_json`**: descartada porque esconderia todo o histórico acumulado antes da [ADR-0012](0012-auditoria-estruturada-de-descartes-e-diagnostico-do-cutoff-em-sqlite.md).
- **Reutilizar `ff-jobs stats`**: descartada para manter `stats` focado exclusivamente no funil pós-candidatura (`application_key`), separando claramente triagem local pré-candidatura de respostas de recrutamento.

## Consequências

### Positivas
- **Calibração baseada em dados reais**: expõe rapidamente *near-misses* e termos recorrentes ausentes com contexto salarial para priorizar indexação e leitura.
- **Preservação rigorosa da política anti-alucinação**: todo relatório destaca explícita e textualmente a diferença entre gap de indexação/sinônimo e gap real de competência.
- **Reprodutibilidade offline**: exportações `.md` e `.json` são byte-a-byte determinísticas para o mesmo banco e `clock`.

### Negativas / Trade-offs
- **Heurística finita de termos CLI/práticas**: `_CLI_OR_PRACTICE_GAPS` e `_GENERIC_TESTING_TERMS` precisam de manutenção incremental caso novas práticas sem `import` estático se tornem frequentes.
- **Inferência parcial em legados**: registros legados sem `cutoff_details_json` dependem do formato textual gravado anteriormente em `last_error` (e podem conter apenas os 8 primeiros itens de `matched`/`missing`).
