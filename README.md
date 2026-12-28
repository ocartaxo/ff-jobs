<div align="center">

<!-- TODO: adicione o logo oficial em docs/assets/logo.png (sugerido: 200x200px PNG/SVG ou banner 1200x300px) -->

# FF-Jobs — Triagem Determinística e Currículos LaTeX/PDF Fail-Closed

[![Versão](https://img.shields.io/badge/version-0.2.0-1E3A5F)](pyproject.toml)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![LaTeX Engine](https://img.shields.io/badge/engine-LuaLaTeX-008080?logo=latex&logoColor=white)](templates/ats_optmized.tex)
[![SQLite](https://img.shields.io/badge/state-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)](src/ff_jobs/db.py)
[![Testes](https://img.shields.io/badge/pytest-107%20passed-2EA043?logo=pytest&logoColor=white)](tests/)
[![Ruff](https://img.shields.io/badge/code%20style-ruff-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![Licença](https://img.shields.io/badge/license-MIT-4B5563)](LICENSE)

</div>

O **FF-Jobs** (`ff-jobs`) é um serviço CLI local escrito em **Python 3.12+** que automatiza a descoberta, deduplicação e triagem técnica de vagas via API REST v1 do **Rebase Jobs** e gera currículos de página única em **LaTeX/PDF** sobre um template imutável (`templates/ats_optmized.tex`). O projeto elimina dois problemas recorrentes em automações de carreira: a fragilidade de *scrapers*/automação de navegador e a alucinação de competências técnicas por LLMs, combinando **Typer + Rich**, **Pydantic v2** estrito, **httpx**, **Jinja2**, **SQLite em modo WAL**, **LuaLaTeX (TeX Live)** e inspeção binária de PDF via **PyMuPDF + Poppler**.

De ponta a ponta, o pipeline constrói um grafo local de evidências (`data/evidence_graph.json`) comprovando autoria real de código (`git log --author` $\cap$ manifestos de pacotes $\cap$ imports efetivos via AST/parsers), coleta vagas respeitando a cota de `60 req/min` com *throttling* proativo, aplica um **Hard-Blocker Gate** aritmético antes de gastar *tokens* de geração e sintetiza dados estruturados (`CVData`) usando **Google Gemini** (Helium / Hydrogen / 3.8 Flash com cadeia de *fallback* automático), **Anthropic Claude** (Sonnet 5.6 / Haiku 5.5), **Ollama** (local ou *cloud* particular) ou provedores compatíveis com **OpenAI** (série GPT-6: `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`). Cada documento passa por um verificador externo *fail-closed* de **5 gates** (com até `3` ciclos de autocorreção guiada por diagnóstico) e só então ingressa na fila `READY_TO_APPLY` com checklist Markdown e sincronização bidirecional de candidatura — **sem utilizar Playwright ou Selenium**.

---

## Sumário

1. [✨ Diferenciais Arquiteturais e Principais Funcionalidades](#1--diferenciais-arquiteturais-e-principais-funcionalidades)
2. [📐 Arquitetura e Fluxo de Execução](#2--arquitetura-e-fluxo-de-execução)
3. [🔌 Superfície da CLI, Integrações HTTP e Gates](#3--superfície-da-cli-integrações-http-e-gates)
4. [📁 Estrutura de Diretórios e Responsabilidades](#4--estrutura-de-diretórios-e-responsabilidades)
5. [📦 Pré-requisitos, Build, Testes e Execução](#5--pré-requisitos-build-testes-e-execução)
6. [🔧 Configuração (Arquivos YAML, Variáveis de Ambiente e CLI)](#6--configuração-arquivos-yaml-variáveis-de-ambiente-e-cli)
7. [🚀 Guia Prático Reproduzível Ponta a Ponta](#7--guia-prático-reproduzível-ponta-a-ponta)
8. [📊 Auditoria, Qualidade e Verificação Fail-Closed](#8--auditoria-qualidade-e-verificação-fail-closed)
9. [⏰ Automação e Agendamento Local com Systemd](#9--automação-e-agendamento-local-com-systemd)
10. [🧭 Fronteiras Atuais e Evoluções Futuras](#10--fronteiras-atuais-e-evoluções-futuras)
11. [📚 Documentação Adicional, ADRs e Licença](#11--documentação-adicional-adrs-e-licença)

---

## 1. ✨ Diferenciais Arquiteturais e Principais Funcionalidades

* **Imutabilidade Criptográfica do Template (`template_spec.py`, `render.py`)**: `templates/ats_optmized.tex` é tratado como ativo estritamente somente-leitura (`write_cv_tex` e `verify_cv` abortam com `ValueError` qualquer tentativa de escrita em `templates/`). O preâmbulo é particionado byte a byte antes de `\begin{document}` preservando o invariante `preamble + body == tex_source`, enquanto o corpo é renderizado via **Jinja2** com delimitadores LaTeX-safe (`\VAR{...}`, `\BLOCK{...}`, `\#{...}`), escape formal em passagem única dos 10 caracteres especiais do TeX (`\`, `&`, `%`, `$`, `#`, `_`, `{`, `}`, `~`, `^`) e sanitização estrutural de URLs (`http`, `https`, `mailto`). Para contornar o conflito `\portuguesedate` do pacote `babel` no TeX Live 2023 sem tocar um único byte do template, `verify.py` injeta um *hook* em tempo de compilação via `latexmk -usepretex -pretex=...`.
* **Grafo de Evidências com Prova Cruzada de Autoria (`evidence.py`)**: uma tecnologia só ingressa como `source_type="code_authored"` (`verified_import=True`) quando satisfaz simultaneamente três provas: (1) arquivo tocado pelo candidato com linhas adicionadas (`added > 0`) em `git log --fixed-strings --author=... --numstat --no-merges` (decompondo `Nome <email>` e variantes ASCII sem acento via normalização Unicode `NFKD`, ignorando prosa `.md`/`.rst`/`.adoc`), (2) dependência declarada em manifesto estruturado (`pyproject.toml`, `requirements*.txt`, `package.json`, `go.mod`, `Cargo.toml`, `pom.xml`, `build.gradle*`, `CMakeLists.txt`) ou infraestrutura autoral (`Dockerfile`, `*.tf`), e (3) importação real com linha rastreável via `ast.parse` (Python) ou extratores dedicados (JS/TS, Go, JVM, Rust e `#include` C/C++). O cache `data/evidence_graph.json` é invalidado automaticamente pela tripla `(repos_head_sha, metrics_sha256, git_author)`.
* **Hard-Blocker Gate Aritmético Pré-Síntese (`schemas.py`, `pipeline.py`)**: após extrair `JobSpec`, `evaluate_cutoff` executa em complexidade $O((M + K) \cdot N)$ (para $M$ `must_haves`, $K$ `nice_to_haves` e $N$ itens no `EvidenceGraph`), verificando `hard_blockers`, varredura textual de `hard_exclusions` e cobertura mínima `must_have_coverage >= min_must_have_score` (padrão `0.60`), além de calcular o `weighted_match_score` (peso `2` para `must_haves` e `1` para `nice_to_haves`). Vagas reprovadas são marcadas com `dismissed = 1` em `0` ciclos de build, economizando *tokens* de síntese e compilações LaTeX.
* **Síntese Multi-Provedor via HTTP Puro sem Manipulação de `.tex` (`llm.py`)**: o LLM jamais emite comandos LaTeX; `StructuredHTTPLLMClient` opera diretamente sobre `httpx.Client` (`temperature = 0.0`, sem SDKs proprietários) compilando schemas Pydantic v2 (`extra="forbid"`, `frozen=True`) para *Structured Outputs* da OpenAI (`to_strict_json_schema`) ou JSON Schema com `$defs` resolvidos *inline* para Gemini e Ollama (`to_gemini_json_schema`). Inclui compactação de contexto (`_compact_job_payload`, `_compact_evidence_items`), filtragem de blocos de raciocínio (`"thought": true` no Gemini e `<think>...</think>` no Ollama), normalização de `0.0.0.0` $\to$ `127.0.0.1` para `OLLAMA_HOST` e cadeias automáticas de *fallback* enxutas no Gemini (`gemini-helium` $\to$ `gemini-4-hydrogen` $\to$ `gemini-3.8-flash` $\to$ `gemini-3.5-flash-lite` $\to$ `gemma-4-31b-it` $\to$ `gemma-4-26b-a4b-it`), Claude (`claude-sonnet-5-6` $\to$ `claude-haiku-5-5`) e OpenAI (`gpt-6.2-sol` $\to$ `gpt-6.1-terra` $\to$ `gpt-6-luna`) com detecção imediata de cota zero (`limit: 0`, `PerDay`).
* **Verificador Único Fail-Closed de 5 Gates e Promoção Atômica (`verify.py`)**: valida aterramento factual (resolução de 100% dos `evidence_ref` + varredura de `68` padrões canônicos em `_SCAN_TECH_PATTERNS` sobre `.tex` e PDF + `len(project.summary) <= 150`), determinismo byte-exato, compilação LuaLaTeX isolada em `tempfile.TemporaryDirectory` (`1` página exata e `0` `Overfull \[hv]box`), geometria física (margens dentro da tolerância de `4.5pt` do `data/baseline.json`, colisão de *bounding boxes* de palavras em $O(W^2)$ e integridade de anotações de hyperlink) e compatibilidade ATS (`pdffonts` `Noto Sans` + leitura monotônica em `pdftotext -raw` e `-layout`). O PDF só é promovido para `output/<slug>/cv_<slug>.pdf` quando atinge **5/5 PASS**.
* **Rastreamento de Modelo LLM Efetivo em Fallback (`llm.py`, `pipeline.py`, `verify.py`, `db.py`)**: preserva `requested_model` imutável e registra `LLMCallMetadata` por etapa (`extract_job_spec` e `synthesize_cv`) indicando qual modelo respondeu `200` após *fallbacks* `429`/`404`/timeout. Persiste `llm_usage` em `verification_report.json` (com `from_json_dict` retrocompatível) e colunas ortogonais `llm_provider` e `*_requested_model`/`*_actual_model` em `jobs.db`, exibindo `<req>-><act>` na tabela e telemetria Rich de `ff-jobs build`.
* **Normalização e Estimativa Salarial Mensal com Airgap do CV (`salary.py`, `schemas.py`, `db.py`)**: normaliza faixas anunciadas (anual, mensal, horária, diária) em moeda nativa ISO-4217 com filtro anti-benefício e, apenas na ausência de salário anunciado, estima faixa calibrada por país, senioridade, contrato (PJ vs. CLT) e especialidade. Mantém *airgap* estrito fora de `CVData`, prompts de `synthesize_cv`, `.tex` e PDF; persiste apenas em `job_spec.json` e colunas `salary_*` do SQLite e exibe em `build`, `queue` e `output/fila.md`.
* **Destaques Tipográficos Ancorados com Orçamento Bold (`render.py`, `pipeline.py`)**: `enrich_cv_highlights` e `render_highlighted_text` destacam métricas de impacto e keywords presentes no `EvidenceGraph` com fronteira léxica segura sem receber LaTeX do LLM, respeitando tetos explícitos (`<= 32%` por bloco, `<= 25%` na prosa global e limites de spans por resumo/bullet/projeto) para manter legibilidade e página única A4 em `NotoSans-Bold`.
* **Auditoria Estruturada de Descartes, Relatório `rejected` e Reavaliação Local (`db.py`, `rejected.py`, `reevaluate.py`)**: migração idempotente adiciona `dismiss_source`, `dismiss_reason_code`, `cutoff_details_json` e `job_spec_json` em `jobs` sem alterar o `CHECK` de `status`, preservando `build_exhausted` (`dismissed=0`, `attempts >= 3`) e protegendo decisões `manual`/`remote`. `ff-jobs rejected` agrega causas, *near-misses* (com guarda IEEE-754 e faixa salarial) e ranking de `must_haves` ausentes distinguindo *gap potencial de indexação/sinônimo* de *gap real de portfólio* (política anti-alucinação). `ff-jobs reevaluate` reexecuta `evaluate_cutoff` puramente em memória (**0 chamadas HTTP e 0 tokens**, `--dry-run` padrão, `--apply` seletivo e `--retry-failed` isolado).
* **Máquina de Estados SQLite WAL com Isolamento de Falhas Sistêmicas (`db.py`, `pipeline.py`)**: persistência local com `PRAGMA journal_mode = WAL`, `foreign_keys = ON` e `busy_timeout = 5000`. A coluna `status` aceita exclusivamente `'NEW'`, `'READY_TO_APPLY'` e `'APPLIED'` via `CHECK` SQL; retentativas (`attempts < 3`), diagnósticos (`last_error`) e descartes (`dismissed IN (0, 1)`) residem em colunas ortogonais. Falhas globais de credencial ou esgotamento de cota (`LLMConfigurationError`, `LLMQuotaExceededError`) abortam *fail-fast* sem incrementar `attempts`, preservando a fila `NEW`.
* **Cliente REST Rebase Jobs com Throttling Proativo e Proteção de Contrato (`rebase.py`)**: controla a janela de `60 req/min` desacelerando preventivamente quando `X-RateLimit-Remaining <= 2`, honra `Retry-After` (numérico ou data HTTP RFC 2822) em respostas `429` (`max_retries_429 = 3`), pré-valida até `10` *slugs* de *skills*, níveis e modelos contra o cache em memória de `GET /api/v1/meta`, sinaliza `apply_url` duplicadas na fila e remove incondicionalmente o campo proibido `versao_do_cv` na camada de serialização HTTP.

---

## 2. 📐 Arquitetura e Fluxo de Execução

```mermaid
flowchart TD
    subgraph Fontes["Fontes Primárias do Candidato"]
        Repos["Repositórios Git Locais"]
        Metrics["config/business_metrics.yaml"]
        Filters["config/filters.yaml & sources.yaml"]
        Template["templates/ats_optmized.tex (Somente-Leitura)"]
    end

    subgraph Externos["Serviços Externos (HTTP/REST)"]
        RebaseAPI["Rebase Jobs API v1 (60 req/min)"]
        LLMProviders["Provedores LLM (Gemini / Ollama / OpenAI)"]
    end

    subgraph Core["FF-Jobs CLI & Orquestração (Python 3.12+)"]
        CLI["cli.py (Typer + Rich)"]
        EvidenceBuilder["evidence.py (Git Log ∩ Manifestos ∩ AST)"]
        RebaseClient["rebase.py (Throttling & Erros Tipados)"]
        Pipeline["pipeline.py (Hard-Blocker Gate + Loop até 3 Ciclos)"]
        LLMClient["llm.py (StructuredHTTPLLMClient JSON Estrito)"]
        Renderer["render.py (Preâmbulo Byte-Exato + Jinja2 LaTeX-Safe)"]
    end

    subgraph Verifier["Verificador Fail-Closed (verify.py)"]
        G1["Gate 1: Grounding & max 150 chars"]
        G2["Gate 2: Determinismo & Diff Preâmbulo"]
        G3["Gate 3: LuaLaTeX 1 Página & 0 Overfull"]
        G4["Gate 4: Geometria, Margens & Links"]
        G5["Gate 5: Fontes Noto Sans & ATS pdftotext"]
        G2 --> G3 --> G4 --> G5 --> G1
    end

    subgraph Storage["Persistência Local & Artefatos"]
        EvidenceDB[("data/evidence_graph.json")]
        BaselineDB[("data/baseline.json")]
        JobsDB[("data/jobs.db (SQLite WAL)")]
        OutputDir[("output/{slug}/ (PDF + SHA-256)")]
    end

    Repos & Metrics --> EvidenceBuilder --> EvidenceDB
    Filters --> CLI
    CLI -->|"index / fetch / build / queue"| EvidenceBuilder & RebaseClient & Pipeline
    RebaseClient <-->|"GET meta, eu/vagas, agent/jobs / PUT"| RebaseAPI
    RebaseClient -->|"INSERT OR IGNORE / sync APPLIED"| JobsDB
    EvidenceDB & JobsDB --> Pipeline
    Pipeline <-->|"JobSpec & CVData"| LLMClient <--> LLMProviders
    Template -->|"Inspeção SHA-256"| BaselineDB
    Pipeline --> Renderer
    Template -->|"Cópia Byte a Byte Preâmbulo"| Renderer
    Renderer -->|"cv_{slug}.tex"| Verifier
    BaselineDB & EvidenceDB --> Verifier
    Verifier -->|"5/5 PASS (Promoção Atômica)"| OutputDir
    Verifier -->|"Erros Estruturados (Ciclos 1..3)"| Pipeline
    Pipeline -->|"READY_TO_APPLY / attempts++ / dismissed"| JobsDB
```

<details>
<summary><strong>🔍 Expandir diagramas detalhados: Loop de Build Autocorrigível e Máquina de Estados SQLite</strong></summary>

### Ciclo `ff-jobs build` (Hard-Blocker Gate + Até 3 Ciclos Fail-Closed)

```mermaid
sequenceDiagram
    autonumber
    participant CLI as "cli.py (build)"
    participant DB as "JobRepository (SQLite WAL)"
    participant Pipe as "pipeline.py"
    participant LLM as "StructuredHTTPLLMClient"
    participant Render as "render.py"
    participant Verify as "verify.py (LuaLaTeX + Poppler)"

    CLI->>DB: list_pending_for_build(limit, max_attempts=3)
    DB-->>CLI: Vagas [status='NEW', dismissed=0, attempts menor que 3]

    loop Para cada vaga NEW
        CLI->>Pipe: process_new_job(job)
        Pipe->>LLM: extract_job_spec(job_payload, evidence_graph)
        alt LLMConfigurationError ou LLMQuotaExceededError (HTTP 429)
            LLM-->>CLI: Propaga exceção fail-fast (NÃO incrementa attempts)
        end
        LLM-->>Pipe: JobSpec (hard_blockers, must_haves, nice_to_haves, idioma)
        Pipe->>Pipe: evaluate_cutoff(min_must_have_score, hard_exclusions)

        alt Reprovada no Hard-Blocker Gate
            Pipe->>DB: mark_dismissed(slug, reason) [cycles_used=0]
        else Aprovada no Hard-Blocker Gate
            loop Ciclo 1 até 3 (MAX_BUILD_CYCLES)
                Pipe->>LLM: synthesize_cv(job_spec, evidence_graph, gate_errors, previous_cv)
                LLM-->>Pipe: CVData (Pydantic StrictSchema)
                Pipe->>Render: write_cv_tex(cv_data) -> output/{slug}/cv_{slug}.tex
                Pipe->>Verify: verify_cv(cv_data, tex_path, evidence_graph, baseline)
                alt 5/5 Gates PASS
                    Verify-->>Pipe: Promove cv_{slug}.pdf + verification_report.json
                    Pipe->>DB: mark_ready_to_apply(slug, score, paths, pdf_sha256)
                else Falha em 1 ou mais Gates
                    Verify-->>Pipe: gate_errors + grava verification_cycle_{N}.json
                end
            end
            opt Esgotou 3 ciclos sem 5/5 PASS
                Pipe->>DB: record_build_failure(slug, failure_summary) [attempts + 1]
            end
        end
    end
```

### Máquina de Estados das Vagas (`data/jobs.db`)

```mermaid
stateDiagram-v2
    [*] --> NEW : fetch (upsert_new_job / INSERT OR IGNORE)
    [*] --> APPLIED : fetch (sync_already_applied em aplicada/processo/oferta)

    NEW --> NEW : build falhou após 3 ciclos (attempts + 1, last_error)
    NEW --> NEW : Hard-Blocker Gate ou dismiss (dismissed = 1)
    NEW --> READY_TO_APPLY : build 5/5 Gates PASS (grava cv_pdf_path e cv_sha256)
    NEW --> APPLIED : mark-applied --allow-from-new

    READY_TO_APPLY --> READY_TO_APPLY : dismiss (dismissed = 1, preserva status)
    READY_TO_APPLY --> APPLIED : mark-applied (sincroniza PUT /api/v1/eu/vagas/{slug})

    APPLIED --> [*]
```

</details>

---

## 3. 🔌 Superfície da CLI, Integrações HTTP e Gates

### Comandos da CLI (`ff-jobs`)

| Comando | Argumentos e Flags Principais | Destaques de Implementação | Status |
| :--- | :--- | :--- | :---: |
| `ff-jobs --version` | `-V`, `--version` | Exibe a versão instalada do pacote (`ff-jobs 0.1.0`) via *callback* `is_eager=True` e encerra com código `0`. | ✅ Completo |
| `ff-jobs index` | `--force`, `--sources-config`, `--evidence-path` | Constrói ou reutiliza `data/evidence_graph.json` por hash dos `HEAD`s Git + `sha256` de métricas; contabiliza itens `code_authored` e `declared_metric`. | ✅ Completo |
| `ff-jobs fetch` | `--max-pages` (`1..50`), `--filters-config`, `--db-path` | Cruza `GET /api/v1/eu/vagas` (sincronizando `APPLIED` e marcando vagas locais `NEW` `encerrada`/`oculta` como `remote_closed`) com `GET /api/v1/agent/jobs` sem regredir estados locais nem sobrescrever `manual`. | ✅ Completo |
| `ff-jobs build` | `--limit` (`5`), `--slug`, `--provider`, `--model`, `--llm-base-url`, `--llm-timeout`, `--sources-config`, `--filters-config`, `--db-path`, `--evidence-path`, `--baseline-path`, `--output-dir` | Executa `extract_job_spec` $\to$ Hard-Blocker Gate $\to$ até `3` ciclos de `synthesize_cv` + `enrich_cv_highlights` + `render` + `verify_cv` (5 gates), exibe modelo requisitado vs. efetivo e faixa salarial mensal na tabela `rich` e persiste `job_spec_json`/`cutoff_details_json` mesmo em `approved=False`. | ✅ Completo |
| `ff-jobs queue` | `--export <arquivo.md>`, `--db-path` | Lista vagas `READY_TO_APPLY` (`dismissed = 0`) por `match_score DESC`, exibe faixa salarial mensal (`announced`/`estimated`), alerta `apply_url` duplicadas e exporta checklist Markdown (`- [ ]`). | ✅ Completo |
| `ff-jobs mark-applied` | `<slug>`, `--no-sync`, `--allow-from-new`, `--db-path` | Transiciona vaga para `APPLIED` no SQLite e envia `PUT /api/v1/eu/vagas/{slug}` (`etapa="aplicada"`, `vez="empresa"`, nota com `score` e `cv_sha256`). | ✅ Completo |
| `ff-jobs dismiss` | `<slug>`, `--hide-remote`, `--reason`, `--db-path` | Marca `dismissed = 1` com `dismiss_source='manual'`/`dismiss_reason_code='manual'` preservando `status` no SQLite; com `--hide-remote`, oculta a vaga na conta Rebase (`PUT /api/v1/eu/ocultas/{slug}`). | ✅ Completo |
| `ff-jobs dismissed` | `--source`, `--since-days`, `--limit`, `--export <arquivo.md\|.json>`, `--json`, `--db-path` | Gera relatório determinístico (0 HTTP/LLM) das vagas em `DISMISSED` (`dismissed = 1`) com `slug`, empresa, `score`, faixa de valor estimado e artefato/motivo, em tabela Rich, Markdown ou JSON. | ✅ Completo |
| `ff-jobs rejected` | `--source`, `--reason`, `--since-days`, `--near-miss-delta` (`0.15`), `--limit` (`20`), `--export <arquivo.md\|.json>`, `--json`, `--evidence-path`, `--sources-config`, `--db-path` | Relatório determinístico (0 HTTP/LLM) separando `cutoff`, `build_exhausted`, `manual`, `remote` e legados; lista *near-misses* com faixa salarial e ranking de `must_haves` ausentes com sinalização anti-alucinação (*indexação/sinônimo* vs. *portfólio*). | ✅ Completo |
| `ff-jobs reevaluate` | `--dry-run` (padrão), `--apply`, `--retry-failed`, `--since-days`, `--slug`, `--filters-config`, `--evidence-path`, `--db-path` | Reavalia localmente em memória (0 HTTP/LLM) vagas `dismiss_source='cutoff'` contra `EvidenceGraph` e `filters.yaml` atuais; nunca reativa `manual`, `remote`, `READY_TO_APPLY` ou `APPLIED`. `--retry-failed` reseta apenas `build_exhausted`. | ✅ Completo |
| `ff-jobs models` | `--provider`, `--llm-base-url` | Lista modelos suportados (**Gemini** Helium/Hydrogen/3.8 Flash/Gemma 4, **Claude** Sonnet 5.6/Haiku 5.5 e **OpenAI** série GPT-6) ou consulta `GET /api/tags` no **Ollama** (`--provider ollama`). | ✅ Completo |
| `ff-jobs inbox-sync` | `--since-days`, `--limit`, `--dry-run`, `--sync-rebase`, `--provider`, `--model`, `--llm-base-url`, `--email-config`, `--db-path` | Lê e-mails via IMAP estritamente *read-only* (`EXAMINE` + `BODY.PEEK[]`), sanitiza PII, classifica (Tier 1 determinístico + Tier 2 LLM *grounded*), reconcilia por thread, projeta `jobs.stage` e sincroniza etapas no Rebase somente com `--sync-rebase`. | ✅ Completo |
| `ff-jobs inbox-replay` | `--reclassify`, `--version-suffix`, `--provider`, `--model`, `--llm-base-url`, `--email-config`, `--db-path` | Recalcula deterministicamente reconciliações por thread e projeções `jobs.stage` a partir do Event Store local (`email_messages` + `email_classifications`), emitindo `state_sha256`. | ✅ Completo |
| `ff-jobs stats` | `--export <arquivo.md\|.json>`, `--json`, `--ghosted-days`, `--db-path` | Exibe métricas do funil deduplicadas por `application_key` distinto com destaque para o **Contador de Rejeições**, taxas, *ghosting* (`> 30d`), medianas e quebra por empresa. | ✅ Completo |
| `ff-jobs events` | `--category`, `--company`, `--unmatched`, `--needs-review`, `--limit` (`30`), `--db-path` | Inspeciona eventos classificados no Event Store com filtros combináveis para auditoria e revisão manual de itens `needs_review = 1`. | ✅ Completo |

### Integrações HTTP Consumidas

| Serviço | Método e Rota | Finalidade e Garantias de Transporte | Status |
| :--- | :--- | :--- | :---: |
| **Rebase Jobs** | `GET /api/v1/meta` | Obtém e cacheia em memória os *slugs* oficiais (`skills`, `niveis`, `modelos`) e limites de paginação para pré-validação local *fail-fast*. | ✅ Completo |
| **Rebase Jobs** | `GET /api/v1/eu/vagas` | Lista vagas acompanhadas da conta para deduplicação e promoção automática de etapas `aplicada`, `processo` e `oferta` para `APPLIED`. | ✅ Completo |
| **Rebase Jobs** | `GET /api/v1/eu/externas` | Lista vagas externas da conta para reconciliação de eventos de e-mail sob `--sync-rebase`. | ✅ Completo |
| **Servidor IMAP** | `IMAP4_SSL` (`EXAMINE` + `UID FETCH BODY.PEEK[]`) | Ingestão incremental *read-only* `(UIDVALIDITY, last_uid)` com fallback `SINCE <N>` e garantia de zero mutação na caixa de entrada. | ✅ Completo |
| **Rebase Jobs** | `GET /api/v1/agent/jobs` | Coleta anúncios completos (`esconder_ocultas=true`, teto de `10` *skills*, omissão de parâmetros vazios e *throttling* em `X-RateLimit-Remaining <= 2`). | ✅ Completo |
| **Rebase Jobs** | `PUT /api/v1/eu/vagas/{slug}` | Registra candidatura externa (`etapa="aplicada"`, `vez="empresa"`) com filtro em nível de transporte que bloqueia a chave proibida `versao_do_cv`. | ✅ Completo |
| **Rebase Jobs** | `PUT /api/v1/eu/ocultas/{slug}` | Oculta vaga descartada no catálogo remoto quando acionado `ff-jobs dismiss <slug> --hide-remote`. | ✅ Completo |
| **Google Gemini** | `POST /models/{model}:generateContent` | Síntese estruturada via `responseJsonSchema` (`$defs` *inline*), descarte de partes `thought` e *fallback* automático entre `6` modelos Gemini/Gemma iniciando em `gemini-helium`. | ✅ Completo |
| **Anthropic Claude** | `POST /v1/messages` | Síntese estruturada via `output_config.format` (`json_schema`), suporte a **Sonnet 5.6** (`claude-sonnet-5-6`) e **Haiku 5.5** (`claude-haiku-5-5`), filtro de blocos `thinking` e *fallback* em `404`/`429`/`529`/timeout. | ✅ Completo |
| **Ollama** | `POST /api/chat` e `GET /api/tags` | Inferência soberana local ou *cloud* privada (`stream: false`, schema em `format`, limpeza de `<think>...</think>`, `Bearer` opcional e *timeout* `180s`). | ✅ Completo |
| **OpenAI-Compat** | `POST /chat/completions` | Síntese estruturada com `response_format.json_schema` (`strict: true`), catálogo **GPT-6** (`gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`) com *fallback* automático. | ✅ Completo |

### Matriz dos 5 Gates Fail-Closed (`src/ff_jobs/verify.py`)

| Gate | Nome | Ferramentas / Mecanismos | Invariante Verificado | Status |
| :---: | :--- | :--- | :--- | :---: |
| **1** | **Grounding & Comprimento** | `EvidenceGraph`, parser `.tex`, `_SCAN_TECH_PATTERNS` (`68` regexes) | 100% dos `evidence_ref` existem no grafo; `len(project.summary) <= 150` em linha única; zero termos técnicos fora do grafo em Habilidades, corpo `.tex` e texto do PDF. | ✅ Completo |
| **2** | **Determinismo & Template** | `hashlib.sha256`, `difflib.unified_diff`, `render_cv_tex` | `sha256` de `templates/ats_optmized.tex` idêntico ao `baseline.json`; `diff` vazio no preâmbulo; re-renderização em memória idêntica byte a byte ao `.tex` em disco. | ✅ Completo |
| **3** | **Compilação & Tipografia** | `latexmk -lualatex`, `pdfinfo`, `pymupdf` | Compilação isolada em diretório temporário com `exit_code == 0`, zero avisos `Overfull \[hv]box` no `.log` e exatamente `1` página em ambos os extratores. | ✅ Completo |
| **4** | **Geometria & Links** | `pymupdf` (`Rect`, `get_text("words")`, `get_links()`) | Dimensões A4 ($\pm 1.0\text{pt}$), margens $\ge \text{min\_margins\_pt} - 4.5\text{pt}$, zero colisão de *bounding boxes* ($> 1.5 \times 2.0\text{pt}$) e URIs válidas (`https`, `http`, `mailto`). | ✅ Completo |
| **5** | **Visual & ATS** | `pdffonts`, `pdftotext -raw`, `pdftotext -layout` | Fontes `Noto Sans` com `emb=True` e `uni=True` aderentes ao *baseline*, zero caracteres corrompidos (`\ufffd`/`\x00`), presença do nome e ordem linear estrita das seções. | ✅ Completo |

---

## 4. 📁 Estrutura de Diretórios e Responsabilidades

```text
ff-jobs/
├── .agents/                 # Exemplo de configuração MCP para assistentes locais
├── config/                  # Templates YAML rastreados (*.example.yaml) e configs locais ignoradas
├── data/                    # Estado local em runtime: jobs.db, evidence_graph.json e baseline.json
├── docs/adr/                # 16 Architecture Decision Records (ADR-0001 a ADR-0016)
├── output/                  # Artefatos auditáveis gerados por vaga aprovada e fila exportada
├── src/ff_jobs/             # Código-fonte principal do pacote Python 3.12+ (18 módulos)
├── templates/               # Template LuaLaTeX imutável e somente-leitura (ats_optmized.tex)
├── tests/                   # Suíte automatizada pytest (107 testes em 15 módulos + golden harnesses)
├── LICENSE                  # Licença MIT
├── poetry.lock              # Lockfile reprodutível de dependências gerenciado pelo Poetry
├── poetry.toml              # Configuração local do Poetry (virtualenvs.in-project = true)
└── pyproject.toml           # Metadados PEP 621, build poetry-core, script CLI e regras Ruff/Pytest
```

<details>
<summary><strong>📂 Expandir árvore completa de arquivos e responsabilidades por módulo</strong></summary>

```text
ff-jobs/
├── .agents/
│   └── mcp_config.json.example                                    # Exemplo de conexão MCP do Rebase Jobs
├── config/
│   ├── business_metrics.example.yaml                              # Modelo de contatos, formação, cargos e métricas declaradas
│   ├── email.example.yaml                                         # Modelo de configuração IMAP read-only e domínios ATS
│   ├── filters.example.yaml                                       # Modelo de stack alvo (<= 10 skills), níveis, modelos e corte
│   └── sources.example.yaml                                       # Modelo de git_author, lista de repositórios e template_path
├── docs/
│   └── adr/
│       ├── 0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md
│       ├── 0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md
│       ├── 0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md
│       ├── 0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md
│       ├── 0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md
│       ├── 0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md
│       ├── 0007-sintese-estruturada-multi-provedor-llm-fallback-de-cota-e-suporte-a-ollama.md
│       ├── 0008-rastreador-de-candidaturas-por-email-event-sourcing-e-classificacao-hibrida.md
│       ├── 0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatorio-e-sqlite.md
│       ├── 0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md
│       ├── 0011-destaque-tipografico-ancorado-de-keywords-e-metricas-com-orcamento-bold.md
│       ├── 0012-auditoria-estruturada-de-descartes-e-diagnostico-do-cutoff-em-sqlite.md
│       ├── 0013-relatorio-analitico-de-vagas-ignoradas-near-misses-e-politica-anti-alucinacao.md
│       ├── 0014-reavaliacao-local-deterministica-do-cutoff-e-protecao-de-decisao-humana.md
│       ├── 0015-gestao-e-enriquecimento-de-vagas-externas.md
│       └── 0016-cadeia-de-modelos-llm-enxuta-para-geracao-de-cv.md
├── src/
│   └── ff_jobs/
│       ├── __init__.py                                            # Versão canônica do pacote (__version__ = "0.1.0")
│       ├── cli.py                                                 # Fábrica Typer injetável (create_app) e 13 subcomandos Rich
│       ├── config.py                                              # Schemas FiltersConfig/SourcesConfig/EmailConfig e loaders YAML
│       ├── db.py                                                  # JobRepository SQLite WAL, migração ortogonal e event store
│       ├── email_client.py                                        # Conector IMAP read-only, parser RFC 5322/.ics e scrubber PII
│       ├── email_tracker.py                                       # Classificador híbrido, reconciliação por thread e replay
│       ├── evidence.py                                            # Extrator Git + manifestos + AST/imports e cache por SHA
│       ├── llm.py                                                 # StructuredHTTPLLMClient e LLMCallMetadata por etapa
│       ├── metrics.py                                             # Métricas deduplicadas do funil por application_key
│       ├── pipeline.py                                            # Orquestrador process_new_job (Hard-Blocker + <= 3 ciclos)
│       ├── rebase.py                                              # RebaseClient REST v1, rate limit proativo e erros tipados
│       ├── reevaluate.py                                          # Reavaliação local offline do cutoff e --retry-failed
│       ├── rejected.py                                            # Agregador determinístico de descartes, near-misses e gaps
│       ├── render.py                                              # Escape TeX, Jinja2 LaTeX-safe e destaques com orçamento bold
│       ├── salary.py                                              # Normalização mensal ISO-4217 e estimativa em 2 camadas
│       ├── schemas.py                                             # Modelos Pydantic v2 StrictSchema (JobSpec, CVData, SalaryInfo)
│       ├── template_spec.py                                       # Inspeção somente-leitura, detecção LuaLaTeX e MacroSpecs
│       └── verify.py                                              # Calibração de baseline.json e verificador fail-closed de 5 gates
├── templates/
│   └── ats_optmized.tex                                           # Template A4 single-page LuaLaTeX + Noto Sans (somente-leitura)
├── tests/
│   ├── fixtures/
│   │   ├── eml_golden/                                            # 18 fixtures .eml anonimizados do rastreador de e-mail
│   │   └── salary_golden/                                         # 17 fixtures JSON multi-moeda/periodicidade salarial
│   ├── test_cli.py                                                # 10 testes E2E da CLI, fallback, tracking e remote_closed
│   ├── test_db.py                                                 # 15 testes de SQLite WAL, migrações e auditoria de descartes
│   ├── test_email_cli.py                                          # 2 testes da CLI de inbox-sync, inbox-replay, stats e events
│   ├── test_email_client.py                                       # 6 testes IMAP read-only, parser RFC 5322/.ics e scrubber PII
│   ├── test_email_db.py                                           # 5 testes do event store de e-mails e migração ortogonal
│   ├── test_email_tracker.py                                      # 9 testes de classificação híbrida, threads e replay comutativo
│   ├── test_evidence_and_schemas.py                               # 8 testes de prova de autoria Git, cache SHA e schemas estritos
│   ├── test_golden_eval.py                                        # 3 testes do golden harness .eml (recall/precisão/FPR/PII)
│   ├── test_integration_e2e.py                                    # 2 testes E2E cruzados (ciclo anterior + calibração completa)
│   ├── test_rebase.py                                             # 9 testes HTTP MockTransport (401/403/422/429 e sem versao_do_cv)
│   ├── test_reevaluate.py                                         # 3 testes oráculo 0 HTTP/0 tokens, dry-run/apply e retry-failed
│   ├── test_rejected.py                                           # 5 testes oráculo de categorias, gaps, IEEE-754 e export
│   ├── test_render_verify.py                                      # 9 testes LuaLaTeX real, gates e orçamento de destaques bold
│   ├── test_salary_golden.py                                      # 19 testes (17 golden fixtures + prêmio PJ/CLT + airgap CV)
│   └── test_template_spec.py                                      # 2 testes de inspeção read-only e invariante preamble + body
├── .gitignore                                                     # Bloqueio de segredos, configs pessoais, data/, output/ e aux TeX
├── LICENSE                                                        # Licença MIT
├── poetry.lock                                                    # Lockfile reprodutível do Poetry
├── poetry.toml                                                    # Configura ambiente virtual local em .venv/
├── pyproject.toml                                                 # Build poetry-core, entry-point ff-jobs e lint Ruff
└── README.md                                                      # Documentação principal do projeto
```

</details>

---

## 5. 📦 Pré-requisitos, Build, Testes e Execução

### Pré-requisitos de Ambiente

* **Sistema Operacional**: Linux (homologado em Debian/Ubuntu com TeX Live 2023+ e Poppler 24+).
* **Runtime Python**: **Python `>= 3.12, < 4.0`** com **Poetry 2.0+** (ou `pip`/`uv`).
* **Toolchain Tipográfica e Inspeção de PDF**:
  * `latexmk` + `lualatex` (`texlive-luatex`, `texlive-latex-extra`, `texlive-lang-portuguese`);
  * Família tipográfica **Noto Sans** instalada no sistema (`fonts-noto-core`);
  * Utilitários Poppler (`poppler-utils`: binários `pdfinfo`, `pdffonts` e `pdftotext`);
  * `git` (para inspeção de commits autorais e `rev-parse HEAD` nos repositórios locais).
* **Credenciais Externas**:
  * Conta no **Rebase Jobs** com aceite de comunicações confirmado e token pessoal `rbj_...`;
  * Chave de API `GEMINI_API_KEY` ou `OPENAI_API_KEY`, **ou** servidor **Ollama** acessível localmente (`http://localhost:11434`) ou em *cloud* particular.

> [!IMPORTANT]
> O template `templates/ats_optmized.tex` utiliza `\usepackage{fontspec}`, `\babelfont{rm}{Noto Sans}` e `\usepackage[portuguese, bidi=basic, provide=*]{babel}` com `onchar=ids fonts`. Ele **exige obrigatoriamente `lualatex`** (`pdflatex` não suporta `fontspec` e `xelatex` falha em `bidi=basic`). Além disso, antes de usar `ff-jobs fetch`, confirme o aceite de comunicações em `https://rebasedev.com.br/jobs/perfil/aceite` para evitar erro `HTTP 403` (`RebaseForbiddenError`).

### 1. Instalação de Dependências do Sistema e Build do Pacote

```bash
# 1. Instala a toolchain LuaLaTeX, fonte Noto Sans, Poppler e Git (Debian / Ubuntu)
sudo apt-get update && sudo apt-get install -y \
  latexmk texlive-luatex texlive-latex-extra texlive-lang-portuguese \
  fonts-noto-core poppler-utils git

# 2a. Instala dependências e o pacote em .venv/ via Poetry (recomendado)
poetry install

# 2b. Opcional: expõe o comando `ff-jobs` globalmente no seu usuário (~/.local/bin no PATH)
ln -sf "$(pwd)/.venv/bin/ff-jobs" ~/.local/bin/ff-jobs

# 3. Confirma o entrypoint da CLI
poetry run ff-jobs --version
```

### 2. Execução da Suíte de Testes e Verificação Estática

```bash
# Executa o linter Ruff (regras E, F, I, UP, B; line-length = 100)
.venv/bin/ruff check src tests

# Executa os 107 testes automatizados (inclui compilação LuaLaTeX real e golden harnesses)
.venv/bin/pytest -v

# Audita o invariante de imutabilidade estrita do diretório templates/
git diff --exit-code templates/
```

### 3. Preparação Inicial e Execução Local Padrão

```bash
# Cria os arquivos locais de configuração (já ignorados pelo .gitignore)
cp config/filters.example.yaml config/filters.yaml
cp config/sources.example.yaml config/sources.yaml
cp config/business_metrics.example.yaml config/business_metrics.yaml

# Exporta os segredos na sessão atual (nunca salve tokens em arquivos versionados)
export REBASE_API_TOKEN="rbj_seu_token_pessoal"
export FF_JOBS_LLM_PROVIDER="gemini"
export GEMINI_API_KEY="sua_chave_gemini"

# Fluxo operacional padrão: indexação -> coleta -> build fail-closed -> fila
.venv/bin/ff-jobs index
.venv/bin/ff-jobs fetch --max-pages 2
.venv/bin/ff-jobs build --limit 5
.venv/bin/ff-jobs queue --export output/fila.md
```

---

## 6. 🔧 Configuração (Arquivos YAML, Variáveis de Ambiente e CLI)

### Ordem de Precedência

O `ff-jobs` resolve parâmetros seguindo três regras determinísticas de precedência (do menor para o maior peso):

1. **Caminhos de Arquivos e Diretórios (`cli.py`)**:
   `Defaults internos (config/*.yaml, data/*, output/)` $<$ `Variáveis de Ambiente (FF_JOBS_*)` $<$ `Flags explícitas da CLI (--sources-config, --filters-config, --db-path, --evidence-path, --baseline-path, --output-dir)`.
2. **Seleção de Provedor, Modelo e Endpoint LLM (`create_llm_client_from_env`)**:
   `Auto-detecção por credencial presente no ambiente (OPENAI_API_KEY -> GEMINI_API_KEY / GOOGLE_API_KEY -> OLLAMA_HOST / OLLAMA_API_KEY -> fallback 'openai')` $<$ `Variáveis de Ambiente (FF_JOBS_LLM_PROVIDER, FF_JOBS_LLM_MODEL, FF_JOBS_LLM_BASE_URL / OLLAMA_HOST)` $<$ `Flags da CLI em build/models (--provider, --model, --llm-base-url)`.
3. **Credenciais de Autenticação LLM**:
   `Chave específica do provedor (OPENAI_API_KEY, GEMINI_API_KEY, GOOGLE_API_KEY ou OLLAMA_API_KEY)` $<$ `Variável unificada FF_JOBS_LLM_API_KEY`.

### Variáveis de Ambiente e Flags CLI

| Variável de Ambiente | Flag CLI Equivalente | Default | Descrição |
| :--- | :--- | :--- | :--- |
| `REBASE_API_TOKEN` | — | *(obrigatória)* | Token Bearer pessoal (`rbj_...`) gerado em `https://rebasedev.com.br/jobs/perfil/agentes`. |
| `FF_JOBS_LLM_PROVIDER` | `--provider` (`build`, `models`) | Auto-detectado | Provedor de síntese estruturada: `"gemini"`, `"claude"` (alias `"anthropic"`), `"openai"` ou `"ollama"`. |
| `FF_JOBS_LLM_MODEL` | `--model` (`build`) | `gemini-helium` / `claude-sonnet-5-6` / `gpt-6.2-sol` | Nome do modelo ou apelido (`helium`, `hydrogen`, `3.8-flash`, `sonnet`, `haiku`, `sol`, `terra`, `luna`). Obrigatório no Ollama. |
| `FF_JOBS_LLM_BASE_URL` | `--llm-base-url` (`build`, `models`) | URL oficial do provedor | Sobrepõe o endpoint HTTP base (`https://api.openai.com/v1`, `v1beta` do Gemini ou host Ollama). |
| `FF_JOBS_LLM_API_KEY` | — | `None` | Chave de API prioritária que sobrepõe `OPENAI_API_KEY`, `GEMINI_API_KEY` ou `OLLAMA_API_KEY`. |
| `FF_JOBS_LLM_TIMEOUT` | `--llm-timeout` (`build`) | `180.0` (connect: `15.0`) | *Timeout* de leitura HTTP em segundos para chamadas de extração e síntese no provedor LLM. |
| `FF_JOBS_LLM_THINKING_LEVEL` | — | `LOW` | Nível de raciocínio dos modelos Gemini Helium/Hydrogen/3.8 (`LOW`, `MEDIUM`, `HIGH`, `XHIGH` ou `OFF` para omitir `thinkingConfig`). |
| `ANTHROPIC_API_KEY` | — | `None` | Chave da API Anthropic Claude (`CLAUDE_API_KEY` também é aceita; versão configurável por `ANTHROPIC_VERSION`). |
| `GEMINI_API_KEY` | — | `None` | Chave da API Google Gemini (`GOOGLE_API_KEY` também é aceita como *fallback*). |
| `OPENAI_API_KEY` | — | `None` | Chave Bearer para API da OpenAI ou endpoints compatíveis com `/chat/completions`. |
| `OLLAMA_HOST` | `--llm-base-url` | `http://localhost:11434` | Endereço do servidor Ollama (reescreve automaticamente `0.0.0.0` para `127.0.0.1` e remove `/api` ou `/v1`). |
| `OLLAMA_API_KEY` | — | `None` | Token `Bearer` opcional para servidores Ollama hospedados em *cloud* particular autenticada. |
| `FF_JOBS_SOURCES_CONFIG` | `--sources-config` | `config/sources.yaml` | Caminho do arquivo YAML de fontes primárias do candidato (`git_author`, `repos`, métricas e template). |
| `FF_JOBS_FILTERS_CONFIG` | `--filters-config` | `config/filters.yaml` | Caminho do arquivo YAML de filtros da API Rebase Jobs e nota de corte `min_must_have_score`. |
| `FF_JOBS_DB_PATH` | `--db-path` | `data/jobs.db` | Caminho do banco de dados SQLite local (`WAL`). |
| `FF_JOBS_EVIDENCE_PATH` | `--evidence-path` | `data/evidence_graph.json` | Caminho do cache JSON do grafo de evidências. |
| `FF_JOBS_BASELINE_PATH` | `--baseline-path` | `data/baseline.json` | Caminho do cache JSON de calibração visual/geométrica do template LuaLaTeX. |
| `FF_JOBS_OUTPUT_DIR` | `--output-dir` | `output` | Diretório raiz onde cada subpasta `<slug>/` recebe os artefatos auditados do currículo. |
| `FF_JOBS_EMAIL_CONFIG` | `--email-config` (`inbox-sync`, `inbox-replay`) | `config/email.yaml` | Caminho do arquivo YAML de configuração do rastreador de e-mail (precedência: `defaults < YAML < FF_JOBS_EMAIL_* < CLI`). |
| `FF_JOBS_EMAIL_USER` | — | *(obrigatória no IMAP)* | Usuário/endereço de login IMAP (nunca salvo em `config/email.yaml`). |
| `FF_JOBS_EMAIL_PASSWORD` | — | *(obrigatória no IMAP)* | Senha ou *App Password* IMAP (nunca salva em `config/email.yaml`). |
| `FF_JOBS_EMAIL_IMAP_HOST` | — | `""` (`imap.gmail.com` no exemplo) | Host do servidor IMAP4_SSL (alias: `FF_JOBS_EMAIL_HOST`). |
| `FF_JOBS_EMAIL_IMAP_PORT` | — | `993` | Porta TLS do servidor IMAP4_SSL (alias: `FF_JOBS_EMAIL_PORT`). |
| `FF_JOBS_EMAIL_FOLDERS` | — | `INBOX` | Lista separada por vírgulas de pastas IMAP monitoradas em modo `readonly=True`. |
| `FF_JOBS_EMAIL_DEFAULT_SINCE_DAYS` | `--since-days` | `30` | Janela padrão em dias quando não há cursor incremental `(UIDVALIDITY, last_uid)`. |
| `FF_JOBS_EMAIL_MIN_CONFIDENCE` | — | `0.75` | Confiança mínima exigida para projetar classificações LLM sem marcar `needs_review = 1`. |
| `FF_JOBS_EMAIL_ATS_DOMAINS` | — | Lista canônica de ATS | Sobrepõe lista CSV de domínios ATS confiáveis para classificação Tier 1 (0 *tokens*). |
| `FF_JOBS_EMAIL_IGNORE_SENDER_PATTERNS` | — | Padrões de ruído | Sobrepõe lista CSV de padrões de remetentes de ruído em massa bloqueados antes do LLM. |

### Propriedades dos Arquivos YAML (`config/`)

| Arquivo | Propriedade | Tipo / Restrição | Default | Descrição |
| :--- | :--- | :--- | :--- | :--- |
| `filters.yaml` | `target_stack` | `list[str]` ($\le 10$ itens) | `[]` | *Slugs* oficiais de *skills* validados contra `GET /api/v1/meta` (ex.: `python`, `go`, `postgres`). |
| `filters.yaml` | `skills_modo` | `"ou"` \| `"e"` | `"ou"` | Operador lógico entre *skills* na busca (`"ou"` = ao menos uma; `"e"` = interseção completa). |
| `filters.yaml` | `nivel` | `list[str]` | `[]` | Filtro de senioridade (`junior`, `pleno`, `senior`, `staff`, `lideranca`). |
| `filters.yaml` | `modelo` | `list[str]` | `[]` | Modelos contratuais aceitos (`clt`, `pj`, `eor`, `nao-informado`). |
| `filters.yaml` | `q` / `onde` / `empresa` | `str` | `""` | Busca textual livre, escopo (`"titulo"` ou `"tudo"`) e filtro por empresa. |
| `filters.yaml` | `minhas_skills` | `bool` | `false` | Usa as *skills* cadastradas no perfil remoto do Rebase Jobs na consulta. |
| `filters.yaml` | `por_pagina` | `int \| null` | `null` | Itens por página em `GET /api/v1/agent/jobs` (padrão da API: `20`, máximo: `50`). |
| `filters.yaml` | `hard_exclusions` | `list[str]` | `[]` | Termos eliminatórios verificados *case-insensitive* no título, empresa e descrição da vaga. |
| `filters.yaml` | `min_must_have_score` | `float` (`0.0..1.0`) | `0.60` | Fração mínima de `must_haves` da vaga comprovados no `EvidenceGraph` para aprovar no corte. |
| `sources.yaml` | `git_author` | `NonBlankStr` | *(obrigatório)* | Identidade `Nome <email>` (ou e-mail/nome) usada para filtrar `git log --author`. |
| `sources.yaml` | `repos` | `list[NonBlankStr]` | `[]` | Caminhos locais dos repositórios Git autorais (suporta expansão de `~` e `$HOME`). |
| `sources.yaml` | `business_metrics_path` | `str \| null` | `null` | Caminho para YAML/JSON com dados cadastrais, formação, experiências e métricas declaradas. |
| `sources.yaml` | `template_path` | `str` | `"templates/ats_optmized.tex"` | Caminho do template LuaLaTeX base somente-leitura. |

<details>
<summary><strong>📄 Expandir exemplos completos de configuração (filters.yaml, sources.yaml e business_metrics.yaml)</strong></summary>

#### `config/filters.yaml`

```yaml
target_stack:
  - python
  - go
  - postgres
  - redis
  - kafka
  - docker
  - kubernetes
  - aws
  - microservices
  - distributed-systems

skills_modo: "ou"

nivel:
  - senior
  - staff

modelo:
  - pj
  - eor

q: ""

hard_exclusions:
  - wordpress
  - salesforce
  - sap
  - estágio
  - presencial exclusivo
  - relocation required

min_must_have_score: 0.60
```

#### `config/sources.yaml`

```yaml
git_author: "Seu Nome <seu.email@exemplo.com>"

repos:
  - "~/Projects/seu-repositorio-backend"
  - "~/Projects/seu-repositorio-plataforma"

business_metrics_path: "config/business_metrics.yaml"
template_path: "templates/ats_optmized.tex"
```

#### `config/business_metrics.yaml`

```yaml
candidate:
  full_name: "Seu Nome Completo"
  contacts:
    - label: "+55 11 99999-9999"
    - label: "seu.email@exemplo.com"
      url: "mailto:seu.email@exemplo.com"
    - label: "LinkedIn"
      url: "https://linkedin.com/in/seu-perfil"
    - label: "GitHub"
      url: "https://github.com/seu-usuario"

education:
  - degree: "Bacharelado em Ciência da Computação"
    institution: "Sua Universidade"
    period: "2016 -- 2020"
    details: "Sistemas Distribuídos, Bancos de Dados, Algoritmos e Redes."

experiences:
  - role: "Senior Software Engineer"
    company: "Empresa Atual"
    location: "Remoto (Brasil)"
    period: "Jan 2023 -- Atual"
    metrics:
      - id: "metric:latencia-p99"
        term: "Redução de 40% na latência p99 das APIs críticas"

metrics:
  - id: "metric:disponibilidade"
    term: "99.95% de disponibilidade anual em serviços críticos"
  - id: "metric:idioma-en"
    term: "Inglês Avançado (C1)"
```

</details>

---

## 7. 🚀 Guia Prático Reproduzível Ponta a Ponta

### Opção 1: Validar o Pipeline E2E Offline (Sem Rede e Sem Chaves de API)

A suíte E2E cria repositórios Git temporários com commits autorais, simula o Rebase Jobs e os três provedores LLM via `httpx.MockTransport` e executa compilação **LuaLaTeX real** passando pelos 5 gates:

```bash
# Executa o fluxo completo index -> fetch -> build -> queue -> mark-applied -> dismiss em sandbox
.venv/bin/pytest tests/test_cli.py tests/test_render_verify.py -v
```

Saída esperada:

```text
tests/test_cli.py::test_cli_end_to_end_index_fetch_build_queue_apply_and_dismiss PASSED
tests/test_cli.py::test_cli_build_records_failure_after_three_failed_gate_cycles PASSED
tests/test_cli.py::test_structured_http_llm_client_openai_and_gemini_transports PASSED
tests/test_cli.py::test_cli_build_propagates_quota_429_without_incrementing_job_attempts PASSED
tests/test_cli.py::test_ollama_models_discovery_and_cli_build_local_and_cloud PASSED
...
18 passed
```

### Opção 2: Fluxo Operacional Completo com Gemini e Submissão Manual

```bash
# 1. Indexa os repositórios locais configurados em config/sources.yaml
.venv/bin/ff-jobs index
# -> Grafo de evidências pronto (reindexado): 18 itens (15 código autoral, 3 métricas declaradas) -> data/evidence_graph.json

# 2. Coleta até 2 páginas de vagas deduplicando contra sua conta no Rebase Jobs
.venv/bin/ff-jobs fetch --max-pages 2
# -> Coleta concluída: 7 novas (NEW), 4 sincronizadas como APPLIED, 9 ignoradas/já existentes.

# 3. Processa até 5 vagas NEW (ou um slug específico com --slug <slug>)
.venv/bin/ff-jobs build --limit 5

# 4. Inspeciona a fila ordenada por match_score e exporta o checklist clicável
.venv/bin/ff-jobs queue --export output/fila.md

# 5. Após revisar e submeter manualmente output/<slug>/cv_<slug>.pdf no apply_url:
.venv/bin/ff-jobs mark-applied senior-backend-engineer-123

# 6. Para descartar uma vaga indesejada e ocultá-la também no catálogo do Rebase Jobs:
.venv/bin/ff-jobs dismiss vaga-incompativel-456 --hide-remote --reason "Fuso horário incompatível"
```

> [!TIP]
> Quando você utiliza `--provider gemini` sem fixar `--model` (nem `FF_JOBS_LLM_MODEL`), o cliente tenta automaticamente a cadeia `gemini-helium` $\to$ `gemini-4-hydrogen` $\to$ `gemini-3.8-flash` $\to$ `gemini-3.5-flash-lite` $\to$ `gemma-4-31b-it` $\to$ `gemma-4-26b-a4b-it`, saltando sem espera adicional modelos que retornem `HTTP 404` ou cota zerada (`limit: 0` / `PerDay`).

Para cada vaga aprovada em `READY_TO_APPLY`, o diretório `output/<slug>/` conterá:

```text
output/senior-backend-engineer-123/
├── vaga.json                   # Payload bruto consolidado do anúncio
├── job_spec.json               # Requisitos extraídos (hard_blockers, must_haves, nice_to_haves, idioma)
├── cv_data.json                # Representação intermediária validada pelo Pydantic StrictSchema
├── cv_senior-backend-engineer-123.tex
├── cv_senior-backend-engineer-123.pdf
└── verification_report.json    # Relatório 5/5 PASS com hashes SHA-256 de toda a cadeia
```

> [!WARNING]
> Anúncios distintos no catálogo podem apontar para o mesmo portal externo (`apply_url`). Sempre verifique o aviso `(DUPLICADA: <slug>)` exibido por `ff-jobs queue` e no arquivo `output/fila.md` antes de enviar uma candidatura repetida para a mesma empresa.

### Opção 3: Inferência Soberana com Ollama (Local ou Cloud Particular Autenticada)

```bash
# 1. Lista os modelos instalados no servidor Ollama local (http://localhost:11434)
.venv/bin/ff-jobs models

# 2. Executa o build usando um modelo aberto local (ex.: Qwen 3 ou Gemma 4)
.venv/bin/ff-jobs build --provider ollama --model qwen3:14b --limit 3

# 3. Executa contra uma instância Ollama em cloud particular HTTPS com autenticação Bearer
export OLLAMA_API_KEY="seu_token_privado"
export FF_JOBS_LLM_TIMEOUT="240"
.venv/bin/ff-jobs models --llm-base-url https://ollama.sua-cloud.internal
.venv/bin/ff-jobs build \
  --provider ollama \
  --model gemma4:27b \
  --llm-base-url https://ollama.sua-cloud.internal \
  --slug senior-backend-engineer-123
```

### Opção 4: Rastreador de Candidaturas por E-mail (Privado com `--provider ollama`)

Para manter 100% do conteúdo dos seus e-mails na própria máquina (zero envio para APIs externas), copie `config/email.example.yaml` para `config/email.yaml`, exporte suas credenciais IMAP exclusivamente por ambiente e combine `inbox-sync` com `--provider ollama`:

```bash
cp config/email.example.yaml config/email.yaml

export FF_JOBS_EMAIL_USER="voce@exemplo.com"
export FF_JOBS_EMAIL_PASSWORD="sua-app-password-imap"
export FF_JOBS_EMAIL_IMAP_HOST="imap.gmail.com"

# 1. Simulação segura sem escrita local nem remota (IMAP sempre readonly=True + BODY.PEEK[])
.venv/bin/ff-jobs inbox-sync --since-days 30 --dry-run --provider ollama --model qwen3:14b

# 2. Sincronização real local (grava Event Store sanitizado e projeta jobs.stage)
.venv/bin/ff-jobs inbox-sync --since-days 30 --provider ollama --model qwen3:14b

# 3. Opcional: sincroniza etapas reconciliadas (needs_review=0) no Rebase Jobs
.venv/bin/ff-jobs inbox-sync --sync-rebase --provider ollama --model qwen3:14b

# 4. Inspeciona eventos pendentes de revisão ou rejeições e consulta estatísticas do funil
.venv/bin/ff-jobs events --needs-review --limit 30
.venv/bin/ff-jobs events --category REJECTION --limit 30
.venv/bin/ff-jobs stats --export output/tracker.md
.venv/bin/ff-jobs stats --json

# 5. Reexecuta projeções de forma determinística (ou reclassifica com nova versão de modelo)
.venv/bin/ff-jobs inbox-replay
.venv/bin/ff-jobs inbox-replay --reclassify --provider ollama --model gemma4:27b
```

---

## 8. 📊 Auditoria, Qualidade e Verificação Fail-Closed

### Cadeia de Custódia SHA-256 (`verification_report.json`)

Todo PDF promovido para `READY_TO_APPLY` é acompanhado por um relatório JSON determinístico contendo a telemetria individual dos 5 gates e os hashes `sha256` dos 6 artefatos envolvidos na geração:

<details>
<summary><strong>🧾 Expandir estrutura real do relatório <code>verification_report.json</code></strong></summary>

```json
{
  "passed": true,
  "passed_gates": 5,
  "total_gates": 5,
  "sha256": {
    "template_tex": "e3b0c44298fc1c149afbf4c8996fb924...",
    "baseline_json": "8f434346648f6b96df89dda901c5176b...",
    "evidence_graph": "2c26b46b68ffc68ff99b453c1d304134...",
    "cv_data": "4e07408562bedb8b60ce05c1decfe3ad...",
    "cv_tex": "6b86b273ff34fce19d6b804eff5a3f57...",
    "cv_pdf": "d4735e3a265e16eee03f59718b9b5d03..."
  },
  "llm_usage": {
    "provider": "gemini",
    "extract_job_spec": {
      "stage": "extract_job_spec",
      "provider": "gemini",
      "requested_model": "gemini-helium",
      "actual_model": "gemini-4-hydrogen",
      "fallback_used": true,
      "tried_models": ["gemini-helium", "gemini-4-hydrogen"]
    },
    "synthesize_cv": {
      "stage": "synthesize_cv",
      "provider": "gemini",
      "requested_model": "gemini-helium",
      "actual_model": "gemini-3.8-flash",
      "fallback_used": true,
      "tried_models": ["gemini-4-hydrogen", "gemini-3.8-flash"]
    }
  },
  "gates": [
    {
      "gate": 1,
      "name": "Grounding & Comprimento",
      "passed": true,
      "errors": [],
      "details": {
        "checked_evidence_refs": 14,
        "projects_checked": 2,
        "tex_skills_checked": 9
      }
    },
    {
      "gate": 2,
      "name": "Determinismo & Template",
      "passed": true,
      "errors": [],
      "details": {
        "preamble_diff_lines": 0,
        "byte_exact_match": true
      }
    },
    {
      "gate": 3,
      "name": "Compilação & Tipografia",
      "passed": true,
      "errors": [],
      "details": {
        "exit_code": 0,
        "pages_pdfinfo": 1,
        "pages_pymupdf": 1,
        "overfull_count": 0
      }
    },
    {
      "gate": 4,
      "name": "Geometria & Links",
      "passed": true,
      "errors": [],
      "details": {
        "bbox_collisions": 0,
        "hyperlinks_checked": 5
      }
    },
    {
      "gate": 5,
      "name": "Visual & ATS",
      "passed": true,
      "errors": [],
      "details": {
        "fonts": ["NotoSans-Bold", "NotoSans-Italic", "NotoSans-Regular"]
      }
    }
  ]
}
```

</details>

### Diagnóstico de Falhas por Ciclo e Cobertura de Testes

* **Rastreabilidade de Retentativas (`output/<slug>/`)**: quando um ciclo falha em qualquer gate, o pipeline grava `verification_cycle_<1..3>.json` com os erros exatos enviados de volta ao LLM. Caso os `3` ciclos se esgotem sem `5/5 PASS`, nenhum PDF inválido é promovido, `build_failure.log` e `build_failure.log.json` consolidam o histórico completo e `jobs.attempts` é incrementado em `data/jobs.db` (bloqueando novas tentativas automáticas ao atingir `max_attempts = 3`).
* **Auditoria Remota na Sincronização**: `ff-jobs mark-applied <slug>` anexa automaticamente a nota `"Aplicada via ff-jobs | score=<match_score> | cv_sha256=<hash>"` na ficha da vaga no Rebase Jobs, permitindo rastrear qual versão binária exata do currículo foi enviada.
* **Suíte Automatizada (`107` testes em `15` módulos + `2` golden harnesses)**:
  * `tests/test_template_spec.py` (`2` testes): inspeção *read-only*, detecção de `-lualatex` e invariante algébrico `preamble + body == tex_source`;
  * `tests/test_db.py` (`15` testes): migração idempotente (incluindo colunas `llm_*`, `salary_*` e auditoria de descartes), snapshot real de `data/jobs.db`, `build_exhausted`, precedência de `CutoffDecision`, bloqueio SQL via `CHECK` e `apply_url` duplicada;
  * `tests/test_rebase.py` (`9` testes): paginação, *throttling* proativo, `Retry-After` em `429`, erros `401`/`403`/`422`, teto de `10` *skills* e bloqueio de `versao_do_cv`;
  * `tests/test_evidence_and_schemas.py` (`8` testes): repositórios Git temporários multi-linguagem, descarte de dependências não importadas ou só em `README.md`, expansão de `~` e cache por SHA;
  * `tests/test_render_verify.py` (`9` testes): compilação LuaLaTeX real `5/5 PASS`, rejeição *fail-closed* de gates e validação de destaques ancorados com orçamento `NotoSans-Bold`;
  * `tests/test_cli.py` (`10` testes): fluxo E2E completo da CLI, exaustão de `3` ciclos, transporte OpenAI/Gemini/Claude/Ollama, rastreamento de *fallback* `429` e fechamento remoto `remote_closed` no `fetch`;
  * `tests/test_rejected.py` (`5` testes): categorias `cutoff`/`build_exhausted`/`manual`/`remote` + legados, ranking de `must_haves` ausentes com política anti-alucinação, borda IEEE-754 de *near-misses*, exportação determinística `.md`/`.json` e leitura de snapshot real;
  * `tests/test_reevaluate.py` (`3` testes): oráculo **0 HTTP / 0 tokens**, `--dry-run` vs. `--apply`, proteção absoluta de `manual`/`remote`/`READY_TO_APPLY`/`APPLIED`, fluxo isolado `--retry-failed` e defesa em profundidade no SQLite;
  * `tests/test_email_client.py` (`6`), `tests/test_email_db.py` (`5`), `tests/test_email_tracker.py` (`9`), `tests/test_email_cli.py` (`2`) e `tests/test_golden_eval.py` (`3` sobre `18` fixtures `.eml`): ingestão IMAP *read-only*, scrubber PII, replay comutativo e métricas de funil;
  * `tests/test_salary_golden.py` (`19` testes: `17` golden fixtures multi-moeda/periodicidade + prêmio PJ/CLT + *airgap* fora do CV/PDF);
  * `tests/test_integration_e2e.py` (`2` testes): interação cruzada de rastreamento/salário/bold e ciclo completo de calibração (`index -> build (cutoff) -> rejected -> index (Go) -> reevaluate --dry-run/--apply -> build 5/5 PASS`) sobre *snapshot* legado de `jobs.db`.

---

## 9. ⏰ Automação e Agendamento Local com Systemd

> [!NOTE]
> Por ser uma ferramenta CLI local de usuário único que inspeciona repositórios Git presentes na estação de trabalho, o `ff-jobs` não utiliza contêineres Docker nem *pipelines* externos para operação contínua: a automação recomendada em Linux é via unidades `systemd --user` (`Type=oneshot` + `.timer`).

### 1. Arquivo Protegido de Credenciais (`~/.config/ff-jobs/env`)

```bash
mkdir -p ~/.config/ff-jobs ~/.config/systemd/user
cat << 'EOF' > ~/.config/ff-jobs/env
REBASE_API_TOKEN=rbj_seu_token_aqui
FF_JOBS_LLM_PROVIDER=ollama
FF_JOBS_LLM_MODEL=qwen3:14b
FF_JOBS_EMAIL_IMAP_HOST=imap.gmail.com
FF_JOBS_EMAIL_USER=voce@exemplo.com
FF_JOBS_EMAIL_PASSWORD=sua_app_password_imap
EOF
chmod 600 ~/.config/ff-jobs/env
```

### 2. Unidade de Serviço (`~/.config/systemd/user/ff-jobs.service`)

```ini
[Unit]
Description=FF-Jobs - Coleta, build de currículos e rastreamento de candidaturas por e-mail
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/Projects/ff-jobs
EnvironmentFile=%h/.config/ff-jobs/env
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs index
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs fetch --max-pages 2
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs build --limit 5
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs queue --export output/fila.md
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs inbox-sync --provider ollama --model qwen3:14b
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs stats --export output/tracker.md
```

### 3. Timer Diário (`~/.config/systemd/user/ff-jobs.timer`) e Ativação

```ini
[Unit]
Description=Executa o pipeline FF-Jobs duas vezes ao dia (09h e 18h)

[Timer]
OnCalendar=*-*-* 09,18:00:00
Persistent=true
RandomizedDelaySec=5m

[Install]
WantedBy=timers.target
```

```bash
# Recarrega unidades do usuário, habilita o timer imediato e verifica o próximo disparo
systemctl --user daemon-reload
systemctl --user enable --now ff-jobs.timer
systemctl --user list-timers ff-jobs.timer

# Consulta logs da última execução agendada
journalctl --user -u ff-jobs.service -n 50 --no-pager
```

---

## 10. 🧭 Fronteiras Atuais e Evoluções Futuras

1. **Ausência Deliberada de Automação de Navegador**: o `ff-jobs` encerra sua responsabilidade na entrega auditada do par `(cv_<slug>.pdf, apply_url)` e na sincronização via API REST do Rebase Jobs, evitando a fragilidade e os bloqueios anti-bot de automações Playwright/Selenium em portais ATS externos (Workday, Greenhouse, Lever, Gupy).
2. **Falsos Negativos para Ferramentas Invocadas Exclusivamente via CLI ou Reflexão**: como `code_authored` exige prova de importação explícita no código-fonte autoral, ferramentas sem `import` direto (ex.: executáveis de linha de comando ou *plugins* carregados dinamicamente por string de configuração) devem ser registradas como `declared_metric` em `config/business_metrics.yaml`.
3. **Vocabulário Finito na Varredura de Prosa Livre (`_SCAN_TECH_PATTERNS`)**: enquanto 100% dos itens estruturados da seção Habilidades são confrontados diretamente contra `EvidenceGraph`, o bloqueio de tecnologias alucinadas no meio de frases corridas do resumo e dos *bullets* baseia-se nos `68` padrões canônicos cadastrados em `verify.py` — passível de expansão incremental.
4. **Comparação Literal de `apply_url` na Detecção de Duplicidade**: `JobRepository.list_ready_queue` detecta URLs repetidas por igualdade exata; uma evolução natural é normalizar URLs removendo parâmetros de rastreamento (`utm_source`, `utm_medium`, `gh_src`) antes da indexação em `idx_jobs_apply_url`.
5. **Cache Persistente com TTL para `GET /api/v1/meta` e Histórico Relacional de Ciclos**: atualmente `CatalogMeta` é cacheado apenas em memória por invocação de `ff-jobs fetch` e o SQLite armazena apenas `attempts` agregado + `last_error` (delegando o histórico por ciclo a `output/<slug>/`). Persistir o dicionário de metadados em `data/` com TTL e criar uma tabela `job_build_attempts` são próximos passos diretos de engenharia.
6. **Workflow de Integração Contínua (GitHub Actions)**: adicionar pipeline declarativo em `.github/workflows/ci.yml` provisionando TeX Live (`lualatex`), `fonts-noto-core` e `poppler-utils` para executar `ruff check`, `pytest` e `git diff --exit-code templates/` a cada *pull request*.

---

## 11. 📚 Documentação Adicional, ADRs e Licença

### Architecture Decision Records (`docs/adr/`)

Todas as decisões estruturais e *trade-offs* de engenharia do projeto estão documentados nos ADRs abaixo:

* [ADR-0001: Scaffolding do Pacote Python e Especificação Somente-Leitura do Template LuaLaTeX](docs/adr/0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md)
* [ADR-0002: Persistência SQLite em Modo WAL e Máquina de Estados Estrita das Vagas](docs/adr/0002-persistencia-sqlite-wal-e-maquina-de-estados-das-vagas.md)
* [ADR-0003: Cliente REST do Rebase Jobs com Throttling Proativo, Erros Tipados e Sanitização de Payload](docs/adr/0003-cliente-rest-rebase-jobs-rate-limit-e-erros-tipados.md)
* [ADR-0004: Grafo de Evidências com Prova Cruzada de Autoria e Schemas Pydantic v2 Estritos](docs/adr/0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md)
* [ADR-0005: Renderização LaTeX Determinística e Verificador Único Fail-Closed de Cinco Gates](docs/adr/0005-renderizacao-latex-deterministica-e-verificador-fail-closed-de-cinco-gates.md)
* [ADR-0006: Orquestração Fail-Closed do Pipeline de Build, Configuração YAML Tipada e CLI com Injeção de Dependências](docs/adr/0006-orquestracao-do-pipeline-de-build-configuracao-yaml-e-cli-injetavel.md)
* [ADR-0007: Síntese Estruturada Multi-Provedor via HTTP (OpenAI, Gemini com Fallback e Ollama)](docs/adr/0007-sintese-estruturada-multi-provedor-llm-fallback-de-cota-e-suporte-a-ollama.md)
* [ADR-0008: Rastreador de Candidaturas por E-mail com Event Sourcing Local, Classificação Híbrida e Replay Comutativo](docs/adr/0008-rastreador-de-candidaturas-por-email-event-sourcing-e-classificacao-hibrida.md)
* [ADR-0009: Rastreamento de Modelo LLM Efetivo em Fallback, Relatório e SQLite](docs/adr/0009-rastreamento-de-modelo-llm-efetivo-em-fallback-relatorio-e-sqlite.md)
* [ADR-0010: Normalização e Estimativa de Faixa Salarial Mensal com Isolamento do CV](docs/adr/0010-normalizacao-e-estimativa-de-faixa-salarial-mensal-com-isolamento-do-cv.md)
* [ADR-0011: Destaque Tipográfico Ancorado de Keywords e Métricas com Orçamento Bold](docs/adr/0011-destaque-tipografico-ancorado-de-keywords-e-metricas-com-orcamento-bold.md)
* [ADR-0012: Auditoria Estruturada de Descartes e Diagnóstico do Cutoff em SQLite](docs/adr/0012-auditoria-estruturada-de-descartes-e-diagnostico-do-cutoff-em-sqlite.md)
* [ADR-0013: Relatório Analítico de Vagas Ignoradas, Near-Misses e Política Anti-Alucinação](docs/adr/0013-relatorio-analitico-de-vagas-ignoradas-near-misses-e-politica-anti-alucinacao.md)
* [ADR-0014: Reavaliação Local Determinística do Cutoff e Proteção de Decisão Humana](docs/adr/0014-reavaliacao-local-deterministica-do-cutoff-e-protecao-de-decisao-humana.md)
* [ADR-0015: Gestão e Enriquecimento de Vagas Externas](docs/adr/0015-gestao-e-enriquecimento-de-vagas-externas.md)
* [ADR-0016: Cadeia de Modelos LLM Enxuta para Geração de Currículo e Extração de Vagas](docs/adr/0016-cadeia-de-modelos-llm-enxuta-para-geracao-de-cv.md)

### Roteiros Operacionais e Referências Internas

* Template tipográfico base (somente-leitura): [`templates/ats_optmized.tex`](templates/ats_optmized.tex)
* Exemplo de configuração MCP para agentes locais: [`.agents/mcp_config.json.example`](.agents/mcp_config.json.example)

### Licença

Distribuído sob a licença **MIT** — consulte o arquivo [`LICENSE`](LICENSE) para os termos completos. O `ff-jobs` é um projeto independente de código aberto e não possui vínculo oficial com o Rebase Jobs.
