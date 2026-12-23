# FF-Jobs (FastForward Jobs)

Máquina de estados local para automatizar o ciclo de busca, geração de currículos sob medida, pré-preenchimento de formulários em ATS e rastreamento de candidaturas usando a **API REST do Rebase Jobs**.

Em vez de delegar a orquestração inteira a um agente de IA, código determinístico cuida da ingestão, renderização, validação e preenchimento. O LLM atua estritamente na síntese estruturada (`cv_data.json` e `answers.json`), mantendo o controle de custo, a confiabilidade e deixando para você apenas o clique final de envio.

## Arquitetura do Pipeline em 4 Estágios

| Estágio | Responsável | Entrada → Saída | Modo de Execução |
| :--- | :--- | :--- | :--- |
| **1. Ingestão e Filtro Duro** | Script HTTP + SQLite | `GET /api/v1/agent/jobs` → vagas `QUALIFIED` no `state.db` | 100% automático (agendado) |
| **2. Geração de CV e Respostas** | LLM (JSON estrito) + `render.py` + `verify.py` | `vaga.json` + `evidence_graph.json` → `cv_<slug>.pdf` + `answers.json` | 100% automático (fail-closed) |
| **3. Aplicação no ATS** | Playwright (perfil persistente) | `apply_url` + PDF + `answers.json` → formulário preenchido | Semi-automático (human-click submit) |
| **4. Sync e Rastreabilidade** | Script HTTP (API Rebase) | Confirmação de envio → `PUT /api/v1/eu/vagas/{slug}` (`aplicada`) | Automático pós-envio |

### 1. Ingestão Barata (API REST + SQLite)
* **Coleta otimizada:** Usa `GET /api/v1/agent/jobs` em vez do MCP para rotinas agendadas, trazendo 20 vagas com descrição completa em 1 única requisição com os mesmos filtros (`skill`, `skills_modo`, `nivel`, `modelo`, `esconder_ocultas=true`, `minhas_skills`).
* **Deduplicação local e remota:** Cruza `GET /api/v1/eu/vagas` com o `state.db` (SQLite) indexado por `slug` e `apply_url`.
* **Corte antes do LLM:** Regras determinísticas em Python descartam vagas antigas (`published_at`), empresas bloqueadas e termos de exclusão antes de consumir tokens.

### 2. Geração de CV e Respostas (Fail-Closed)
* **Cache de evidências:** `ff-jobs index` reconstrói o `evidence_graph.json` (commits por autor, imports reais, manifestos e métricas declaradas) apenas quando algum repositório local muda de `HEAD`.
* **LLM restrito a dados:** Recebe `vaga.json` + `evidence_graph.json` com *Structured Outputs* (Pydantic/JSON Schema) e devolve `cv_data.json` e `answers.json`.
* **Compilação e 5 Gates:** `render.py` injeta os dados em `templates/ats_optmized.tex` sem alterar o preâmbulo. `verify.py` valida 5 gates (*grounding*, diff do preâmbulo, `latexmk` com 1 página e zero *Overfull*, geometria/links via `pymupdf` e `pdffonts`/`pdftotext`). Apenas vagas com **5/5 PASS** avançam para `CV_READY`.

### 3. Aplicação no ATS (Zero-Click Prep + Human-Click Submit)
Executa Playwright com perfil persistente do Chromium (`headless=False`) para evitar bloqueios por CAPTCHA, OTP por e-mail e anti-bot:
* **ATS estruturados (Greenhouse, Lever, Ashby):** Adaptadores por domínio preenchem dados pessoais, links, upload de `cv_<slug>.pdf` e perguntas customizadas com `answers.json`, parando antes do botão *Submit*.
* **ATS hostis (Workday, Taleo, iCIMS):** Abre a aba logada, copia o caminho do `cv_<slug>.pdf` para a área de transferência e imprime `answers.json` no terminal para preenchimento assistido.

### 4. Sincronização Automática no Rebase Jobs
* **Candidatura enviada:** Dispara `PUT /api/v1/eu/vagas/{slug}` com `etapa: "aplicada"`, `vez: "empresa"`, `proximo_passo`, `prazo` (D+7) e `nota` contendo o score de match e o `sha256` do PDF gerado.
* **Descarte definitivo:** Vagas rejeitadas na triagem ou revisão disparam `PUT /api/v1/eu/ocultas/{slug}`.

## Estrutura do Repositório

