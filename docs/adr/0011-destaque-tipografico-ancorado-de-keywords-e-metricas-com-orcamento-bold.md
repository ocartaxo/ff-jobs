# ADR-0011: Destaque Tipográfico Ancorado de Keywords e Métricas com Orçamento Bold

- **Status**: Aceito
- **Data**: 2026-12-26

## Contexto
Currículos ATS em página única precisam facilitar leitura dinâmica (*scanning*) por recrutadores humanos sem violar o determinismo do renderizador nem a integridade factual do grafo de evidências ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md), [ADR-0005](0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md)). No estado anterior, o destaque via `\textbf{...}` dependia apenas dos arrays `highlights` retornados pelo LLM — o que causava dois problemas opostos: blocos sem negrito em métricas relevantes ou excesso de `NotoSans-Bold` poluindo a leitura e ameaçando o limite de 1 página A4.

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
