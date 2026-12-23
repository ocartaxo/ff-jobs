# ADR-0005: Renderização LaTeX Determinística e Verificador Único Fail-Closed de Cinco Gates

- **Status**: Aceito
- **Data**: 2026-12-23

## Contexto
Definidos a especificação somente-leitura do template LuaLaTeX ([ADR-0001](0001-scaffolding-e-especificacao-somente-leitura-do-template-lualatex.md)) e o contrato estrito `CVData` ancorado no `EvidenceGraph` ([ADR-0004](0004-grafo-de-evidencias-com-prova-de-autoria-e-schemas-pydantic-estritos.md)), restava transformar `CVData` em `.tex` e `.pdf` sem permitir que o LLM manipulasse código LaTeX e sem aceitar documentos com falhas tipográficas, estouro de página, invasão de margens ou alucinações residuais (Etapa 5 / commit `1ea1b0b`). Cinco problemas técnicos precisavam ser resolvidos:

1. Injeção e quebra de compilação TeX: textos reais de vagas e projetos contêm caracteres especiais (`%`, `&`, `$`, `#`, `_`, `{`, `}`, `~`, `^`, `\`) e URLs com `%`/`#` que corrompem macros como `\cvheader` e `\cvproject` se escapados fora de ordem.
2. Conflito entre delimitadores padrão do Jinja2 (`{{ }}`, `{% %}`) e agrupamentos/comentários nativos do LaTeX.
3. Regressão de pacote no TeX Live 2023 ao compilar o template original: a combinação `\usepackage[portuguese, bidi=basic, provide=*]{babel}` com `\babelprovide[import, onchar=ids fonts]{portuguese}` redefine `\portuguesedate` com erro fatal, mas a regra de imutabilidade proíbe editar `templates/ats_optmized.tex`.
4. Insuficiência de validar apenas `exit code == 0` do compilador LaTeX: um PDF pode compilar sem erro fatal e ainda assim estourar para `2` páginas, conter `Overfull \hbox`, colidir *bounding boxes*, quebrar extração linear de sistemas ATS ou citar tecnologias ausentes do grafo no texto livre do resumo e dos *bullets*.
5. Proibição de promover PDFs não auditados para o diretório final de saída.

## Decisão
Foram implementados `src/ff_jobs/render.py`, `src/ff_jobs/verify.py` e `tests/test_render_verify.py`, divididos em quatro frentes:

1. **Renderização Determinística com Jinja2 LaTeX-Safe e Escape em Passagem Única (`src/ff_jobs/render.py`):**
   - `escape_latex(text)` aplica substituição simultânea em passagem única via `_LATEX_SPECIAL_RE` (`r"[\\&%$#_{}~^]"`) e `_LATEX_SPECIAL_MAP`, impedindo duplo escape das barras e chaves inseridas por `\textbackslash{}`, `\textasciitilde{}` e `\textasciicircum{}`.
   - `sanitize_latex_url(url)` rejeita caracteres estruturais (`{`, `}`, `\`, espaços e quebras de linha), valida o esquema via `urlparse` contra `_ALLOWED_URL_SCHEMES = frozenset({"https", "http", "mailto"})` (exigindo `netloc` em HTTP(S) e `path` em `mailto`) e escapa `%` e `#` para passagem segura em argumentos de macro (`\cvlink`, `\cvproject`).
   - `render_highlighted_text(text, highlights)` ordena termos destacados por comprimento decrescente (`(-len(item), item)`), aplica `escape_latex` tanto aos trechos literais quanto ao interior de `\textbf{...}` e evita sobreposição de *substrings*.
   - `_create_latex_jinja_env()` instancia `jinja2.Environment` com delimitadores `\BLOCK{...}`, `\VAR{...}` e `\#{...}`, `autoescape=False` e `undefined=jinja2.StrictUndefined`.
   - `render_cv_tex` extrai o preâmbulo de `templates/ats_optmized.tex` byte a byte via `extract_preamble_and_body`, localiza títulos canônicos (`_SECTION_TITLES` em `"pt"` ou `"en"`) e concatena `f"{preamble}{rendered_body}"`. `write_cv_tex` bloqueia com `ValueError` qualquer tentativa de escrita dentro de `templates/`.

2. **Calibração de Baseline Cacheada e *Hook* TeX Live 2023 sem Mutação do Template (`ensure_baseline`):**
   - `_compile_tex_in_dir` executa `latexmk -lualatex -interaction=nonstopmode -halt-on-error` dentro do diretório temporário de trabalho, injetando `-usepretex` e `-pretex=<_BABEL_TL2023_PRETEX>` (`\AddToHook{package/babel/after}{...}` que relaxa `\portuguesedate` em tempo de compilação) sem alterar um único byte de `templates/ats_optmized.tex` nem dos `.tex` gerados.
   - `ensure_baseline` compila uma cópia do template em `tempfile.TemporaryDirectory`, extrai a assinatura de fontes via `_parse_pdffonts` (removendo o prefixo aleatório de *subset* `^[A-Z]{6}\+`) e mede margens e `content_bbox` via `pymupdf` (`_extract_page_geometry`), cacheando `BaselineSpec` em `data/baseline.json` indexado por `template_sha256`.

3. **Verificador Único *Fail-Closed* de 5 Gates (`verify_cv`):**
   - **Gate 1 (`_run_gate_1_grounding` — Grounding & Comprimento):** verifica `len(proj.summary) <= 150` em linha única, resolução de todos os `cv_data.all_evidence_refs()` em `EvidenceGraph`, correspondência exata das *skills* da seção Habilidades extraídas diretamente do corpo `.tex` (`_extract_skills_tokens_from_tex_body`) e varredura léxica com `_SCAN_TECH_PATTERNS` sobre o corpo `.tex` e sobre o texto extraído do PDF para barrar qualquer tecnologia citada fora do grafo.
   - **Gate 2 (`_run_gate_2_determinism_and_template` — Determinismo & Template):** valida `sha256` atual de `templates/ats_optmized.tex` contra `baseline.template_sha256`, exige `difflib.unified_diff` vazio entre o preâmbulo do template e o de `cv_<slug>.tex`, e reexecuta `render_cv_tex(cv_data)` em memória exigindo igualdade byte a byte com o arquivo em disco.
   - **Gate 3 (`_run_gate_3_compilation_and_typography` — Compilação & Tipografia):** compila `cv_<slug>.tex` em diretório temporário isolado, exige `returncode == 0`, zero avisos `Overfull \[hv]box` no `.log` e contagem exata de `1` página atestada simultaneamente por `pdfinfo` (`_parse_pdfinfo_pages`) e `pymupdf`.
   - **Gate 4 (`_run_gate_4_geometry_and_links` — Geometria & Links):** confirma dimensões da página contra o *baseline* ($\pm 1.0\text{pt}$), margens acima de `baseline.min_margins_pt[side] - MARGIN_TOLERANCE_PT` (`4.5pt`), ausência de colisão par-a-par entre *bounding boxes* de palavras (`inter.width > 1.5` e `inter.height > 2.0`, custo $O(W^2)$ para as $W$ palavras de uma única página A4) e validade de esquema/retângulo em todos os hyperlinks `page.get_links()`.
   - **Gate 5 (`_run_gate_5_visual_and_ats` — Visual & ATS):** exige `emb=True`, `uni=True` e conformidade de todas as fontes em `pdffonts` com o *baseline* (`NotoSans-Regular`, `NotoSans-Bold` e demais faces), ausência de caracteres corrompidos (`\ufffd`, `\x00`) e presença do nome do candidato seguida das seções canônicas em ordem estritamente monotônica tanto em `pdftotext -raw` quanto em `pdftotext -layout`.

4. **Promoção Atômica do PDF e Relatório de Auditoria (`VerificationReport`):**
   - O PDF compilado no diretório temporário só é copiado via `shutil.copyfile` para `output_pdf_path` quando `all_passed` é verdadeiro (`5/5 PASS`); em caso de reprovação em qualquer gate, nenhum PDF inválido é promovido e `sha256["cv_pdf"]` permanece `None`.
   - `verification_report.json` registra o resultado individual dos 5 gates e os hashes `sha256` de `template_tex`, `baseline_json`, `evidence_graph`, `cv_data`, `cv_tex` e `cv_pdf`.
   - `tests/test_render_verify.py` cobre o fluxo completo `5/5 PASS` com LuaLaTeX real e os casos negativos de resumo `> 150` caracteres, preâmbulo adulterado, `evidence_ref` inexistente, termo técnico não ancorado no resumo e tentativa de gravação em `templates/`.

## Alternativas Consideradas
- **Permitir que o LLM gere ou ajuste diretamente o código LaTeX (`.tex`)**: descartada porque LLMs frequentemente introduzem erros de escape TeX, alteram espaçamentos (`\vspace`, margens de `geometry`) para forçar encaixe em 1 página e violam a imutabilidade visual do template.
- **Editar `templates/ats_optmized.tex` para corrigir o conflito `\portuguesedate` do `babel` no TeX Live 2023**: descartada por violar a regra arquitetural de somente-leitura sobre `templates/`; a injeção via `latexmk -usepretex -pretex=...` resolve o conflito exclusivamente no motor de compilação.
- **Confiar apenas na validação Pydantic de `CVData` sem inspecionar o PDF binário e o texto extraído**: descartada porque um termo técnico não ancorado poderia escapar dentro da prosa livre de `summary` ou `bullet.text`, e apenas o PDF compilado revela *overflow* de página, `Overfull \hbox`, problemas de *subsetting* Unicode de fontes ou quebra de leitura linear em parsers ATS.

## Consequências

### Positivas
- **Reprodutibilidade textual byte-exata e integridade visual**: para um mesmo `CVData` e `templates/ats_optmized.tex`, `render_cv_tex` produz sempre a mesma sequência UTF-8, auditada independentemente pelo Gate 2.
- **Bloqueio efetivo de alucinações em texto livre**: a varredura dupla de `_SCAN_TECH_PATTERNS` no `.tex` e no PDF (Gate 1) impede que tecnologias populares da vaga vazem no texto descritivo mesmo quando omitidas da lista estruturada de *skills*.

### Negativas / Trade-offs
- **Cobertura finita do dicionário léxico `_SCAN_TECH_PATTERNS` em texto corrido**: enquanto 100% dos itens da seção Habilidades são confrontados diretamente contra `EvidenceGraph`, a detecção de termos técnicos embutidos no meio de frases livres de `summary` e `bullets` depende dos padrões cadastrados em `_SCAN_TECH_PATTERNS`.
- **Dependência de binários externos do Poppler (`pdfinfo`, `pdffonts`, `pdftotext`)**: além do `pymupdf`, os Gates 3 e 5 exigem `poppler-utils` instalado no host para validação cruzada independente de páginas, tabelas de fontes e extração ATS.
