# ADR-0001: Scaffolding do Pacote Python e Especificação Somente-Leitura do Template LuaLaTeX

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
O estado inicial do repositório (`81a839b` e `7028fd2`) continha apenas o template LaTeX `templates/ats_optmized.tex` e roteiros operacionais em `prompts/`, sem empacotamento Python, validação estática ou garantias programáticas sobre a estrutura do documento. A fundação do serviço CLI local `ff-jobs` (Etapa 1 / commit `ffaf82a`) precisou resolver quatro restrições técnicas imediatas:

1. Imutabilidade estrita de `templates/ats_optmized.tex`: o diretório `templates/` não pode sofrer edição, renomeação ou gravação de artefatos temporários de compilação LaTeX.
2. Restrição de *engine* tipográfica: o preâmbulo do template combina `\usepackage{fontspec}`, `\babelfont{rm}{Noto Sans}`, `\usepackage[portuguese, bidi=basic, provide=*]{babel}` e `\babelprovide[import, onchar=ids fonts]{portuguese}`/`{english}`, o que quebra tanto em `pdflatex` (incompatível com `fontspec`) quanto em `xelatex` (erro fatal `The bidi method 'basic' is available only in luatex`).
3. Particionamento exato entre preâmbulo e corpo: a futura renderização determinística exige extrair o preâmbulo byte a byte sem heurísticas destrutivas de expressão regular e catalogar formalmente as macros estruturais disponíveis no corpo.
4. Isolamento de configurações locais e segredos: parâmetros pessoais de filtragem, caminhos de repositórios e tokens de API não podem ser versionados no Git.

## Decisão
Foram criados e alterados `pyproject.toml`, `.gitignore`, `config/filters.example.yaml`, `config/sources.example.yaml`, `src/ff_jobs/__init__.py`, `src/ff_jobs/template_spec.py`, `src/ff_jobs/cli.py` e `tests/test_template_spec.py`, estruturados em quatro frentes:

1. **Empacotamento Python 3.12+ e *Tooling* (`pyproject.toml`, `src/ff_jobs/`):**
   - Adotado *layout* `src/ff_jobs` sob `setuptools.build_meta` (`setuptools>=77.0`), `requires-python = ">=3.12"` e *entrypoint* CLI `ff-jobs = "ff_jobs.cli:app"`.
   - Fixadas dependências mínimas de *runtime* (`httpx>=0.27.0`, `pydantic>=2.7.0`, `pyyaml>=6.0.1`, `jinja2>=3.1.4`, `typer>=0.12.3`, `rich>=13.7.1`, `pymupdf>=1.24.0`) e grupo `dev` (`pytest>=8.2.0`, `ruff>=0.5.0` com regras `["E", "F", "I", "UP", "B"]` e `line-length = 100`).

2. **Inspeção Somente-Leitura e Detecção de *Engine* (`src/ff_jobs/template_spec.py`):**
   - Definidas as constantes `DEFAULT_TEMPLATE_RELPATH = Path("templates/ats_optmized.tex")`, `LATEXMK_ENGINE_FLAG = "-lualatex"`, `LATEX_ENGINE_NAME = "lualatex"`, `PREAMBLE_DELIMITER = r"\begin{document}"` e `DOCUMENT_END_DELIMITER = r"\end{document}"`.
   - Implementada `extract_preamble_and_body(tex_source: str) -> tuple[str, str]` usando `str.partition(PREAMBLE_DELIMITER)`, preservando o invariante algébrico `preamble + body == tex_source` e falhando em modo *fail-fast* com `ValueError` caso `\begin{document}` ou `\end{document}` estejam ausentes.
   - Implementada `detect_latexmk_engine_flag(preamble: str) -> str`, que seleciona `"-lualatex"` na presença de `"bidi=basic"` ou `"onchar=ids"`, `"-xelatex"` quando há `\usepackage{fontspec}` ou `\babelfont` sem *callbacks* LuaTeX, e `"-pdf"` nos demais casos.
   - Implementada `inspect_template(template_path: Path) -> TemplateInspection` (`@dataclass(frozen=True, slots=True)`), que lê os bytes brutos via `read_bytes()`, calcula `sha256` (`hashlib.sha256`) e devolve metadados imutáveis sem escrita em disco.

