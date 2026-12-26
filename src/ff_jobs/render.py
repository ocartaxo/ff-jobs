"""Renderizador LaTeX determinístico sobre `templates/ats_optmized.tex` (somente leitura)."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import jinja2

from ff_jobs.schemas import (
    CVBullet,
    CVContactItem,
    CVData,
    CVExperience,
    CVProject,
    EvidenceGraph,
    normalize_term,
)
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

# Orçamento tipográfico determinístico para conter poluição visual e largura da NotoSans-Bold
MAX_BLOCK_BOLD_CHAR_RATIO: Final[float] = 0.32
MAX_DOC_PROSE_BOLD_CHAR_RATIO: Final[float] = 0.25
MAX_SUMMARY_BOLD_SPANS: Final[int] = 7
MAX_BULLET_BOLD_SPANS: Final[int] = 5
MAX_PROJECT_BOLD_SPANS: Final[int] = 3

# Padrões determinísticos de resultados quantitativos/métricas de impacto (PT/EN)
_IMPACT_METRIC_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # Valores monetários (ex.: R$ 1.5 million, R$ 1,5 milhão, R$ 150k/ano, US$ 120k)
    re.compile(
        r"(?<![A-Za-z0-9_])(?:R\$|US\$|CA\$|A\$|USD|BRL|EUR|GBP|CAD|€|£|\$)\s*"
        r"\d+(?:[.,]\d+)?\s*"
        r"(?:[kKmMbB]\b|mil\b|milh(?:ão|ões)\b|bilh(?:ão|ões)\b|million\b|billion\b)?"
        r"(?:/(?:ano|m[êe]s|dia|yr|year|mo|month)\b)?",
        re.IGNORECASE,
    ),
    # Percentuais de impacto, redução de latência, cobertura ou SLA (ex.: 38%, 40%, 99.95%)
    re.compile(r"(?<![A-Za-z0-9_])\d+(?:[.,]\d+)?\s*%"),
    # Volumes em escala de milhões/bilhões (ex.: 150 milhões, 10 million)
    re.compile(
        r"\b\d+(?:[.,]\d+)?\+?\s*(?:milh(?:ão|ões)|bilh(?:ão|ões)|million|billion)\b",
        re.IGNORECASE,
    ),
    # Multiplicadores e métricas de latência/vazão (ex.: 10x, 120ms, 15k rps)
    re.compile(
        r"\b\d+(?:[.,]\d+)?(?:x|\s*(?:ms|rps|req/s|tps|qps))\b",
        re.IGNORECASE,
    ),
)

_KEYWORD_SURFACE_VARIANTS: Final[dict[str, tuple[str, ...]]] = {
    "oauth2": ("OAuth 2.0", "OAuth2", "OAuth-2.0"),
    "rest-api": ("REST APIs", "REST API", "APIs REST", "RESTful APIs", "RESTful API"),
    "ci-cd": ("CI/CD",),
    "postgres": ("PostgreSQL", "Postgres"),
    "kubernetes": ("Kubernetes", "K8s"),
    "nodejs": ("Node.js", "NodeJS"),
    "spring-boot": ("Spring Boot",),
    "spring-security": ("Spring Security",),
    "microservices": ("Microservices", "microsserviços", "Microsserviços"),
}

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


def extract_impact_metric_spans(text: str) -> list[str]:
    """Extrai substrings literais de resultados/métricas quantitativas de impacto no texto."""
    if not text:
        return []
    found: list[tuple[int, int, str]] = []
    for pattern in _IMPACT_METRIC_PATTERNS:
        for match in pattern.finditer(text):
            start, end = match.span()
            literal = match.group(0).strip()
            if literal:
                adj_start = text.find(literal, start, end + 1)
                if adj_start != -1:
                    found.append((adj_start, adj_start + len(literal), literal))

    # Ordena por maior extensão primeiro em caso de sobreposição (ex.: 'R$ 150k/ano' > 'R$ 150k')
    found.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    accepted: list[tuple[int, int, str]] = []
    for s, e, lit in found:
        if any(not (e <= a_s or s >= a_e) for a_s, a_e, _ in accepted):
            continue
        accepted.append((s, e, lit))
    accepted.sort(key=lambda item: item[0])

    seen_low: set[str] = set()
    ordered: list[str] = []
    for _, _, lit in accepted:
        low = lit.lower()
        if low not in seen_low:
            seen_low.add(low)
            ordered.append(lit)
    return ordered


def _is_impact_metric_literal(term: str) -> bool:
    stripped = term.strip()
    if not stripped:
        return False
    return any(pat.fullmatch(stripped) is not None for pat in _IMPACT_METRIC_PATTERNS)


def _is_valid_token_boundary(text: str, start: int, end: int) -> bool:
    """Impede destaque parcial dentro de palavras (ex.: 'Java' em 'JavaScript' ou 'C' em 'C++')."""
    if start >= end:
        return False
    if start > 0 and text[start].isalnum() and text[start - 1].isalnum():
        return False
    if end < len(text):
        if text[end - 1].isalnum() and text[end].isalnum():
            return False
        matched = text[start:end]
        if matched.lower() == "c" and text[end] in ("+", "#"):
            return False
    return True


def _expand_grounded_terms(
    raw_terms: Sequence[str],
    evidence_graph: EvidenceGraph,
) -> list[str]:
    """Filtra termos ancorados no `EvidenceGraph` e inclui variantes lexicais literais."""
    expanded: list[str] = []
    seen_low: set[str] = set()

    def _push(candidate: str) -> None:
        cleaned = candidate.strip()
        if not cleaned:
            return
        low = cleaned.lower()
        if low not in seen_low:
            seen_low.add(low)
            expanded.append(cleaned)

    for raw in raw_terms:
        if not raw or not raw.strip():
            continue
        matches = evidence_graph.find_by_term(raw)
        if not matches:
            continue
        for ev_item in matches:
            if ev_item.source_type == "code_authored":
                _push(ev_item.term)
        _push(raw)
        norm = normalize_term(raw)
        for variant in _KEYWORD_SURFACE_VARIANTS.get(norm, ()):
            _push(variant)

    return expanded


def _prioritize_within_tier(terms: Sequence[str]) -> list[str]:
    """Prioriza termos mais específicos/longos dentro do mesmo nível sem perder determinismo."""
    seen: set[str] = set()
    unique_indexed: list[tuple[int, str]] = []
    for idx, term in enumerate(terms):
        cleaned = term.strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            unique_indexed.append((idx, cleaned))
    unique_indexed.sort(key=lambda pair: (-len(pair[1]), pair[0]))
    return [pair[1] for pair in unique_indexed]


def _select_budgeted_highlight_spans(
    text: str,
    candidate_tiers: Sequence[Sequence[str]],
    *,
    case_insensitive: bool,
    max_bold_ratio: float,
    max_spans: int | None,
    bold_char_budget: int | None,
) -> list[tuple[int, int]]:
    """Seleciona intervalos `(start, end)` literais, sem sobreposição e dentro do orçamento."""
    if not text or max_bold_ratio <= 0.0:
        return []
    if max_spans is not None and max_spans <= 0:
        return []
    if bold_char_budget is not None and bold_char_budget <= 0:
        return []

    block_ceiling = math.floor(len(text) * min(1.0, max_bold_ratio))
    if bold_char_budget is not None:
        block_ceiling = min(block_ceiling, bold_char_budget)
    if block_ceiling <= 0:
        return []

    flags = re.IGNORECASE if case_insensitive else 0
    selected: list[tuple[int, int]] = []
    used_chars = 0
    seen_norms: set[str] = set()

    for tier in candidate_tiers:
        for term in _prioritize_within_tier(tier):
            if max_spans is not None and len(selected) >= max_spans:
                return sorted(selected, key=lambda sp: sp[0])

            dedup_key = normalize_term(term) or term.lower()
            if dedup_key in seen_norms:
                continue

            pattern = re.compile(re.escape(term), flags=flags)
            for match in pattern.finditer(text):
                start, end = match.span()
                if not _is_valid_token_boundary(text, start, end):
                    continue
                if any(not (end <= s_start or start >= s_end) for s_start, s_end in selected):
                    continue
                span_len = end - start
                if used_chars + span_len > block_ceiling:
                    break
                selected.append((start, end))
                used_chars += span_len
                seen_norms.add(dedup_key)
                break

    selected.sort(key=lambda sp: sp[0])
    return selected


def _render_text_with_spans(text: str, spans: Sequence[tuple[int, int]]) -> str:
    if not text:
        return ""
    if not spans:
        return escape_latex(text)

    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(escape_latex(text[cursor:start]))
        parts.append(rf"\textbf{{{escape_latex(text[start:end])}}}")
        cursor = end
    if cursor < len(text):
        parts.append(escape_latex(text[cursor:]))
    return "".join(parts)


def render_highlighted_text(
    text: str,
    highlights: Sequence[str] = (),
    *,
    evidence_graph: EvidenceGraph | None = None,
    job_keywords: Sequence[str] = (),
    include_impact_metrics: bool = False,
    max_bold_ratio: float = MAX_BLOCK_BOLD_CHAR_RATIO,
    max_spans: int | None = None,
    bold_char_budget: int | None = None,
) -> str:
    """Escapa 100% do texto e destaca substrings literais sob orçamento tipográfico.

    Quando `evidence_graph` é fornecido, restringe os destaques estritamente a:
    (a) keywords da vaga/grafo efetivamente ancoradas em `evidence_graph`, e
    (b) resultados quantitativos de impacto (quando `include_impact_metrics=True`).
    O LLM jamais emite LaTeX.
    """
    if not text:
        return ""

    tiers: list[list[str]] = []
    if include_impact_metrics:
        impact_spans = extract_impact_metric_spans(text)
        if impact_spans:
            tiers.append(impact_spans)

    if evidence_graph is not None:
        grounded_job_kws = _expand_grounded_terms(job_keywords, evidence_graph)
        if grounded_job_kws:
            tiers.append(grounded_job_kws)

        filtered_explicit: list[str] = []
        for raw_h in highlights:
            cleaned = raw_h.strip() if raw_h else ""
            if not cleaned:
                continue
            if _is_impact_metric_literal(cleaned) or evidence_graph.has_term(cleaned):
                filtered_explicit.append(cleaned)
        if filtered_explicit:
            tiers.append(filtered_explicit)
        case_insensitive = True
    else:
        raw_explicit = [term.strip() for term in highlights if term and term.strip()]
        if raw_explicit:
            tiers.append(raw_explicit)
        case_insensitive = False

    if not tiers:
        return escape_latex(text)

    spans = _select_budgeted_highlight_spans(
        text,
        tiers,
        case_insensitive=case_insensitive,
        max_bold_ratio=max_bold_ratio,
        max_spans=max_spans,
        bold_char_budget=bold_char_budget,
    )
    return _render_text_with_spans(text, spans)


def enrich_cv_highlights(
    cv_data: CVData,
    *,
    evidence_graph: EvidenceGraph,
    job_keywords: Sequence[str] = (),
) -> CVData:
    """Popula e higieniza `highlights` literais em `CVData` respeitando orçamento global."""
    primary_skill_terms = [
        skill.name
        for cat in cv_data.skills
        for skill in cat.items
        if skill.highlight and evidence_graph.has_term(skill.name)
    ]
    secondary_skill_terms = [
        skill.name
        for cat in cv_data.skills
        for skill in cat.items
        if not skill.highlight and evidence_graph.has_term(skill.name)
    ]

    grounded_job_terms = _expand_grounded_terms(
        [*job_keywords, *primary_skill_terms],
        evidence_graph,
    )
    grounded_secondary_terms = _expand_grounded_terms(secondary_skill_terms, evidence_graph)

    total_prose_chars = (
        len(cv_data.summary)
        + sum(len(b.text) for exp in cv_data.experiences for b in exp.bullets)
        + sum(len(p.summary) for p in cv_data.projects)
    )
    remaining_doc_budget = math.floor(total_prose_chars * MAX_DOC_PROSE_BOLD_CHAR_RATIO)

    def _filter_explicit(raw_list: Sequence[str]) -> list[str]:
        out: list[str] = []
        for item in raw_list:
            cleaned = item.strip() if item else ""
            if cleaned and (
                _is_impact_metric_literal(cleaned) or evidence_graph.has_term(cleaned)
            ):
                out.append(cleaned)
        return out

    # 1. Experiência Profissional recebe prioridade máxima no orçamento global (impacto + keywords)
    updated_experiences: list[CVExperience] = []
    for exp in cv_data.experiences:
        updated_bullets: list[CVBullet] = []
        for bullet in exp.bullets:
            bullet_tiers: list[Sequence[str]] = [
                extract_impact_metric_spans(bullet.text),
                grounded_job_terms,
                _filter_explicit(bullet.highlights),
                grounded_secondary_terms,
            ]
            b_spans = _select_budgeted_highlight_spans(
                bullet.text,
                bullet_tiers,
                case_insensitive=True,
                max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
                max_spans=MAX_BULLET_BOLD_SPANS,
                bold_char_budget=remaining_doc_budget,
            )
            b_literals = [bullet.text[s:e] for s, e in b_spans]
            remaining_doc_budget = max(
                0,
                remaining_doc_budget - sum(e - s for s, e in b_spans),
            )
            updated_bullets.append(bullet.model_copy(update={"highlights": b_literals}))
        updated_experiences.append(exp.model_copy(update={"bullets": updated_bullets}))

    # 2. Professional Summary (impactos quantitativos + keywords da vaga ancoradas)
    summary_tiers: list[Sequence[str]] = [
        extract_impact_metric_spans(cv_data.summary),
        grounded_job_terms,
        _filter_explicit(cv_data.summary_highlights),
        grounded_secondary_terms,
    ]
    s_spans = _select_budgeted_highlight_spans(
        cv_data.summary,
        summary_tiers,
        case_insensitive=True,
        max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
        max_spans=MAX_SUMMARY_BOLD_SPANS,
        bold_char_budget=remaining_doc_budget,
    )
    summary_literals = [cv_data.summary[s:e] for s, e in s_spans]
    remaining_doc_budget = max(0, remaining_doc_budget - sum(e - s for s, e in s_spans))

    # 3. Projetos (keywords da vaga ancoradas na stack do projeto)
    updated_projects: list[CVProject] = []
    for proj in cv_data.projects:
        proj_tiers: list[Sequence[str]] = [
            grounded_job_terms,
            _filter_explicit(proj.highlights),
            grounded_secondary_terms,
        ]
        p_spans = _select_budgeted_highlight_spans(
            proj.summary,
            proj_tiers,
            case_insensitive=True,
            max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
            max_spans=MAX_PROJECT_BOLD_SPANS,
            bold_char_budget=remaining_doc_budget,
        )
        p_literals = [proj.summary[s:e] for s, e in p_spans]
        remaining_doc_budget = max(0, remaining_doc_budget - sum(e - s for s, e in p_spans))
        updated_projects.append(proj.model_copy(update={"highlights": p_literals}))

    return cv_data.model_copy(
        update={
            "summary_highlights": summary_literals,
            "experiences": updated_experiences,
            "projects": updated_projects,
        }
    )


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

    total_prose_chars = (
        len(cv_data.summary)
        + sum(len(b.text) for exp in cv_data.experiences for b in exp.bullets)
        + sum(len(p.summary) for p in cv_data.projects)
    )
    remaining_doc_budget = math.floor(total_prose_chars * MAX_DOC_PROSE_BOLD_CHAR_RATIO)

    rendered_experiences: list[dict[str, object]] = []
    for exp in cv_data.experiences:
        rendered_bullets: list[str] = []
        for bullet in exp.bullets:
            b_spans = _select_budgeted_highlight_spans(
                bullet.text,
                [bullet.highlights],
                case_insensitive=False,
                max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
                max_spans=MAX_BULLET_BOLD_SPANS,
                bold_char_budget=remaining_doc_budget,
            )
            remaining_doc_budget = max(
                0,
                remaining_doc_budget - sum(e - s for s, e in b_spans),
            )
            rendered_bullets.append(_render_text_with_spans(bullet.text, b_spans))
        rendered_experiences.append(
            {
                "role": escape_latex(exp.role),
                "company": escape_latex(exp.company),
                "location": escape_latex(exp.location),
                "period": escape_latex(exp.period),
                "bullets": rendered_bullets,
            }
        )

    summary_spans = _select_budgeted_highlight_spans(
        cv_data.summary,
        [cv_data.summary_highlights],
        case_insensitive=False,
        max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
        max_spans=MAX_SUMMARY_BOLD_SPANS,
        bold_char_budget=remaining_doc_budget,
    )
    remaining_doc_budget = max(0, remaining_doc_budget - sum(e - s for s, e in summary_spans))
    summary_rendered = _render_text_with_spans(cv_data.summary, summary_spans)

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
        p_spans = _select_budgeted_highlight_spans(
            proj.summary,
            [proj.highlights],
            case_insensitive=False,
            max_bold_ratio=MAX_BLOCK_BOLD_CHAR_RATIO,
            max_spans=MAX_PROJECT_BOLD_SPANS,
            bold_char_budget=remaining_doc_budget,
        )
        remaining_doc_budget = max(0, remaining_doc_budget - sum(e - s for s, e in p_spans))
        rendered_projects.append(
            {
                "name": escape_latex(proj.name),
                "summary": _render_text_with_spans(proj.summary, p_spans),
                "link_suffix": link_suffix,
            }
        )

    env = _create_latex_jinja_env()
    body_template = env.from_string(_BODY_JINJA_TEMPLATE)
    rendered_body = body_template.render(
        full_name=escape_latex(cv_data.header.full_name),
        contacts_bar=_render_contacts_bar(cv_data.header.contacts),
        titles=escaped_titles,
        summary_rendered=summary_rendered,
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
