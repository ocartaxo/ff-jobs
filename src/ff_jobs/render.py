"""Renderizador LaTeX determinístico sobre `templates/ats_optmized.tex` (somente leitura)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import jinja2

from ff_jobs.schemas import CVContactItem, CVData
from ff_jobs.template_spec import DEFAULT_TEMPLATE_RELPATH, extract_preamble_and_body

_LATEX_SPECIAL_MAP: Final[dict[str, str]] = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}

_LATEX_SPECIAL_RE: Final[re.Pattern[str]] = re.compile(r"[\\&%$#_{}~^]")

_SECTION_TITLES: Final[dict[str, dict[str, str]]] = {
    "pt": {
        "summary": "Resumo Profissional",
        "skills": "Habilidades",
        "experience": "Experiência Profissional",
        "education": "Formação Acadêmica",
        "projects": "Projetos",
    },
    "en": {
        "summary": "Professional Summary",
        "skills": "Skills",
        "experience": "Professional Experience",
        "education": "Education",
        "projects": "Projects",
    },
}

_ALLOWED_URL_SCHEMES: Final[frozenset[str]] = frozenset({"https", "http", "mailto"})
PROJECT_LINK_COLOR_HEX: Final[str] = "3B82F6"

_BODY_JINJA_TEMPLATE: Final[str] = r"""\begin{document}

\fontsize{8.75pt}{10.75pt}\selectfont
\color{PrimaryDark}

\cvheader{\VAR{full_name}}{%
  \VAR{contacts_bar}%
}

\cvsection{\VAR{titles.summary}}
\VAR{summary_rendered}

\cvsection{\VAR{titles.skills}}
\begin{cvitemize}
\BLOCK{for skill_line in skill_lines}
  \item \VAR{skill_line}
\BLOCK{endfor}
\end{cvitemize}
\BLOCK{if experiences}

\cvsection{\VAR{titles.experience}}
\BLOCK{for exp in experiences}

\cvjob{\VAR{exp.role}}{\VAR{exp.company}}{\VAR{exp.location}}{\VAR{exp.period}}
\begin{cvitemize}
\BLOCK{for bullet in exp.bullets}
  \item \VAR{bullet}
\BLOCK{endfor}
\end{cvitemize}
\BLOCK{endfor}
\BLOCK{endif}

\cvsection{\VAR{titles.education}}
\BLOCK{for edu in education}
\cveducation{\VAR{edu.degree}}{\VAR{edu.institution}}{\VAR{edu.period}}{\VAR{edu.details}}
\BLOCK{endfor}
\BLOCK{if projects}

\cvsection{\VAR{titles.projects}}
\begin{cvitemize}
\BLOCK{for proj in projects}
  \item \textbf{\VAR{proj.name}:} \VAR{proj.summary}\VAR{proj.link_suffix}
\BLOCK{endfor}
\end{cvitemize}
\BLOCK{endif}

\end{document}
"""


def escape_latex(text: str) -> str:
    """Escapa formalmente em passagem única todos os 10 caracteres especiais do LaTeX."""
    if not text:
        return ""
    return _LATEX_SPECIAL_RE.sub(lambda match: _LATEX_SPECIAL_MAP[match.group(0)], text)


def sanitize_latex_url(url: str) -> str:
    """Valida e escapa URL para uso seguro em argumentos de macros (`\\cvlink` / `\\cvproject`)."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in ("{", "}", "\\", "\n", "\r", "\t", " ")):
        raise ValueError(f"URL inválida para hyperlink LaTeX: {url!r}")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES:
        raise ValueError(
            f"Esquema de URL não permitido em hyperlink LaTeX ({parsed.scheme!r}): {url!r}"
        )
    if parsed.scheme.lower() in {"http", "https"} and not parsed.netloc:
        raise ValueError(f"Host ausente na URL do hyperlink LaTeX: {url!r}")
    if parsed.scheme.lower() == "mailto" and not parsed.path:
        raise ValueError(f"Destinatário ausente em URL mailto: {url!r}")

    # Dentro de argumentos de macro (\cvheader / \cvproject), % e # precisam de escape TeX
    return cleaned.replace("%", r"\%").replace("#", r"\#")


def render_highlighted_text(text: str, highlights: Sequence[str] = ()) -> str:
    """Escapa 100% do texto e envolve ocorrências exatas de `highlights` em `\\textbf{...}`."""
    if not text:
        return ""
    unique_terms = sorted(
        {term.strip() for term in highlights if term and term.strip()},
        key=lambda item: (-len(item), item),
    )
    if not unique_terms:
        return escape_latex(text)

    pattern = re.compile("|".join(re.escape(term) for term in unique_terms))
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(text):
        start, end = match.span()
        if start > cursor:
            parts.append(escape_latex(text[cursor:start]))
        parts.append(rf"\textbf{{{escape_latex(match.group(0))}}}")
        cursor = end
    if cursor < len(text):
        parts.append(escape_latex(text[cursor:]))
    return "".join(parts)


