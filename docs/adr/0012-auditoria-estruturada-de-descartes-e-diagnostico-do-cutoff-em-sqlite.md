# ADR-0012: Auditoria Estruturada de Descartes e Diagnóstico do Cutoff em SQLite

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Na arquitetura anterior ([ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md), [ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)), vagas barradas no Hard-Blocker Gate (`evaluate_cutoff`), descartadas manualmente via `ff-jobs dismiss`, encerradas remotamente no catálogo Rebase ou esgotadas após `3` tentativas de build compartilhavam apenas os campos `dismissed`, `attempts` e o texto livre `last_error`. Além disso, quando `approved=False`, o `pipeline.py` não persistia `job_spec` nem o detalhamento estruturado do corte em `data/jobs.db`.

Essa perda de estrutura impedia duas evoluções essenciais sem gastar novos *tokens* de LLM: (1) gerar relatórios analíticos exatos separando reprovações de perfil, falhas técnicas de build e descartes humanos; e (2) reavaliar localmente vagas barradas no corte após atualizar o `EvidenceGraph` ou `config/filters.yaml`. Qualquer extensão também precisava preservar o `CHECK` estrito de `jobs.status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')` e manter compatibilidade com bancos legados e *rollback*, seguindo o padrão ortogonal estabelecido em [ADR-0009](0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatorio-e-sqlite.md) e [ADR-0010](0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md).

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
- **Adicionar valores como `'DISMISSED'` ou `'EXHAUSTED'` em `jobs.status`**: descartada por violar a invariante de [ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md) (`status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')`) e quebrar migrações e *rollbacks*.
- **Continuar inferindo motivos exclusivamente por regex sobre `last_error`**: descartada por ser frágil diante de múltiplos motivos simultâneos e não preservar o `JobSpec` necessário para reavaliação determinística local.
- **Marcar `dismissed=1` ao atingir `max_attempts=3`**: descartada para manter separação semântica clara entre vagas descartadas e vagas pendentes tecnicamente esgotadas, evitando regressão em `list_pending_for_build` e testes legados.

## Consequências

### Positivas
- **Auditabilidade completa do corte**: toda decisão de triagem preserva o `JobSpec` exato e os critérios avaliados (`matched`/`missing`, blockers/exclusions e `min_must_have_score` vigente).
- **Migração segura sobre snapshots legados**: validado sobre cópia do `data/jobs.db` real (pré-ciclo anterior) com `PRAGMA integrity_check == ok` e preservação integral de registros legados descartados.
- **Fundação limpa para analytics e reavaliação local**: viabiliza [ADR-0013](0013-relatorio-analitico-de-vagas-ignoradas-near-misses-e-politica-anti-alucinacao.md) e [ADR-0014](0014-reavaliacao-local-deterministica-do-cutoff-e-protecao-de-decisao-humana.md) com zero custo de LLM.

### Negativas / Trade-offs
- **Aumento no tamanho por linha em `jobs`**: `job_spec_json` e `cutoff_details_json` adicionam payloads JSON textuais na tabela principal (pequenos e limitados por vaga).
- **Registros legados permanecem sem `job_spec_json`**: vagas descartadas antes desta mudança não ganham retroativamente `JobSpec`, exigindo tratamento explícito como legadas nos consumidores.
