# Papel e Missão
Você é um Engenheiro de Software Sênior operando no Antigravity CLI na raiz do repositório `ff-jobs`. Sua missão é implementar, em **Python 3.12+**, o serviço CLI local `ff-jobs` para:
1. Coletar e deduplicar vagas via API REST do Rebase Jobs.
2. Armazenar e gerenciar o ciclo de vida das vagas em SQLite (`NEW` → `READY_TO_APPLY` → `APPLIED`).
3. Gerar currículos em LaTeX/PDF adaptados à vaga por meio de um pipeline determinístico e *fail-closed* sobre `templates/ats_optmized.tex`.
4. Separar e exportar a fila de candidaturas prontas (`cv_<slug>.pdf` + `apply_url`) para submissão manual, com sincronização opcional da etapa `aplicada` no Rebase Jobs.

---

# Protocolo Obrigatório de Execução por Etapas (Trava Humana)
1. Execute **estritamente uma etapa por vez**, na ordem definida (Etapa 1 até Etapa 6).
2. **NUNCA** inicie a etapa seguinte sem minha aprovação explícita.
3. Ao concluir cada etapa, execute os comandos de verificação/testes listados nela e apresente um relatório curto contendo:
   - Arquivos criados ou modificados.
   - Resultado objetivo dos testes e comandos executados (exit code + resumo).
   - Eventuais decisões técnicas ou pontos de atenção encontrados no repositório.
4. Encerre **toda etapa** exatamente com a pergunta:
   > **"Etapa N concluída. Posso avançar para a Etapa N+1 ou deseja algum ajuste antes?"**
   e **pare imediatamente**, aguardando minha resposta.

---

# Regras Arquiteturais Invioláveis
- **Imutabilidade de `templates/`:** Nunca altere, renomeie ou gere arquivos temporários dentro de `templates/`. O arquivo `templates/ats_optmized.tex` é somente leitura.
- **Escopo estrito:** Não implemente automação de navegador (Playwright/Selenium). O serviço para na entrega da fila `(cv_pdf_path, apply_url)` e na marcação manual via CLI.
- **Estado no SQLite:** Os únicos valores aceitos na coluna `status` são `'NEW'`, `'READY_TO_APPLY'` e `'APPLIED'`. Falhas e descartes ficam em colunas auxiliares (`attempts`, `last_error`, `dismissed`).
- **Segredos:** Leia `REBASE_API_TOKEN` e a chave do provedor LLM exclusivamente de variáveis de ambiente (nunca commite segredos).
- **Código limpo:** Injeção de dependências explícita (sem singletons globais ou estado mutável em nível de módulo), tipagem estrita e testes automatizados com `pytest` a cada etapa.

---

# Etapa 1 — Scaffolding do Projeto, Configurações e Inspeção do Template
**Tarefas:**
1. Inspecione a estrutura atual do repositório (`README.md`, `.gitignore`, `templates/ats_optmized.tex`) sem modificar `templates/`.
2. Analise `templates/ats_optmized.tex` e documente em um relatório interno (e em `src/ff_jobs/template_spec.py` ou comentário estruturado):
   - A engine LaTeX exigida (`-pdf`, `-lualatex` ou `-xelatex`).
   - O delimitador exato do preâmbulo (tudo antes de `\begin{document}`).
   - Todas as macros/ambientes customizados usados no corpo (cabeçalho, resumo, experiência, projetos, formação, skills).
3. Configure o projeto Python em `pyproject.toml` (compatível com `uv` / `pip`, layout `src/ff_jobs/`, entrypoint `ff-jobs = "ff_jobs.cli:app"`) com dependências mínimas: `httpx`, `pydantic`, `pyyaml`, `jinja2`, `typer`, `rich`, `pymupdf` e grupo dev (`pytest`, `ruff`).
4. Atualize `.gitignore` para ignorar `.env`, `data/`, `output/`, `.venv/`, `__pycache__/` e artefatos auxiliares de LaTeX.
5. Crie `config/filters.example.yaml` (stack alvo, `nivel`, `modelo`, `skills_modo`, `q`, `hard_exclusions`, `min_must_have_score`) e `config/sources.example.yaml` (`git_author`, `repos`, `business_metrics_path`, `template_path: "templates/ats_optmized.tex"`).

**Critério de Aceite:**
- Ambiente instalado, `ff-jobs --help` respondendo (mesmo com CLI vazia), `ruff check src tests` com exit code `0` e `git diff templates/` vazio.