```text
ff-jobs/
├── templates/
│   └── ats_optmized.tex          # Imutável (fonte de verdade visual)
├── prompts/                      # Prompts existentes (uso manual / referência)
├── config/
│   ├── profile.yaml              # Dados pessoais, links, pretensão, autor git, repos
│   └── filters.yaml              # Skills, níveis, modelos, hard_blockers
├── src/ff_jobs/
│   ├── cli.py                    # sync | index | build | apply | status
│   ├── state.py                  # SQLite (máquina de estados + histórico de hashes)
│   ├── rebase_client.py          # Cliente REST (/agent/jobs, /eu/vagas, rate limit)
│   ├── evidence.py               # Construtor do evidence_graph.json (git + AST)
│   ├── cv_pipeline.py            # LLM JSON -> render.py -> verify.py
│   └── apply/
│       ├── router.py             # Detecta ATS por domínio da apply_url
│       ├── greenhouse.py         # Adaptador Playwright Greenhouse
│       ├── lever.py              # Adaptador Playwright Lever
│       ├── ashby.py              # Adaptador Playwright Ashby
│       └── fallback.py           # Abertura assistida + clipboard para Workday/outros
└── candidaturas/
    └── <slug>/
        ├── vaga.json
        ├── cv_data.json
        ├── answers.json
        ├── cv_<slug>.pdf
        └── verification_report.json
```

## Pré-requisitos e Configuração

1. **Conta e aceite no Rebase Jobs:** Entre com o LinkedIn em [Rebase Jobs](https://rebasedev.com.br/jobs) e aceite os e-mails de novidades em `https://rebasedev.com.br/jobs/perfil/aceite` (sem o aceite, a API retorna `403 forbidden`).
2. **Token pessoal:** Gere seu token em `https://rebasedev.com.br/jobs/perfil/agentes` para envio em `Authorization: Bearer <token>`.
3. **Configuração local:** Preencha `config/profile.yaml` (dados pessoais, links, autor git e repositórios locais) e `config/filters.yaml` (skills, níveis, modelos e *hard blockers*).
4. **Dependências do ambiente:** Python, Playwright (Chromium), `latexmk` e utilitários PDF (`pymupdf`, `pdffonts`, `pdftotext`).

> **Nota sobre MCP:** O servidor MCP (`https://rebasedev.com.br/mcp`) continua útil para sessões interativas e exploração manual com os prompts em `prompts/`. O pipeline automatizado utiliza exclusivamente a API REST com token pessoal.

## Fluxo no Dia a Dia

1. **Indexação de evidências:** Rode `ff-jobs index` sempre que quiser atualizar o `evidence_graph.json` a partir dos seus repositórios locais.
2. **Agendamento em background:** Configure um timer `systemd --user` ou `cron` para rodar `ff-jobs sync && ff-jobs build` duas vezes ao dia (ex.: 09:00 e 18:00). Rodar localmente protege seu token e dados pessoais e mantém acesso direto aos repositórios e ao navegador.
3. **Notificação acionável:** Quando houver vagas em `CV_READY`, o pipeline notifica via `notify-send` ou webhook (Telegram/Discord): *"X vagas prontas para aplicação — rode `ff-jobs apply`"*.
4. **Sessão curta de aplicação:** Execute `ff-jobs apply`, revise as abas já pré-preenchidas em 15–30 segundos, resolva eventuais CAPTCHAs e clique em *Submit*. O estado no `state.db` e no Rebase Jobs é sincronizado imediatamente.

## Notas Técnicas

* **Rate Limit:** O Rebase Jobs limita a **60 requisições por minuto** por conta. O `rebase_client.py` monitora `X-RateLimit-Remaining` para desacelerar preventivamente e respeita `Retry-After` em caso de `429 rate_limited`.
* **Campo `versao_do_cv`:** A API retorna `422 invalid_params` se `versao_do_cv` for enviado sem um PDF previamente anexado pela interface web. Por isso, o controle de versão e o `sha256` do currículo ficam registrados na `nota` da vaga e no `state.db` (com opção futura de upload automatizado na `url_da_ficha` via Playwright).
* **Privacidade e Segurança:** Mantenha tokens, `state.db`, `config/profile.yaml` e a pasta `candidaturas/` fora do versionamento no `.gitignore`.

## Licença

Este projeto é independente, sem vínculo oficial com o Rebase Jobs, e está licenciado sob a **Licença MIT** (verifique a licença original caso utilize templates LaTeX de terceiros em `templates/`).