3. **Catálogo Formal de Macros e Seções (`MacroSpec`, `CUSTOM_MACROS`, `CUSTOM_ENVIRONMENTS`):**
   - Especificadas em estruturas imutáveis `MacroSpec` todas as 7 macros do preâmbulo (`\cvsep` aridade `0`, `\cvlink` aridade `2`, `\cvheader` aridade `2`, `\cvsection` aridade `1`, `\cvjob` aridade `4`, `\cveducation` aridade `4`, `\cvproject` aridade `4`), o ambiente `cvitemize` (aridade `0`), as declarações tipográficas `BODY_TYPOGRAPHY_DECLARATIONS` (`\fontsize{8.75pt}{10.75pt}\selectfont`, `\color{PrimaryDark}`) e a sequência canônica `CANONICAL_BODY_SECTIONS` (`header`, `summary`, `skills`, `experience`, `education`, `projects`).

4. **Higiene de Segredos, Artefatos e Garantias de Teste (`.gitignore`, `config/`, `tests/test_template_spec.py`):**
   - Versionados apenas os modelos `config/filters.example.yaml` e `config/sources.example.yaml`, enquanto `.gitignore` bloqueia `.env*`, `config/filters.yaml`, `config/sources.yaml`, `config/business_metrics.yaml`, `data/`, `output/` e artefatos auxiliares LaTeX (`*.aux`, `*.fdb_latexmk`, `*.fls`, `*.log`, `*.out`, `*.synctex.gz`).
   - Os testes `test_inspect_template_reads_ats_optmized_readonly` e `test_extract_preamble_and_body_rejects_invalid_tex` verificam a detecção de `-lualatex`, a recomposição exata `preamble + body`, a presença das macros no preâmbulo e a rejeição de entradas malformadas sem mutação em `templates/`.

## Alternativas Consideradas
- **Converter `templates/ats_optmized.tex` diretamente em um arquivo de template Jinja2 editado *in-place***: descartada porque violaria a imutabilidade de `templates/`, impediria compilação direta do template puro como *baseline* de referência e acoplaria sintaxe Jinja2 ao preâmbulo TeX.
- **Padronizar compilação com `pdflatex` (`-pdf`) ou `xelatex` (`-xelatex`)**: descartada porque `pdflatex` não carrega fontes OpenType do sistema via `fontspec` (`Noto Sans`) e `xelatex` aborta na opção `bidi=basic` e nos ganchos `onchar=ids fonts` do pacote `babel` presentes no preâmbulo original.
- **Armazenar credenciais (`REBASE_API_TOKEN`, chaves de LLM) nos arquivos YAML de `config/`**: descartada pelo risco de vazamento acidental em commits ou *backups* de configuração, restringindo segredos exclusivamente a variáveis de ambiente.

## Consequências

### Positivas
- **Invariante de integridade verificável por hash**: `TemplateInspection.sha256` e `extract_preamble_and_body` estabelecem uma fronteira binária auditável para validar se qualquer `.tex` derivado preservou 100% do preâmbulo original.
- **Falha precoce em incompatibilidade de *engine* ou delimitadores**: templates corrompidos ou sem `\begin{document}`/`\end{document}` são rejeitados em memória com `ValueError` antes de invocar subprocessos LaTeX.

### Negativas / Trade-offs
- **Dependência obrigatória de *toolchain* LuaLaTeX no sistema operacional**: o ambiente de execução precisa dispor de `latexmk`, `texlive-luatex`, `texlive-lang-portuguese` e `fonts-noto-core`, aumentando a pegada de instalação frente a uma solução puramente Python.
- **Sincronia manual do catálogo `CUSTOM_MACROS`**: caso um novo template com macros distintas seja adotado no futuro, `template_spec.py` precisará ser atualizado em conjunto com o renderizador.