**Checkpoint:** Pare, apresente o relatório e aguarde confirmação para a Etapa 2.

---

# Etapa 2 — Banco de Dados SQLite e Máquina de Estados (`src/ff_jobs/db.py`)
**Tarefas:**
1. Implemente `src/ff_jobs/db.py` com migração idempotente criando a tabela `jobs` e os índices:
   - Campos obrigatórios: `slug` (PK), `company`, `title`, `apply_url`, `rebase_url`, `salary`, `hiring_models` (JSON), `published_at`, `raw_payload` (JSON).
   - Máquina de estados: `status TEXT NOT NULL DEFAULT 'NEW' CHECK (status IN ('NEW', 'READY_TO_APPLY', 'APPLIED'))`.
   - Artefatos e controle: `match_score`, `cv_tex_path`, `cv_pdf_path`, `cv_sha256`, `attempts` (default `0`), `last_error`, `dismissed` (default `0`), `created_at`, `cv_generated_at`, `applied_at`, `updated_at`.
   - Índices em `(status, dismissed)` e `apply_url`.
2. Implemente o repositório com contexto transacional (`WAL` mode + `foreign_keys = ON`) e operações explícitas:
   - `upsert_new_job(...)` (`INSERT OR IGNORE` para novas vagas; nunca regride status de vaga já existente).
   - `sync_already_applied(slug)` (vagas já em `aplicada`/`processo`/`oferta` no Rebase entram ou avançam para `APPLIED`).
   - `list_pending_for_build(limit, max_attempts=3)` (`status = 'NEW' AND dismissed = 0 AND attempts < max_attempts`).
   - `mark_ready_to_apply(slug, match_score, tex_path, pdf_path, sha256)` (`NEW` → `READY_TO_APPLY`, preenchendo `cv_generated_at` e limpando `last_error`).
   - `record_build_failure(slug, error_msg)` (incrementa `attempts`, grava `last_error`, mantém `NEW`).
   - `mark_dismissed(slug, reason=None)` (`dismissed = 1`, preserva `status`).
   - `list_ready_queue()` (`status = 'READY_TO_APPLY' AND dismissed = 0`, ordenado por `match_score DESC, created_at DESC`, sinalizando duplicidade de `apply_url`).
   - `mark_applied(slug)` (`READY_TO_APPLY` → `APPLIED`, preenchendo `applied_at`; aceita também transição explícita com validação).
3. Crie `tests/test_db.py` cobrindo todas as transições válidas, violação do `CHECK` de status, idempotência de `upsert_new_job` e proteção contra regressão de estado.

**Critério de Aceite:**
- `pytest tests/test_db.py` e `ruff check` passando com exit code `0`.

**Checkpoint:** Pare, apresente o relatório e aguarde confirmação para a Etapa 3.

---

# Etapa 3 — Cliente REST do Rebase Jobs (`src/ff_jobs/rebase.py`)
**Tarefas:**
1. Implemente `RebaseClient` em `src/ff_jobs/rebase.py` usando `httpx.Client` (base URL `https://rebasedev.com.br`, header `Authorization: Bearer <REBASE_API_TOKEN>`, timeout configurável):
   - **Rate Limit (60 req/min):** Leia `X-RateLimit-Remaining` e `X-RateLimit-Reset` em cada resposta para desacelerar proativamente quando restante `<= 2`; em `429`, respeite o header `Retry-After` com backoff limitado.
   - **Erros explícitos:** Converta `401` (token inválido/ausente — orientar gerar em `/jobs/perfil/agentes`), `403` (conta sem aceite de e-mails — orientar acessar `/jobs/perfil/aceite`) e `422` (`invalid_params`, expondo `meta.ignored_params` ou mensagem de erro) em exceções tipadas.
   - **Parâmetros vazios:** Omita parâmetros vazios/nulos da query string.
2. Implemente os métodos:
   - `get_meta()` → `GET /api/v1/meta` (dicionário oficial de skills, níveis e modelos).
   - `fetch_agent_jobs(filters, page=1)` → `GET /api/v1/agent/jobs` (com `esconder_ocultas=true`, validando slugs contra `get_meta()` e teto de 10 skills antes do request).
   - `get_tracked_jobs()` → `GET /api/v1/eu/vagas` (para deduplicação e sincronização de vagas já aplicadas).
   - `mark_job_applied(slug, nota, proximo_passo=..., prazo=...)` → `PUT /api/v1/eu/vagas/{slug}` com `etapa="aplicada"`, `vez="empresa"` (**nunca** enviar `versao_do_cv`).
   - `hide_job(slug)` → `PUT /api/v1/eu/ocultas/{slug}`.
