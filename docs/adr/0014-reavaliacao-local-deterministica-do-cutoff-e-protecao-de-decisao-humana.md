# ADR-0014: Reavaliação Local Determinística do Cutoff e Proteção de Decisão Humana

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Quando o candidato indexa um novo repositório autoral, declara uma métrica/ferramenta CLI comprovada em `config/business_metrics.yaml` ou ajusta `min_must_have_score` em `config/filters.yaml`, vagas anteriormente barradas no Hard-Blocker Gate ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md), [ADR-0012](0012-auditoria-estruturada-de-descartes-e-diagnostico-do-cutoff-em-sqlite.md)) e identificadas em `ff-jobs rejected` ([ADR-0013](0013-relatorio-analitico-de-vagas-ignoradas-near-misses-e-politica-anti-alucinacao.md)) podem passar a atender ao corte. Reexecutar `extract_job_spec` via LLM ou recolher vagas na API Rebase apenas para testar o novo corte desperdiçaria cota e tempo.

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
   - Exposto `ff-jobs reevaluate [--dry-run] [--apply] [--retry-failed] [--since-days N] [--slug ...] [--filters-config ...] [--evidence-path ...] [--db-path ...]` ([ADR-0006](0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)).
   - Opera em **`--dry-run` por padrão** (exibe tabela Rich sem mutar `jobs.db`); rejeita `--dry-run` combinado com `--apply` com código de saída `1`; nunca instancia `llm_factory` nem `rebase_factory`.

## Alternativas Consideradas
- **Reexecutar `extract_job_spec` ao reavaliar vagas descartadas**: descartada por violar o requisito de 0 chamadas HTTP e 0 tokens e introduzir não determinismo na calibração.
- **Permitir que `reevaluate --apply` reative vagas sem `dismiss_source` (legadas) inferindo por texto**: descartada porque vagas legadas não possuem `job_spec_json` completo e poderiam conter descartes manuais disfarçados.
- **Usar o mesmo comando sem flag separada para resetar `attempts` de `build_exhausted`**: descartada para evitar que uma calibração de perfil reenfileire automaticamente falhas técnicas recorrentes de compilação/schema.

## Consequências

### Positivas
- **Ciclo completo de calibração instantâneo e gratuito**: validado no teste E2E `index -> build (cutoff) -> rejected -> index (Go) -> reevaluate --dry-run -> reevaluate --apply -> build (5/5 PASS em READY_TO_APPLY)` sobre snapshot legado real de `data/jobs.db`, preservando rastreamento de modelo ([ADR-0009](0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatorio-e-sqlite.md)), faixa salarial ([ADR-0010](0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md)) e orçamento bold ([ADR-0011](0011-destaque-tipografico-ancorado-de-keywords-e-metricas-com-orcamento-bold.md)).
- **Garantia mecânica de decisão humana**: nem bugs de CLI nem chamadas diretas ao repositório conseguem reativar `manual`, `remote`, `READY_TO_APPLY` ou `APPLIED`.
- **Reversibilidade comprovada**: o merge `--no-ff` da Fase 3 foi revertido com `git revert -m 1` em worktree isolado mantendo Fase 1, Fase 2 e o schema SQLite íntegros.

### Negativas / Trade-offs
- **Vagas legadas sem `job_spec_json` exigem decisão manual**: se o usuário desejar reavaliá-las, precisa reabrir explicitamente via `reopen_dismissed` ou reexecutar `build`.
- **Mudanças semânticas na extração do anúncio não são refletidas**: como o `JobSpec` persistido é reutilizado sem chamar LLM, alterações de *prompt* de extração só valem para novas vagas ou rebuilds explícitos.
