# ADR-0004: Grafo de Evidências com Prova Cruzada de Autoria e Schemas Pydantic v2 Estritos

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Com a especificação dos *slots* do template definida no [ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md), a persistência de vagas no [ADR-0002](0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md) e a ingestão via API no [ADR-0003](0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md), o pipeline precisava impedir alucinações tecnológicas na geração de currículos e aplicar um corte objetivo de aderência antes da síntese textual (Etapa 4 / commit `ce136f2` e normalizações de autor/caminho em `19027fa`). Quatro problemas técnicos motivaram esta etapa:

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