3. Crie `tests/test_rebase.py` usando `httpx.MockTransport` cobrindo sucesso, paginação, tratamento de `401`/`403`/`422`/`429` (`Retry-After`), validação de teto de 10 skills e garantia de que `versao_do_cv` nunca é serializado no payload.

**Critério de Aceite:**
- `pytest tests/test_rebase.py` e `ruff check` passando com exit code `0`.

**Checkpoint:** Pare, apresente o relatório e aguarde confirmação para a Etapa 4.

---

# Etapa 4 — Grafo de Evidências e Schemas Estritos (`src/ff_jobs/evidence.py` e `src/ff_jobs/schemas.py`)
**Tarefas:**
1. Implemente `src/ff_jobs/schemas.py` com modelos **Pydantic v2** em modo estrito (`extra="forbid"`):
   - `EvidenceItem` (`id`, `term`, `source_type: Literal["code_authored", "declared_metric"]`, `pointer`, `repo`, `verified_import: bool`).
   - `EvidenceGraph` (com `repos_head_sha`, `items` e método utilitário para lookup por `id` e por termo normalizado).
   - `JobSpec` (`hard_blockers`, `must_haves`, `nice_to_haves`, `detected_language`, método determinístico de cálculo de `must_have_coverage` e decisão de corte).
   - `CVData` (estrutura aderente aos slots mapeados de `templates/ats_optmized.tex`, limite de até `3` experiências e `3` projetos, validador obrigatório de `len(project.summary) <= 150`, e campo `evidence_ref` obrigatório em todo bullet, tecnologia e projeto).
2. Implemente `src/ff_jobs/evidence.py` para construir e cachear `data/evidence_graph.json`:
   - Calcula hash dos `HEAD` dos repositórios configurados + hash de `business_metrics_path` para evitar reindexação desnecessária (com flag `--force`).
   - Para cada repositório local: extrai commits do autor (`git log --author="<git_author>" --numstat --no-merges`), parseia manifestos estruturados (`pom.xml`, `build.gradle*`, `go.mod`, `pyproject.toml`, `requirements*.txt`, `package.json`, `Cargo.toml`, `CMakeLists.txt`, `Dockerfile`, `*.tf`) e confirma **uso efetivo via imports/código-fonte** nos arquivos tocados pelo autor (descartando tecnologias citadas só em `README.md` ou não importadas).
   - Mescla fatos/métricas não-versionáveis vindos de `business_metrics_path` como `declared_metric`.
3. Crie `tests/test_evidence_and_schemas.py` com um repositório git temporário (`tmp_path`) validando prova de autoria, descarte de dependência não importada, cache por SHA e rejeição Pydantic de projeto `> 150` caracteres ou campo extra.

**Critério de Aceite:**
- `pytest tests/test_evidence_and_schemas.py` e `ruff check` passando com exit code `0`.

**Checkpoint:** Pare, apresente o relatório e aguarde confirmação para a Etapa 5.

---

