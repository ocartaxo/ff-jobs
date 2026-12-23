# FF-Jobs

Serviço CLI local em **Python 3.12+** para coleta e triagem de vagas via API REST do **Rebase Jobs** e geração determinística e *fail-closed* de currículos em LaTeX/PDF sobre `templates/ats_optmized.tex`.

O `ff-jobs` **não utiliza automação de navegador** (Playwright/Selenium): ele entrega a fila verificada `(cv_<slug>.pdf, apply_url)` pronta para submissão manual rápida e sincroniza o estado `aplicada` no Rebase Jobs.

---

## Arquitetura e Garantias Invariantes

1. **Imutabilidade de `templates/`:** `templates/ats_optmized.tex` é estritamente somente-leitura. `render.py` copia o preâmbulo byte a byte (antes de `\begin{document}`) e renderiza apenas o corpo via **Jinja2** com delimitadores LaTeX-safe (`\VAR{}`, `\BLOCK{}`) e escape formal dos 10 caracteres especiais do LaTeX.
2. **Grafo de Evidências com Prova de Autoria (`data/evidence_graph.json`):** `evidence.py` cruza `git log --author=<git_author> --numstat --no-merges`, manifestos estruturados (`pyproject.toml`, `requirements*.txt`, `package.json`, `go.mod`, `Cargo.toml`, `pom.xml`, `build.gradle*`, `CMakeLists.txt`, `Dockerfile`, `*.tf`) e imports efetivos no código-fonte autoral (`ast` / parsers por linguagem), descartando tecnologias presentes apenas em `README.md` ou não importadas.
3. **Máquina de Estados SQLite (`data/jobs.db`):** Coluna `status` restrita via `CHECK` a `'NEW'`, `'READY_TO_APPLY'` e `'APPLIED'`. Falhas e descartes ficam em `attempts`, `last_error` e `dismissed`.
4. **Verificador Único Fail-Closed de 5 Gates (`verify.py`):**
   - **Gate 1 (Grounding & Comprimento):** 100% dos `evidence_ref` resolvem no grafo, zero termos técnicos fora do grafo no `.tex`/PDF e `len(project.summary) <= 150`.
   - **Gate 2 (Determinismo & Template):** re-renderização byte-exata em memória, `diff` vazio do preâmbulo contra `templates/ats_optmized.tex` e validação de `sha256`.
   - **Gate 3 (Compilação & Tipografia):** `latexmk -lualatex -interaction=nonstopmode -halt-on-error` em diretório temporário, `1` página exata (`pdfinfo` + `pymupdf`) e zero `Overfull \hbox`/`\vbox` no `.log`.
   - **Gate 4 (Geometria & Links):** zero colisão de *bounding boxes*, margens dentro da tolerância do `data/baseline.json` e URIs válidas nos hyperlinks via `pymupdf`.
   - **Gate 5 (Visual & ATS):** assinatura `pdffonts` idêntica ao baseline (`Noto Sans`) e ordem linear limpa das seções em `pdftotext -raw` e `pdftotext -layout`.

---

## Pré-requisitos e Instalação

### 1. Dependências do Sistema (Linux / Debian / Ubuntu)

```bash
sudo apt-get update && sudo apt-get install -y \
  latexmk texlive-luatex texlive-latex-extra texlive-lang-portuguese \
  fonts-noto-core poppler-utils git
```

### 2. Instalação do Pacote Python (3.12+)

Com `pip` (virtualenv local):

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[dev]"
```

Ou com `uv`:

```bash
uv sync --dev
```

### 3. Variáveis de Ambiente (Segredos)

Nunca salve segredos em arquivos versionados. Exporte no shell (ou em `~/.config/ff-jobs/env` com permissão `600` para o `systemd --user`):

```bash
# Token pessoal do Rebase Jobs (gere em https://rebasedev.com.br/jobs/perfil/agentes
# após aceitar comunicações em https://rebasedev.com.br/jobs/perfil/aceite)
export REBASE_API_TOKEN="rbj_..."

# Provedor LLM ("gemini", "ollama" local/cloud privada, ou "openai" compatível)
export FF_JOBS_LLM_PROVIDER="gemini"          # "gemini" | "ollama" | "openai"
export GEMINI_API_KEY="..."                   # ou OPENAI_API_KEY="sk-..."

# --- Opção: Ollama (Local ou Cloud Particular) ---
# export FF_JOBS_LLM_PROVIDER="ollama"
# export FF_JOBS_LLM_MODEL="qwen3:14b"        # modelo instalado no servidor Ollama
# export OLLAMA_HOST="http://localhost:11434" # ou URL HTTPS da sua cloud particular
# export OLLAMA_API_KEY="..."                 # opcional: Bearer token caso sua cloud privada exija auth
# export FF_JOBS_LLM_TIMEOUT="180"            # opcional: timeout em segundos (padrão Ollama: 180s)

