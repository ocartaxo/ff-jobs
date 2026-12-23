"""Especificação formal e somente-leitura do template `templates/ats_optmized.tex`.

Este módulo documenta e expõe metadados verificáveis sobre o template base sem jamais
alterar arquivos dentro de `templates/`:

1. **Engine LaTeX exigida (`-lualatex`):**
   - O template carrega `\\usepackage{fontspec}` e `\\babelfont{rm}{Noto Sans}`, o que
     inviabiliza `pdflatex` (`-pdf`).
   - O template carrega `\\usepackage[portuguese, bidi=basic, provide=*]{babel}` junto de
     `\\babelprovide[import, onchar=ids fonts]{portuguese}` e `{english}`. Os recursos
     `bidi=basic` e `onchar=ids fonts` dependem exclusivamente de callbacks do LuaTeX;
     `xelatex` (`-xelatex`) aborta com erro fatal de pacote (`The bidi method 'basic' is
     available only in luatex`).

2. **Delimitador exato do preâmbulo:**
   - Tudo estritamente antes da string literal `\\begin{document}` (linhas 1–124 do
     template original) compõe o preâmbulo imutável e deve ser copiado byte a byte.

3. **Macros e ambientes customizados utilizados no corpo:**
   - Cabeçalho: `\\cvheader{Nome Completo}{Barra de Contatos}`, `\\cvsep`, `\\cvlink{URL}{Texto}`
   - Seções: `\\cvsection{Título da Seção}`
   - Resumo Profissional: parágrafo corrido sob `\\cvsection{...}` com destaques `\\textbf{...}`
   - Habilidades: `\\begin{cvitemize}` com `\\item` agrupados por categoria e `\\cvsep`
   - Experiência Profissional: `\\cvjob{Cargo}{Empresa}{Local/Modelo}{Período}` seguido de
     `\\begin{cvitemize} ... \\end{cvitemize}` (até 3 experiências)
   - Formação Acadêmica: `\\cveducation{Grau/Curso}{Instituição}{Período}{Detalhes opcionais}`
   - Projetos: `\\begin{cvitemize}` contendo entradas `\\cvproject{Nome}{Descrição}{URL}{Rótulo}`
     (até 3 projetos; `\\cvproject` já emite `\\item` internamente)
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_TEMPLATE_RELPATH: Final[Path] = Path("templates/ats_optmized.tex")
LATEXMK_ENGINE_FLAG: Final[str] = "-lualatex"
LATEX_ENGINE_NAME: Final[str] = "lualatex"
PREAMBLE_DELIMITER: Final[str] = r"\begin{document}"
DOCUMENT_END_DELIMITER: Final[str] = r"\end{document}"

BODY_TYPOGRAPHY_DECLARATIONS: Final[tuple[str, ...]] = (
    r"\fontsize{8.75pt}{10.75pt}\selectfont",
    r"\color{PrimaryDark}",
)


@dataclass(frozen=True, slots=True)
class MacroSpec:
    """Especificação de uma macro ou ambiente LaTeX definido no preâmbulo do template."""

    name: str
    kind: str  # "command" | "environment"
    arity: int
    arguments: tuple[str, ...]
    section_slot: str
    description: str


CUSTOM_MACROS: Final[tuple[MacroSpec, ...]] = (
    MacroSpec(
        name=r"\cvsep",
        kind="command",
        arity=0,
        arguments=(),
        section_slot="header,skills,experience",
        description=(
            "Separador tipográfico vertical (' | ') entre contatos, skills ou empresa/cliente."
        ),
    ),
    MacroSpec(
        name=r"\cvlink",
        kind="command",
        arity=2,
        arguments=("url", "label"),
        section_slot="header",
        description="Hyperlink clicável (\\href{#1}{#2}) herdando a cor do contexto atual.",
    ),
    MacroSpec(
        name=r"\cvheader",
        kind="command",
        arity=2,
        arguments=("full_name", "contacts_line"),
        section_slot="header",
        description=(
            "Cabeçalho centralizado com nome em destaque (17pt) e linha de contatos (8.8pt)."
        ),
    ),
    MacroSpec(
        name=r"\cvsection",
        kind="command",
        arity=1,
        arguments=("title",),
        section_slot="all_sections",
        description=(
            "Título de seção em AccentSlate (10pt bold) com linha divisória horizontal RuleGray."
        ),
    ),
    MacroSpec(
        name=r"\cvjob",
        kind="command",
        arity=4,
        arguments=("role", "company", "location_model", "period"),
        section_slot="experience",
        description=(
            "Cabeçalho de experiência profissional antecedendo um bloco cvitemize de bullets."
        ),
    ),
    MacroSpec(
        name=r"\cveducation",
        kind="command",
        arity=4,
        arguments=("degree", "institution", "period", "details_optional"),
        section_slot="education",
        description="Bloco de formação acadêmica com 4º argumento opcional ({} omite a 2ª linha).",
    ),
    MacroSpec(
        name=r"\cvproject",
        kind="command",
        arity=4,
        arguments=("name", "summary", "url_optional", "link_label"),
        section_slot="projects",
        description=(
            "Item de projeto (emite \\item internamente; usar dentro de cvitemize; "
            "URL vazia {} omite link)."
        ),
    ),
)

CUSTOM_ENVIRONMENTS: Final[tuple[MacroSpec, ...]] = (
    MacroSpec(
        name="cvitemize",
        kind="environment",
        arity=0,
        arguments=(),
        section_slot="skills,experience,projects",
        description=(
            "Lista compacta com marcador \\textbullet e espaçamentos calibrados para página única."
        ),
    ),
)

CANONICAL_BODY_SECTIONS: Final[tuple[str, ...]] = (
    "header",
    "summary",
    "skills",
    "experience",
    "education",
    "projects",
)


@dataclass(frozen=True, slots=True)
class TemplateInspection:
    """Resultado imutável da inspeção somente-leitura do arquivo de template LaTeX."""

    path: Path
    sha256: str
    latexmk_engine_flag: str
    preamble: str
    body: str


def extract_preamble_and_body(tex_source: str) -> tuple[str, str]:
    """Separa `tex_source` exatamente antes de `\\begin{document}`.

    Retorna `(preamble, body_with_begin_document)`, onde `preamble + body == tex_source`.
    Levanta `ValueError` caso `\\begin{document}` ou `\\end{document}` não existam.
    """
    preamble, sep, remainder = tex_source.partition(PREAMBLE_DELIMITER)
    if not sep:
        raise ValueError(f"Delimitador de preâmbulo ausente no template: {PREAMBLE_DELIMITER!r}")
    if DOCUMENT_END_DELIMITER not in remainder:
        raise ValueError(
            f"Delimitador de fechamento ausente no corpo do template: {DOCUMENT_END_DELIMITER!r}"
        )
    return preamble, f"{sep}{remainder}"


def detect_latexmk_engine_flag(preamble: str) -> str:
    """Determina a flag de engine do `latexmk` a partir dos pacotes declarados no preâmbulo."""
    uses_luatex_babel = "bidi=basic" in preamble or "onchar=ids" in preamble
    if uses_luatex_babel:
        return "-lualatex"
    if r"\usepackage{fontspec}" in preamble or r"\babelfont" in preamble:
        return "-xelatex"
    return "-pdf"


def inspect_template(template_path: Path) -> TemplateInspection:
    """Lê `template_path` em modo estritamente somente-leitura e extrai sua especificação."""
    raw_bytes = template_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    tex_source = raw_bytes.decode("utf-8")
    preamble, body = extract_preamble_and_body(tex_source)
    engine_flag = detect_latexmk_engine_flag(preamble)
    return TemplateInspection(
        path=template_path,
        sha256=sha256,
        latexmk_engine_flag=engine_flag,
        preamble=preamble,
        body=body,
    )