def _create_latex_jinja_env() -> jinja2.Environment:
    return jinja2.Environment(
        block_start_string=r"\BLOCK{",
        block_end_string="}",
        variable_start_string=r"\VAR{",
        variable_end_string="}",
        comment_start_string=r"\#{",
        comment_end_string="}",
        line_statement_prefix=None,
        line_comment_prefix=None,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
    )


def _render_contacts_bar(contacts: Sequence[CVContactItem]) -> str:
    rendered_items: list[str] = []
    for item in contacts:
        escaped_label = escape_latex(item.label)
        if item.url:
            safe_url = sanitize_latex_url(item.url)
            rendered_items.append(rf"\cvlink{{{safe_url}}}{{{escaped_label}}}")
        else:
            rendered_items.append(escaped_label)
    return r" \cvsep ".join(rendered_items)


def section_titles_for_language(language: str) -> dict[str, str]:
    """Retorna os títulos canônicos das seções para o idioma (`pt` ou `en`)."""
    lang_key = "en" if language.strip().lower() == "en" else "pt"
    return dict(_SECTION_TITLES[lang_key])


def render_cv_tex(
    cv_data: CVData,
    *,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
) -> str:
    """Renderiza `.tex` completo copiando o preâmbulo byte a byte e o corpo via Jinja2."""
    resolved_template = Path(template_path).expanduser()
    raw_template = resolved_template.read_bytes().decode("utf-8")
    preamble, _ = extract_preamble_and_body(raw_template)

    titles = section_titles_for_language(cv_data.language)
    escaped_titles = {key: escape_latex(val) for key, val in titles.items()}

    skill_lines: list[str] = []
    for category in cv_data.skills:
        tokens: list[str] = []
        for skill in category.items:
            escaped_skill = escape_latex(skill.name)
            if skill.highlight:
                tokens.append(rf"\textbf{{{escaped_skill}}}")
            else:
                tokens.append(escaped_skill)
        skill_lines.append(r" \cvsep ".join(tokens))

    rendered_experiences: list[dict[str, object]] = []
    for exp in cv_data.experiences:
        rendered_bullets = [
            render_highlighted_text(bullet.text, bullet.highlights) for bullet in exp.bullets
        ]
        rendered_experiences.append(
            {
                "role": escape_latex(exp.role),
                "company": escape_latex(exp.company),
                "location": escape_latex(exp.location),
                "period": escape_latex(exp.period),
                "bullets": rendered_bullets,
            }
        )

    rendered_education = [
        {
            "degree": escape_latex(edu.degree),
            "institution": escape_latex(edu.institution),
            "period": escape_latex(edu.period),
            "details": escape_latex(edu.details.strip()) if edu.details.strip() else "",
        }
        for edu in cv_data.education
    ]

    rendered_projects = []
    for proj in cv_data.projects:
        safe_proj_url = sanitize_latex_url(proj.url) if proj.url.strip() else ""
        safe_label = escape_latex(proj.link_label) if safe_proj_url else ""
        link_suffix = (
            rf" \cvlink{{{safe_proj_url}}}{{{{\color[HTML]{{{PROJECT_LINK_COLOR_HEX}}}"
            rf"({safe_label})}}}}"
            if safe_proj_url
            else ""
        )
        rendered_projects.append(
            {
                "name": escape_latex(proj.name),
                "summary": render_highlighted_text(proj.summary, proj.highlights),
                "link_suffix": link_suffix,
            }
        )

    env = _create_latex_jinja_env()
    body_template = env.from_string(_BODY_JINJA_TEMPLATE)
    rendered_body = body_template.render(
        full_name=escape_latex(cv_data.header.full_name),
        contacts_bar=_render_contacts_bar(cv_data.header.contacts),
        titles=escaped_titles,
        summary_rendered=render_highlighted_text(cv_data.summary, cv_data.summary_highlights),
        skill_lines=skill_lines,
        experiences=rendered_experiences,
        education=rendered_education,
        projects=rendered_projects,
    )
    return f"{preamble}{rendered_body}"


def write_cv_tex(
    cv_data: CVData,
    output_tex_path: Path | str,
    *,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
) -> Path:
    """Renderiza e grava deterministicamente o arquivo `cv_<slug>.tex` em UTF-8."""
    target = Path(output_tex_path).expanduser()
    resolved_template = Path(template_path).expanduser().resolve()
    if target.resolve().parent == resolved_template.parent:
        raise ValueError("É proibido gravar arquivos gerados dentro do diretório 'templates/'.")

    tex_content = render_cv_tex(cv_data, template_path=template_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(tex_content.encode("utf-8"))
    return target