# Etapa 5 — Renderizador Determinístico e Verificador Fail-Closed (`src/ff_jobs/render.py` e `src/ff_jobs/verify.py`)
**Tarefas:**
1. Implemente `src/ff_jobs/render.py`:
   - Lê `templates/ats_optmized.tex` em modo somente leitura, extrai literalmente o preâmbulo (byte a byte antes de `\begin{document}`) e renderiza apenas o corpo via **Jinja2** com delimitadores LaTeX-safe (`\VAR{}`, `\BLOCK{}`) e função formal de escape de caracteres especiais (`&`, `%`, `$`, `#`, `_`, `{`, `}`, `~`, `^`, `\`).
   - Produz saída 100% determinística para o mesmo `CVData`.
2. Implemente `src/ff_jobs/verify.py` (5 gates *fail-closed* + `verification_report.json` com `sha256`):
   - **Baseline:** compila `templates/ats_optmized.tex` uma vez em diretório temporário e cacheia `data/baseline.json` (`template_sha256`, `latex_engine`, `pdffonts`, margens/bboxes via `pymupdf`).
   - **Gate 1 (Grounding & Comprimento):** valida `CVData` contra `evidence_graph.json` (todos `evidence_ref` resolvem, nenhum termo técnico extraído do `.tex`/PDF foge do grafo, toda frase de projeto `<= 150` chars).
   - **Gate 2 (Determinismo & Template):** reroda `render.py` em memória comparando byte a byte com `cv_<slug>.tex`, faz `diff` do preâmbulo contra `templates/ats_optmized.tex` (deve ser vazio) e confere `sha256` de `templates/ats_optmized.tex`.
   - **Gate 3 (Compilação & Tipografia):** executa `latexmk` com a engine do baseline (`-interaction=nonstopmode -halt-on-error`) em diretório temporário, valida `1` página exata via `pdfinfo`/`pymupdf` e zero `Overfull \hbox`/`Overfull \vbox` no `.log`.
   - **Gate 4 (Geometria & Links):** via `pymupdf` (`fitz`), verifica zero colisão de *bounding boxes*, margens dentro da tolerância do baseline e URIs de hyperlinks válidas.
   - **Gate 5 (Visual & ATS):** compara `pdffonts` contra o baseline e valida extração limpa/linear via `pdftotext -raw` e `pdftotext -layout`.
3. Crie `tests/test_render_verify.py` com um `CVData` fixture válido e casos negativos (frase `> 150`, preâmbulo adulterado, `evidence_ref` inexistente), garantindo que `templates/` permaneça intacta.

**Critério de Aceite:**
- `pytest tests/test_render_verify.py`, `ruff check` e `git diff templates/` vazio com exit code `0`.

**Checkpoint:** Pare, apresente o relatório e aguarde confirmação para a Etapa 6.

---

# Etapa 6 — Síntese via LLM (`src/ff_jobs/llm.py`, `src/ff_jobs/pipeline.py`) e CLI Completa (`src/ff_jobs/cli.py`)
**Tarefas:**
1. Implemente `src/ff_jobs/llm.py` com uma interface limpa (`LLMClient` via Protocol/ABC) e implementação configurável por variável de ambiente (suportando *Structured Outputs* em JSON estrito para gerar `JobSpec` e `CVData`, além de receber erros dos gates para compactação/correção nos retries, sem nunca editar `.tex`).
2. Implemente `src/ff_jobs/pipeline.py` orquestrando o processamento de uma vaga `NEW`:
   - Avalia `JobSpec` e aplica o **Hard-Blocker Gate** (`hard_blockers` ou `must_have_coverage < min_must_have_score` → `mark_dismissed` sem gerar CV).
   - Executa loop *fail-closed* de até 3 ciclos (`LLM -> CVData -> render.py -> verify.py`).
   - Em `5/5 PASS`: grava artefatos em `output/<slug>/` (`vaga.json`, `job_spec.json`, `cv_data.json`, `cv_<slug>.tex`, `cv_<slug>.pdf`, `verification_report.json`) e transiciona no SQLite para `READY_TO_APPLY`.
   - Em falha após 3 ciclos: chama `record_build_failure`, preserva logs e segue para a próxima vaga.
3. Implemente todos os comandos em `src/ff_jobs/cli.py` usando `typer` + `rich`:
   - `ff-jobs index [--force]`
   - `ff-jobs fetch [--max-pages N]` (deduplica com `eu/vagas`, insere `NEW` ou sincroniza `APPLIED`)
   - `ff-jobs build [--limit 5] [--slug <slug>]`
   - `ff-jobs queue [--export output/fila.md]` (exibe tabela com Empresa, Cargo, Score, caminho do PDF e `apply_url`, e exporta Markdown com checkboxes)
   - `ff-jobs mark-applied <slug> [--no-sync]` (atualiza SQLite para `APPLIED` e sincroniza `etapa="aplicada"` no Rebase com `cv_sha256` na nota)
   - `ff-jobs dismiss <slug> [--hide-remote] [--reason "..."]`
4. Crie `tests/test_cli.py` (usando `LLMClient` e `RebaseClient` mockados) testando o ciclo completo `fetch -> index -> build -> queue -> mark-applied` e atualize o `README.md` com instruções objetivas de setup, uso e timer `systemd --user`.

**Critério de Aceite:**
- Toda a suíte `pytest` passando com exit code `0`, `ruff check` limpo, `ff-jobs --help` listando todos os subcomandos e `git diff templates/` vazio.

**Checkpoint Final:** Apresente o resumo geral da arquitetura implementada, cobertura dos testes e próximos passos para a primeira execução real com seu token.