# --- Opção: Cadeia e overrides Gemini / OpenAI ---
# export FF_JOBS_LLM_MODEL="gemini-4-neon"    # cadeia Gemini: gemini-4-neon -> gemini-4-carbon -> gemini-4-hydrogen -> gemini-3.8-flash -> gemini-gemma-4
# export FF_JOBS_LLM_BASE_URL="https://api.openai.com/v1"
```

### 4. Arquivos Locais de Configuração

Copie os exemplos para `config/` (já ignorados no `.gitignore`):

```bash
cp config/filters.example.yaml config/filters.yaml
cp config/sources.example.yaml config/sources.yaml
cp config/business_metrics.example.yaml config/business_metrics.yaml
```

Edite:
- `config/filters.yaml`: até **10 slugs oficiais** de skills em `target_stack`, `nivel`, `modelo`, `skills_modo`, `hard_exclusions` e `min_must_have_score`.
- `config/sources.yaml`: seu `git_author`, lista de repositórios locais em `repos`, `business_metrics_path` e `template_path: "templates/ats_optmized.tex"`.
- `config/business_metrics.yaml`: seus contatos, formação acadêmica, histórico de cargos e métricas de negócio declaradas.

---

## Uso da CLI

```bash
# 1. Constrói/atualiza data/evidence_graph.json (cache automático por SHA dos HEADs + métricas)
ff-jobs index
ff-jobs index --force

# 2. Busca vagas em GET /api/v1/agent/jobs deduplicando com GET /api/v1/eu/vagas
ff-jobs fetch --max-pages 2

# 3. Executa Hard-Blocker Gate + síntese LLM + render + 5 gates (até 3 ciclos por vaga)
ff-jobs build --limit 5
ff-jobs build --slug senior-backend-engineer-123

# 3b. Selecionar e executar modelos via Ollama (local ou cloud particular):
ff-jobs models --llm-base-url http://localhost:11434
ff-jobs build --provider ollama --model qwen3:14b --limit 3
ff-jobs build --provider ollama --model gemma4:27b --llm-base-url https://ollama.minha-cloud.internal

# 4. Exibe a fila READY_TO_APPLY ordenada por score e exporta checklist Markdown
ff-jobs queue --export output/fila.md

# 5. Após submeter manualmente o PDF no apply_url, marca como APPLIED e sincroniza no Rebase
ff-jobs mark-applied senior-backend-engineer-123
ff-jobs mark-applied senior-backend-engineer-123 --no-sync

# 6. Descarta uma vaga localmente (e opcionalmente oculta no catálogo do Rebase Jobs)
ff-jobs dismiss senior-backend-engineer-123 --hide-remote --reason "Fuso incompatível"
```

Para cada vaga aprovada com **5/5 PASS**, o diretório `output/<slug>/` contém:
- `vaga.json`
- `job_spec.json`
- `cv_data.json`
- `cv_<slug>.tex`
- `cv_<slug>.pdf`
- `verification_report.json` (com os hashes `sha256` de auditoria)

---

## Agendamento Automático com `systemd --user`

1. Crie o arquivo de ambiente protegido `~/.config/ff-jobs/env` (`chmod 600 ~/.config/ff-jobs/env`):

```ini
REBASE_API_TOKEN=rbj_seu_token_aqui
FF_JOBS_LLM_PROVIDER=openai
OPENAI_API_KEY=sk_sua_chave_aqui
```

2. Crie `~/.config/systemd/user/ff-jobs.service`:

```ini
[Unit]
Description=FF-Jobs - Coleta e build determinístico de currículos LaTeX/PDF
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/Projects/ff-jobs
EnvironmentFile=%h/.config/ff-jobs/env
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs index
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs fetch --max-pages 2
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs build --limit 5
ExecStart=%h/Projects/ff-jobs/.venv/bin/ff-jobs queue --export output/fila.md
```

3. Crie `~/.config/systemd/user/ff-jobs.timer`:

```ini
[Unit]
Description=Executa o pipeline FF-Jobs duas vezes ao dia

[Timer]
OnCalendar=*-*-* 09,18:00:00
Persistent=true
RandomizedDelaySec=5m

[Install]
WantedBy=timers.target
```

4. Ative o timer:

```bash
systemctl --user daemon-reload
systemctl --user enable --now ff-jobs.timer
systemctl --user list-timers ff-jobs.timer
```

---

## Desenvolvimento e Testes

```bash
.venv/bin/ruff check src tests
.venv/bin/pytest -v
git diff --exit-code templates/
```

## Licença

Distribuído sob a licença **MIT** (`LICENSE`). Projeto independente, sem vínculo oficial com o Rebase Jobs.
